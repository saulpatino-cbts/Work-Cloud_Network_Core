"""Durable discovery-job execution: lease, claim, guarded writes, reaper (CORE #164 / T-706).

Before #164 ``/discovery/start`` set any job RUNNING unconditionally (a double
POST ran one job twice), the only heartbeat was ``updatedAt`` with a 30-minute
reaper that assumed one replica, the worker's writes were unconditional (a
reaped job's zombie thread could still mark it COMPLETED), and persistence was
three separate transactions. Each test here fails against that code.

The database is a scripted fake: every ``execute`` pops the next
``(fetchone result, rowcount)`` from the script and records the SQL, so the
assertions are on the exact predicates the API sends.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import threading
import time
import types
import uuid
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_MAIN = _REPO_ROOT / "apps" / "cna-api" / "main.py"
_DSN = "postgresql://lease-test"

pytestmark = pytest.mark.skipif(
    any(importlib.util.find_spec(dep) is None for dep in ("fastapi", "httpx", "psycopg2")),
    reason="cna-api tests require the [api] extra",
)


@pytest.fixture(scope="module")
def api_main() -> types.ModuleType:
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    name = "cna_api_main_under_test_job_lease"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _API_MAIN)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def job_lease(api_main):
    return api_main.job_lease


@pytest.fixture(autouse=True)
def _fresh_shutdown_state(api_main):
    """Each test starts with no shutdown latch, a fresh discovery executor, no slots taken."""
    api_main.job_lease.reset_shutdown()
    api_main._discovery_pool._pending = 0
    yield
    api_main._discovery_pool.shutdown()
    api_main.job_lease.reset_shutdown()
    api_main._discovery_pool._pending = 0


def _drain_pool(api_main) -> None:
    """Wait for every job submitted to the discovery executor to finish."""
    pool = api_main._discovery_pool
    with pool._lock:
        executor, pool._executor = pool._executor, None
    if executor is not None:
        executor.shutdown(wait=True)


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn
        self.rowcount = 0
        self._fetch: Any = None

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_a: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.executed.append((sql, params))
        self._fetch, self.rowcount = self.conn.script.pop(0) if self.conn.script else (None, 0)

    def fetchone(self) -> Any:
        return self._fetch


class _Conn:
    def __init__(self, script: list[tuple[Any, int]] | None = None) -> None:
        self.script = list(script or [])
        self.executed: list[tuple[str, Any]] = []
        self.commits = 0
        self.rollbacks = 0
        self.opened = 0

    def __enter__(self) -> _Conn:
        self.opened += 1
        return self

    def __exit__(self, *_a: object) -> bool:
        return False

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


@pytest.fixture
def fake_db(api_main, monkeypatch):
    """Install a scripted connection; the test fills ``conn.script``."""
    conn = _Conn()
    monkeypatch.setattr(api_main, "DATABASE_URL", _DSN, raising=False)
    monkeypatch.setattr(api_main, "_get_db", lambda: conn)
    return conn


def _client(api_main):
    from fastapi.testclient import TestClient

    return TestClient(api_main.app, raise_server_exceptions=False)


def _azure_body(job_id: str = "job-1") -> dict:
    return {"job_id": job_id, "engagement_id": "eng-1", "tenant_id": "t-1"}


# A non-NULL "heartbeatAt" as the database returns it: the row is leased.
_HEARTBEAT = "2026-12-21T09:00:00Z"


def _norm(sql: str) -> str:
    return " ".join(sql.split())


# ── lease identity and constants ─────────────────────────────────────────────


def test_lease_owner_is_host_pid_and_random_suffix(job_lease):
    import os

    assert re.fullmatch(rf".+:{os.getpid()}:[0-9a-f]{{8}}", job_lease.LEASE_OWNER)


def test_heartbeat_fits_several_times_inside_the_lease(job_lease):
    assert job_lease.JOB_HEARTBEAT_SECONDS == 30
    assert job_lease.JOB_LEASE_SECONDS == 180
    assert job_lease.JOB_LEASE_SECONDS >= 3 * job_lease.JOB_HEARTBEAT_SECONDS


# ── 1. idempotent claim ──────────────────────────────────────────────────────


def test_claim_sql_only_moves_a_queued_row_and_writes_the_lease(api_main, job_lease, fake_db):
    fake_db.script = [({"id": "job-1"}, 1)]
    assert api_main._claim_job("job-1") is None
    sql, params = fake_db.executed[0]
    flat = _norm(sql)
    assert "SET status = 'RUNNING'" in flat
    assert "WHERE id = %s AND status = 'QUEUED'" in flat
    assert '"leaseOwner" = %s' in flat and '"heartbeatAt" = NOW()' in flat
    assert "RETURNING id" in flat
    assert params == (job_lease.LEASE_OWNER, "job-1")
    assert fake_db.commits == 1


def test_duplicate_start_is_409_and_schedules_no_worker(api_main, fake_db, monkeypatch):
    started: list[str] = []
    monkeypatch.setattr(
        api_main, "_run_azure_discovery", lambda r, _lease=None: started.append(r.job_id)
    )
    # Claim matches no row; the follow-up read finds the job already RUNNING.
    fake_db.script = [(None, 0), ({"status": "RUNNING"}, 1)]

    resp = _client(api_main).post("/discovery/start", json=_azure_body())

    assert resp.status_code == 409
    assert "RUNNING" in resp.json()["detail"]
    assert started == []
    assert fake_db.commits == 0


def test_first_start_claims_and_schedules_exactly_one_worker(api_main, fake_db, monkeypatch):
    started: list[str] = []
    monkeypatch.setattr(
        api_main, "_run_azure_discovery", lambda r, _lease=None: started.append(r.job_id)
    )
    fake_db.script = [({"id": "job-1"}, 1)]

    resp = _client(api_main).post("/discovery/start", json=_azure_body())

    assert resp.status_code == 200
    assert resp.json() == {"job_id": "job-1", "status": "RUNNING"}
    _drain_pool(api_main)
    assert started == ["job-1"]
    api_main.job_lease._active.pop("job-1").stop()


def test_aws_duplicate_start_is_409_too(api_main, fake_db, monkeypatch):
    started: list[str] = []
    monkeypatch.setattr(
        api_main, "_run_aws_discovery", lambda r, _lease=None: started.append(r.job_id)
    )
    fake_db.script = [(None, 0), ({"status": "COMPLETED"}, 1)]
    body = {
        "job_id": "job-2",
        "engagement_id": "eng-1",
        "platform": "AWS",
        "aws_role_arn": "arn:aws:iam::111111111111:role/x",
        "aws_access_key_id": "AKIAEXAMPLE",
        "aws_secret_access_key": uuid.uuid4().hex,
    }

    resp = _client(api_main).post("/discovery/start", json=body)

    assert resp.status_code == 409
    assert "COMPLETED" in resp.json()["detail"]
    assert started == []


def test_start_of_unknown_job_is_404(api_main, fake_db, monkeypatch):
    monkeypatch.setattr(api_main, "_run_azure_discovery", lambda r: pytest.fail("must not run"))
    fake_db.script = [(None, 0), (None, 0)]
    assert _client(api_main).post("/discovery/start", json=_azure_body()).status_code == 404


def test_validation_error_is_returned_before_any_claim(api_main, fake_db):
    resp = _client(api_main).post("/discovery/start", json={"job_id": "j", "engagement_id": "e"})
    assert resp.status_code == 422
    assert fake_db.executed == []


def test_local_dev_without_database_runs_without_a_lease(api_main, monkeypatch):
    started: list[str] = []
    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(
        api_main, "_run_azure_discovery", lambda r, _lease=None: started.append(r.job_id)
    )
    resp = _client(api_main).post("/discovery/start", json=_azure_body())
    assert resp.status_code == 200
    _drain_pool(api_main)
    assert started == ["job-1"]
    assert api_main._start_job_lease("job-1") is None


# ── 2. owner-guarded writes ──────────────────────────────────────────────────


def test_update_job_is_guarded_by_running_and_lease_owner(api_main, job_lease, fake_db):
    fake_db.script = [({"cancelRequestedAt": None}, 1)]
    assert api_main._update_job("job-1", status="FAILED", errorMessage="x") is True
    sql, params = fake_db.executed[0]
    assert "WHERE id = %s AND status = 'RUNNING' AND \"leaseOwner\" = %s" in sql
    assert params == ["FAILED", "x", "job-1", job_lease.LEASE_OWNER]


def test_update_job_reports_a_lost_lease(api_main, fake_db):
    fake_db.script = [(None, 0)]
    assert api_main._update_job("job-1", progressLog="[]") is False


def test_progress_write_that_matches_no_row_stops_the_worker(api_main, job_lease, fake_db):
    lease = job_lease.JobLease("job-1", lambda _j: job_lease.LEASE_HELD, interval=3600)
    fake_db.script = [(None, 0)]
    with pytest.raises(api_main._JobInterrupted) as exc:
        api_main._record_progress("job-1", lease, ["line"])
    assert exc.value.reason == job_lease.LEASE_LOST
    assert lease.reason == job_lease.LEASE_LOST


def test_renew_sql_is_owner_guarded_and_reports_cancellation(api_main, job_lease, fake_db):
    fake_db.script = [({"cancelRequestedAt": None}, 1)]
    assert api_main._renew_job_lease("job-1") == job_lease.LEASE_HELD
    sql, params = fake_db.executed[0]
    flat = _norm(sql)
    assert 'SET "heartbeatAt" = NOW(), "updatedAt" = NOW()' in flat
    assert "status = 'RUNNING' AND \"leaseOwner\" = %s" in flat
    assert params == ("job-1", job_lease.LEASE_OWNER)

    fake_db.script = [({"cancelRequestedAt": "2026-12-21T00:00:00"}, 1)]
    assert api_main._renew_job_lease("job-1") == job_lease.CANCEL_REQUESTED
    fake_db.script = [(None, 0)]
    assert api_main._renew_job_lease("job-1") == job_lease.LEASE_LOST


# ── 3. one-transaction persistence ───────────────────────────────────────────


@pytest.fixture
def execute_values(api_main, monkeypatch):
    calls: list[list] = []
    monkeypatch.setattr(
        api_main.psycopg2.extras, "execute_values", lambda cur, sql, rows: calls.append(rows)
    )
    return calls


def _persist(api_main, findings=None):
    api_main._persist_discovery_result(
        "job-1",
        "eng-1",
        "cred-1",
        findings if findings is not None else [_finding()],
        '{"t": 1}',
        ["line", "Done."],
    )


def _finding() -> dict:
    return {"title": "t", "severity": "HIGH", "category": "c", "description": "d"}


def test_persistence_is_one_locked_transaction(api_main, job_lease, fake_db, execute_values):
    owned = {"status": "RUNNING", "leaseOwner": job_lease.LEASE_OWNER, "cancelRequestedAt": None}
    fake_db.script = [(None, 1), (owned, 1), (None, 3), (None, 1), (None, 1)]

    _persist(api_main)

    assert fake_db.opened == 1, "findings, engagement and job must share one connection"
    assert fake_db.commits == 1 and fake_db.rollbacks == 0
    sqls = [_norm(s) for s, _ in fake_db.executed]
    # Per-credential lock first, so concurrent jobs for one credential cannot
    # interleave their findings replacement.
    assert sqls[0] == "SELECT pg_advisory_xact_lock(hashtext(%s))"
    assert fake_db.executed[0][1] == ("cred-1",)
    sqls = sqls[1:]
    executed = fake_db.executed[1:]
    assert sqls[0].endswith("FOR UPDATE")
    assert sqls[1].startswith('DELETE FROM "Finding"')
    assert 'UPDATE "Engagement"' in sqls[2] and "status = 'DRAFT'" in sqls[2]
    assert "SET status = 'COMPLETED'" in sqls[3]
    assert "status = 'RUNNING' AND \"leaseOwner\" = %s" in sqls[3]
    assert executed[3][1][0] == 1  # findingsCount
    assert len(execute_values) == 1


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ({"status": "FAILED", "leaseOwner": "OWNER", "cancelRequestedAt": None}, "lost"),
        (
            {"status": "RUNNING", "leaseOwner": "other:1:abcdef01", "cancelRequestedAt": None},
            "lost",
        ),
        ({"status": "RUNNING", "leaseOwner": "OWNER", "cancelRequestedAt": "now"}, "cancel"),
        (None, "lost"),
    ],
)
def test_persistence_rolls_back_and_writes_nothing_without_the_lease(
    api_main, job_lease, fake_db, execute_values, row, reason
):
    if row is not None and row["leaseOwner"] == "OWNER":
        row = {**row, "leaseOwner": job_lease.LEASE_OWNER}
    fake_db.script = [(None, 1), (row, 1 if row else 0)]

    with pytest.raises(api_main._JobInterrupted) as exc:
        _persist(api_main)

    expected = job_lease.CANCEL_REQUESTED if reason == "cancel" else job_lease.LEASE_LOST
    assert exc.value.reason == expected
    assert fake_db.rollbacks == 1 and fake_db.commits == 0
    assert len(fake_db.executed) == 2, "nothing may be written after the lock check fails"
    assert execute_values == []


def test_the_three_separate_transaction_helpers_are_gone(api_main):
    assert not hasattr(api_main, "_replace_discovery_findings")
    assert not hasattr(api_main, "_advance_engagement_status")


# ── 4. lease reaper ──────────────────────────────────────────────────────────


def test_reaper_distinguishes_leased_and_legacy_rows(api_main, job_lease, fake_db):
    fake_db.script = [(None, 2)]
    assert api_main._reap_stale_jobs() == 2
    sql, params = fake_db.executed[0]
    flat = _norm(sql)
    assert "status = 'RUNNING' AND (" in flat
    assert (
        '"heartbeatAt" IS NOT NULL AND "heartbeatAt" < NOW() - (%s * INTERVAL \'1 second\')' in flat
    )
    assert '"heartbeatAt" IS NULL AND "updatedAt" < NOW() - (%s * INTERVAL \'1 minute\')' in flat
    assert params == [
        api_main._CANCELLED_JOB_MESSAGE,
        api_main._NEVER_STARTED_JOB_ERROR,
        api_main._STALE_JOB_ERROR,
        job_lease.JOB_LEASE_SECONDS,
        api_main._STALE_JOB_MINUTES,
        job_lease.JOB_QUEUED_START_SECONDS,
    ]


def test_reaper_ends_queued_jobs_whose_start_never_arrived(api_main, job_lease, fake_db):
    fake_db.script = [(None, 1)]
    api_main._reap_stale_jobs()
    sql, _params = fake_db.executed[0]
    flat = _norm(sql)
    # A QUEUED row past the bound is reaped, keyed on createdAt (it has no heartbeat).
    assert "OR (status = 'QUEUED' AND \"createdAt\" < NOW() - (%s * INTERVAL '1 second'))" in flat
    # It gets the "never started" message; a cancel request still wins.
    assert (
        'CASE WHEN "cancelRequestedAt" IS NOT NULL THEN %s '
        "WHEN status = 'QUEUED' THEN %s ELSE %s END" in flat
    )
    assert job_lease.JOB_QUEUED_START_SECONDS == job_lease.JOB_LEASE_SECONDS
    assert api_main._NEVER_STARTED_JOB_ERROR == "Discovery never started — start it again."


def test_reaper_job_scope_covers_both_rules(api_main, fake_db):
    # "AND id = %s" must bind to the whole OR, not just the QUEUED branch.
    fake_db.script = [(None, 0)]
    api_main._reap_stale_jobs("job-1")
    sql, params = fake_db.executed[0]
    flat = _norm(sql)
    assert flat.startswith('UPDATE "DiscoveryJob"')
    where = flat[flat.index("WHERE ") + len("WHERE ") :]
    assert where.startswith("((status = 'RUNNING'")
    assert where.endswith("'1 second'))) AND id = %s")
    assert params[-1] == "job-1"


def test_reaper_maps_a_cancel_request_to_cancelled(api_main, fake_db):
    fake_db.script = [(None, 1)]
    api_main._reap_stale_jobs("job-1")
    sql, params = fake_db.executed[0]
    flat = _norm(sql)
    assert (
        'CASE WHEN "cancelRequestedAt" IS NULL THEN \'FAILED\'::"DiscoveryJobStatus" '
        "ELSE 'CANCELLED'::\"DiscoveryJobStatus\" END" in flat
    )
    assert 'CASE WHEN "cancelRequestedAt" IS NOT NULL THEN %s' in flat
    assert params[0] == api_main._CANCELLED_JOB_MESSAGE
    assert flat.endswith("AND id = %s") and params[-1] == "job-1"


# ── 4b. periodic reaper ──────────────────────────────────────────────────────


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_periodic_reaper_sweeps_repeatedly_and_survives_errors(job_lease):
    calls: list[int] = []

    def sweep() -> int:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db blip")
        return 1

    reaper = job_lease.PeriodicReaper(sweep, interval=0.01)
    reaper.start()
    try:
        assert _wait_for(lambda: len(calls) >= 3), "a failed sweep must not end reaping"
    finally:
        reaper.stop()
    assert not reaper.is_alive()
    settled = len(calls)
    time.sleep(0.05)
    assert len(calls) == settled, "no sweep may run after stop()"


def test_periodic_reaper_thread_is_a_daemon(job_lease):
    reaper = job_lease.PeriodicReaper(lambda: 0, interval=3600)
    reaper.start()
    try:
        assert reaper._thread.daemon
    finally:
        reaper.stop()
    assert not reaper.is_alive()


def test_lifespan_runs_the_reaper_periodically_until_shutdown(api_main, job_lease, monkeypatch):
    """A lease still fresh at startup (crash + fast restart) is reaped later, with no poll."""
    from fastapi.testclient import TestClient

    sweeps: list[str | None] = []
    monkeypatch.setattr(api_main, "DATABASE_URL", _DSN, raising=False)
    monkeypatch.setattr(
        api_main, "_reap_stale_jobs", lambda job_id=None: sweeps.append(job_id) or 0
    )
    monkeypatch.setattr(api_main, "_release_owned_jobs", lambda: 0)
    monkeypatch.setattr(api_main.db, "close_all", lambda: None)
    monkeypatch.setattr(job_lease, "JOB_REAP_INTERVAL_SECONDS", 0.01)
    with TestClient(api_main.app):
        # startup sweep + at least two periodic sweeps, all unscoped (every orphan)
        assert _wait_for(lambda: len(sweeps) >= 3)
    assert set(sweeps) == {None}
    stopped_at = len(sweeps)
    time.sleep(0.05)
    assert len(sweeps) == stopped_at, "the reaper must stop on shutdown"
    assert not any(t.name == "job-reaper" and t.is_alive() for t in threading.enumerate())


def test_lifespan_stops_the_reaper_before_releasing_and_closing(api_main, job_lease, monkeypatch):
    from fastapi.testclient import TestClient

    order: list[str] = []

    class _Reaper:
        def __init__(self, sweep, interval) -> None:
            order.append("reaper-init")
            assert sweep is api_main._reap_stale_jobs
            assert interval == job_lease.JOB_REAP_INTERVAL_SECONDS

        def start(self) -> None:
            order.append("reaper-start")

        def stop(self) -> None:
            order.append("reaper-stop")

    monkeypatch.setattr(api_main, "DATABASE_URL", _DSN, raising=False)
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: order.append("startup-reap") or 0)
    monkeypatch.setattr(job_lease, "PeriodicReaper", _Reaper)
    monkeypatch.setattr(api_main, "_release_owned_jobs", lambda: order.append("release") or 0)
    monkeypatch.setattr(api_main.db, "close_all", lambda: order.append("close"))
    with TestClient(api_main.app):
        assert order == ["startup-reap", "reaper-init", "reaper-start"]
    assert order[3:] == ["reaper-stop", "release", "close"]


def test_lifespan_without_database_starts_no_reaper(api_main, job_lease, monkeypatch):
    from fastapi.testclient import TestClient

    started: list[bool] = []

    class _Reaper:
        def __init__(self, *_a) -> None:
            started.append(True)

    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(job_lease, "PeriodicReaper", _Reaper)
    monkeypatch.setattr(api_main.db, "close_all", lambda: None)
    with TestClient(api_main.app):
        pass
    assert started == []


# ── 5. cancel endpoint ───────────────────────────────────────────────────────


def test_cancel_queued_job_ends_it_at_once(api_main, fake_db):
    fake_db.script = [({"status": "QUEUED"}, 1), (None, 1)]
    resp = _client(api_main).post("/discovery/jobs/job-1/cancel")
    assert resp.status_code == 200
    assert resp.json() == {"job_id": "job-1", "status": "CANCELLED", "cancel_requested": False}
    assert _norm(fake_db.executed[0][0]).endswith("FOR UPDATE")
    assert 'SELECT status, "heartbeatAt"' in _norm(fake_db.executed[0][0])
    update = _norm(fake_db.executed[1][0])
    assert "SET status = 'CANCELLED'" in update and "status = 'QUEUED'" in update
    assert fake_db.commits == 1


def test_cancel_running_job_requests_cooperative_stop(api_main, fake_db, monkeypatch):
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 0)
    fake_db.script = [({"status": "RUNNING", "heartbeatAt": _HEARTBEAT}, 1), (None, 1)]
    resp = _client(api_main).post("/discovery/jobs/job-1/cancel")
    assert resp.status_code == 200
    assert resp.json() == {"job_id": "job-1", "status": "RUNNING", "cancel_requested": True}
    update = _norm(fake_db.executed[1][0])
    assert '"cancelRequestedAt" = COALESCE("cancelRequestedAt", NOW())' in update
    assert "status = 'CANCELLED'" not in update
    # A legacy row (no heartbeat) keeps its updatedAt so the reap can still see it expired.
    assert (
        '"updatedAt" = CASE WHEN "heartbeatAt" IS NOT NULL THEN NOW() ELSE "updatedAt" END'
        in update
    )
    assert '"updatedAt" = NOW()' not in update


def test_cancel_running_job_with_expired_lease_is_reaped_to_cancelled(
    api_main, fake_db, monkeypatch
):
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 1)
    fake_db.script = [({"status": "RUNNING", "heartbeatAt": _HEARTBEAT}, 1), (None, 1)]
    resp = _client(api_main).post("/discovery/jobs/job-1/cancel")
    assert resp.json()["status"] == "CANCELLED"


def test_cancel_live_legacy_job_is_409_and_records_nothing(api_main, fake_db, monkeypatch):
    """An older image's worker never reads cancelRequestedAt: refuse instead of ignoring."""
    reaped: list[str] = []
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda job_id: reaped.append(job_id) or 0)
    fake_db.script = [({"status": "RUNNING", "heartbeatAt": None}, 1)]
    resp = _client(api_main).post("/discovery/jobs/job-1/cancel")
    assert resp.status_code == 409
    assert resp.json()["detail"] == api_main._LEGACY_CANCEL_CONFLICT
    assert len(fake_db.executed) == 1, "no cancelRequestedAt written for a legacy row"
    assert reaped == ["job-1"], "an expired legacy job is still reaped first"


def test_cancel_expired_legacy_job_is_reaped_and_reported_failed(api_main, fake_db, monkeypatch):
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 1)
    fake_db.script = [({"status": "RUNNING", "heartbeatAt": None}, 1)]
    resp = _client(api_main).post("/discovery/jobs/job-1/cancel")
    assert resp.status_code == 409
    assert "FAILED" in resp.json()["detail"]
    assert len(fake_db.executed) == 1


@pytest.mark.parametrize("status", ["COMPLETED", "FAILED", "CANCELLED"])
def test_cancel_finished_job_is_409_with_its_status(api_main, fake_db, status):
    fake_db.script = [({"status": status}, 1)]
    resp = _client(api_main).post("/discovery/jobs/job-1/cancel")
    assert resp.status_code == 409
    assert status in resp.json()["detail"]
    assert len(fake_db.executed) == 1 and fake_db.commits == 0


def test_cancel_unknown_job_is_404(api_main, fake_db):
    fake_db.script = [(None, 0)]
    assert _client(api_main).post("/discovery/jobs/nope/cancel").status_code == 404


def test_job_status_returns_heartbeat_and_cancel_request(api_main, fake_db, monkeypatch):
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 0)
    fake_db.script = [({"id": "job-1", "status": "RUNNING"}, 1)]
    _client(api_main).get("/discovery/jobs/job-1")
    select = fake_db.executed[0][0]
    assert '"heartbeatAt"' in select and '"cancelRequestedAt"' in select


def test_job_status_never_returns_stored_error_text(api_main, fake_db, monkeypatch):
    """CORE #324: errorMessage and progressLog (pre-#316 rows may hold provider text)
    are neither selected nor returned, whatever the row holds."""
    sentinel = "arn:aws:iam::123456789012:role/SENTINEL-324 RequestId: 5e1f-SENTINEL-324"
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 0)
    fake_db.script = [
        (
            {
                "id": "job-1",
                "status": "FAILED",
                "findingsCount": 0,
                "errorMessage": f"AccessDenied: {sentinel}",
                "progressLog": json.dumps([f"[00:00:00 UTC] BGP data skipped: {sentinel}"]),
            },
            1,
        )
    ]
    resp = _client(api_main).get("/discovery/jobs/job-1")
    assert resp.status_code == 200
    body = resp.json()
    assert "errorMessage" not in body and "progressLog" not in body
    assert "SENTINEL-324" not in resp.text
    assert body == {"id": "job-1", "status": "FAILED", "findingsCount": 0}
    select = fake_db.executed[0][0]
    assert '"errorMessage"' not in select and '"progressLog"' not in select


# ── 6. heartbeat and worker stop ─────────────────────────────────────────────


def test_heartbeat_renews_until_the_lease_is_lost(job_lease):
    answers = iter([job_lease.LEASE_HELD, job_lease.LEASE_HELD, job_lease.LEASE_LOST])
    calls: list[str] = []

    def renew(job_id: str) -> str:
        calls.append(job_id)
        return next(answers)

    lease = job_lease.JobLease("job-hb", renew, interval=0.01)
    lease.start()
    try:
        assert _wait_for(lambda: lease.reason is not None)
        lease.join(timeout=2)
        assert lease.reason == job_lease.LEASE_LOST
        assert len(calls) == 3, "the heartbeat must stop renewing once the lease is lost"
    finally:
        lease.stop()


def test_heartbeat_survives_a_renewal_error(job_lease):
    state = {"n": 0}

    def renew(_job_id: str) -> str:
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("db blip")
        return job_lease.CANCEL_REQUESTED

    lease = job_lease.JobLease("job-blip", renew, interval=0.01)
    lease.start()
    try:
        assert _wait_for(lambda: lease.reason is not None)
        assert lease.reason == job_lease.CANCEL_REQUESTED
    finally:
        lease.stop()


class _Topology:
    subscriptions: list = []

    def model_dump_json(self) -> str:
        return "{}"


def _patch_worker(api_main, monkeypatch, lease_factory, run=None):
    writes: list[dict] = []
    persisted: list[str] = []
    monkeypatch.setattr(api_main, "DATABASE_URL", _DSN, raising=False)
    monkeypatch.setattr(api_main, "EngagementStore", lambda **_k: object())
    monkeypatch.setattr(api_main, "generate_finops_findings", lambda t: [])
    monkeypatch.setattr(api_main, "generate_bcdr_findings", lambda t: [])
    monkeypatch.setattr(api_main, "rebuild_metrics", lambda *_a: 0)
    monkeypatch.setattr(api_main, "_start_job_lease", lease_factory)
    monkeypatch.setattr(api_main, "_update_job", lambda job_id, **kw: writes.append(kw) is None)
    monkeypatch.setattr(
        api_main, "_persist_discovery_result", lambda job_id, *a: persisted.append(job_id)
    )

    class _Discovery:
        def __init__(self, store, options, progress_callback=None) -> None:
            self.progress = progress_callback

        def run(self):
            if run is not None:
                run(self.progress)
            return _Topology()

    monkeypatch.setattr(api_main, "AzureDiscovery", _Discovery)
    return writes, persisted


def _request(api_main, job_id: str = "job-w"):
    return api_main.DiscoveryStartRequest(job_id=job_id, engagement_id="eng-1", tenant_id="t-1")


def test_heartbeat_loss_stops_the_worker_without_persisting(api_main, job_lease, monkeypatch):
    holder: dict = {}

    def factory(job_id: str):
        lease = job_lease.JobLease(job_id, lambda _j: job_lease.LEASE_LOST, interval=0.01)
        lease.start()
        holder["lease"] = lease
        return lease

    def run(_progress):
        assert _wait_for(lambda: holder["lease"].reason is not None)

    writes, persisted = _patch_worker(api_main, monkeypatch, factory, run)

    api_main._run_azure_discovery(_request(api_main))

    assert persisted == []
    assert not any("status" in w for w in writes), "a lost lease must write no terminal status"
    assert "job-w" not in api_main.job_lease._active, "the heartbeat must be stopped"


def test_cancel_request_ends_the_worker_cancelled(api_main, job_lease, monkeypatch):
    lease = job_lease.JobLease("job-w", lambda _j: job_lease.LEASE_HELD, interval=3600)

    def run(progress):
        lease.interrupt(job_lease.CANCEL_REQUESTED)
        progress("subscription scanned")  # the next checkpoint

    writes, persisted = _patch_worker(api_main, monkeypatch, lambda _j: lease, run)

    api_main._run_azure_discovery(_request(api_main))

    assert persisted == []
    final = writes[-1]
    assert final["status"] == "CANCELLED"
    assert final["errorMessage"] == api_main._CANCELLED_JOB_MESSAGE


def test_cancel_swallowed_by_the_sdk_is_still_honoured(api_main, job_lease, monkeypatch):
    """A checkpoint the SDK catches is raised again at the next one (sticky reason)."""
    lease = job_lease.JobLease("job-w", lambda _j: job_lease.LEASE_HELD, interval=3600)

    def run(progress):
        lease.interrupt(job_lease.CANCEL_REQUESTED)
        try:
            progress("inside the SDK")
        except Exception:  # noqa: BLE001 — simulating an SDK's broad except
            pass

    writes, persisted = _patch_worker(api_main, monkeypatch, lambda _j: lease, run)
    api_main._run_azure_discovery(_request(api_main))
    assert persisted == []
    assert writes[-1]["status"] == "CANCELLED"


def test_successful_worker_persists_once_and_stops_its_heartbeat(api_main, job_lease, monkeypatch):
    lease = job_lease.JobLease("job-w", lambda _j: job_lease.LEASE_HELD, interval=3600)
    lease.start()
    writes, persisted = _patch_worker(api_main, monkeypatch, lambda _j: lease)

    api_main._run_azure_discovery(_request(api_main))

    assert persisted == ["job-w"]
    assert not any(w.get("status") == "COMPLETED" for w in writes)
    lease.join(timeout=2)
    assert "job-w" not in api_main.job_lease._active


def test_aws_worker_uses_the_transactional_persistence(api_main):
    import inspect

    source = inspect.getsource(api_main._run_aws_discovery)
    assert "_persist_discovery_result(" in source
    assert "_attach_job_lease(" in source and "lease.stop()" in source


# ── 7. graceful shutdown ─────────────────────────────────────────────────────


def test_shutdown_releases_owned_jobs_and_stops_workers(api_main, job_lease, fake_db):
    lease = job_lease.JobLease("job-s", lambda _j: job_lease.LEASE_HELD, interval=3600)
    lease.start()
    try:
        fake_db.script = [(None, 1)]
        assert api_main._release_owned_jobs() == 1
        assert lease.reason == job_lease.SHUTTING_DOWN
        sql, params = fake_db.executed[0]
        flat = _norm(sql)
        assert "WHERE status = 'RUNNING' AND \"leaseOwner\" = %s" in flat
        assert "'FAILED'" in flat
        assert params == (
            api_main._SHUTDOWN_JOB_ERROR,
            api_main._CANCELLED_JOB_MESSAGE,
            job_lease.LEASE_OWNER,
        )
        assert fake_db.commits == 1
    finally:
        lease.stop()


def test_lifespan_exit_releases_before_closing_the_pool(api_main, monkeypatch):
    from fastapi.testclient import TestClient

    order: list[str] = []
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 0)
    monkeypatch.setattr(api_main, "_release_owned_jobs", lambda: order.append("release") or 0)
    monkeypatch.setattr(api_main.db, "close_all", lambda: order.append("close"))
    with TestClient(api_main.app):
        assert order == []
    assert order == ["release", "close"]


def test_lifespan_exit_survives_a_release_failure(api_main, monkeypatch):
    from fastapi.testclient import TestClient

    closed = threading.Event()

    def boom() -> int:
        raise RuntimeError("db gone")

    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 0)
    monkeypatch.setattr(api_main, "_release_owned_jobs", boom)
    monkeypatch.setattr(api_main.db, "close_all", closed.set)
    with TestClient(api_main.app):
        pass
    assert closed.is_set()


def test_lifespan_exit_with_a_stalled_db_is_bounded_and_leaves_the_pool_open(
    api_main, job_lease, monkeypatch
):
    """A release stalled in the database must not hang shutdown (CORE #164).

    The final sweep waits at most ``JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS`` and,
    while the release is still running, does not close the pool under it.
    """
    import time

    from fastapi.testclient import TestClient

    monkeypatch.setattr(job_lease, "JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS", 0.2)
    unblock = threading.Event()
    started = threading.Event()
    closed = threading.Event()

    def stalled() -> int:
        started.set()
        unblock.wait(10)
        return 0

    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 0)
    monkeypatch.setattr(api_main, "_release_owned_jobs", stalled)
    monkeypatch.setattr(api_main.db, "close_all", closed.set)
    try:
        began = time.monotonic()
        with TestClient(api_main.app):
            pass
        elapsed = time.monotonic() - began
        assert started.is_set()
        assert elapsed < 5
        assert not closed.is_set()
    finally:
        unblock.set()


def test_release_without_database_only_stops_workers(api_main, job_lease, monkeypatch):
    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    lease = job_lease.JobLease("job-n", lambda _j: job_lease.LEASE_HELD, interval=3600)
    lease.start()
    try:
        assert api_main._release_owned_jobs() == 0
        assert lease.reason == job_lease.SHUTTING_DOWN
    finally:
        lease.stop()


# ── PR #301 review: shutdown signal (finding 1) ──────────────────────────────


@pytest.fixture
def sigterm_restored():
    """Run with a recording SIGTERM handler installed; put the real one back after."""
    import signal

    calls: list[str] = []
    real = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda signum, _frame: calls.append(f"server {signum}"))
    try:
        yield calls
    finally:
        signal.signal(signal.SIGTERM, real)


def test_uvicorn_installs_its_signal_handlers_before_lifespan_startup():
    """The hook wraps uvicorn's handler, so uvicorn must have installed it first."""
    import inspect

    uvicorn_server = pytest.importorskip("uvicorn.server")
    serve = inspect.getsource(uvicorn_server.Server.serve)
    assert serve.index("capture_signals") < serve.index("self._serve(")
    inner = inspect.getsource(uvicorn_server.Server._serve)
    assert "self.startup(" in inner
    assert "signal.signal(" in inspect.getsource(uvicorn_server.Server.capture_signals)


def test_shutdown_signal_stops_an_active_worker_releases_then_chains(
    api_main, job_lease, monkeypatch, sigterm_restored
):
    import signal

    order = sigterm_restored
    lease = job_lease.JobLease("job-sig", lambda _j: job_lease.LEASE_HELD, interval=3600)
    lease.start()
    in_discovery = threading.Event()
    failed: list[tuple[str, str]] = []

    def run(progress):
        in_discovery.set()
        assert _wait_for(lambda: lease.reason is not None)
        progress("next region")  # the checkpoint after the signal

    _writes, persisted = _patch_worker(api_main, monkeypatch, lambda _j: lease, run)
    monkeypatch.setattr(
        api_main, "_fail_job", lambda job_id, message, _p: failed.append((job_id, message)) or True
    )

    def release() -> int:
        order.append(f"release (worker reason={lease.reason})")
        return 1

    monkeypatch.setattr(api_main, "_release_owned_jobs", release)
    worker = threading.Thread(target=api_main._run_azure_discovery, args=(_request(api_main),))
    worker.start()
    assert in_discovery.wait(5)

    originals = api_main._install_shutdown_signal_hooks()
    try:
        assert signal.SIGTERM in originals
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    finally:
        api_main._restore_signal_handlers(originals)
    worker.join(5)

    # Workers are told first, the owned jobs released, and only then the server's handler.
    assert order == [
        f"release (worker reason={job_lease.SHUTTING_DOWN})",
        f"server {int(signal.SIGTERM)}",
    ]
    assert not worker.is_alive()
    assert persisted == []
    assert failed == [("job-w", api_main._SHUTDOWN_JOB_ERROR)]
    assert "job-w" not in job_lease._active


def test_shutdown_signal_handler_survives_a_release_failure(
    api_main, monkeypatch, sigterm_restored
):
    import signal

    def boom() -> int:
        raise RuntimeError("db gone")

    monkeypatch.setattr(api_main, "_release_owned_jobs", boom)
    originals = api_main._install_shutdown_signal_hooks()
    try:
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    finally:
        api_main._restore_signal_handlers(originals)
    assert sigterm_restored == [f"server {int(signal.SIGTERM)}"], "must still chain"


def test_shutdown_hooks_are_restored_and_only_installed_on_the_main_thread(
    api_main, sigterm_restored
):
    import signal

    server_handler = signal.getsignal(signal.SIGTERM)
    originals = api_main._install_shutdown_signal_hooks()
    assert signal.getsignal(signal.SIGTERM) is not server_handler
    api_main._restore_signal_handlers(originals)
    assert signal.getsignal(signal.SIGTERM) is server_handler

    from_thread: list[dict] = []
    t = threading.Thread(
        target=lambda: from_thread.append(api_main._install_shutdown_signal_hooks())
    )
    t.start()
    t.join(5)
    assert from_thread == [{}]
    assert signal.getsignal(signal.SIGTERM) is server_handler


def test_lifespan_installs_and_restores_the_shutdown_hook(api_main, monkeypatch, sigterm_restored):
    import asyncio
    import signal

    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 0)
    monkeypatch.setattr(api_main, "_release_owned_jobs", lambda: 0)
    monkeypatch.setattr(api_main.db, "close_all", lambda: None)
    server_handler = signal.getsignal(signal.SIGTERM)
    seen: list[object] = []

    async def serve() -> None:
        async with api_main._lifespan(api_main.app):
            seen.append(signal.getsignal(signal.SIGTERM))

    asyncio.run(serve())
    assert seen and seen[0] is not server_handler
    assert signal.getsignal(signal.SIGTERM) is server_handler


def test_chain_ignores_an_ignored_signal(api_main):
    import signal

    api_main._chain_signal(signal.SIG_IGN, signal.SIGTERM, None)  # must not raise or exit
    api_main._chain_signal(None, signal.SIGTERM, None)


# ── PR #301 review: FAILED honours a cancel request (finding 2) ──────────────


def test_fail_job_chooses_cancelled_atomically(api_main, job_lease, fake_db):
    fake_db.script = [(None, 1)]
    assert api_main._fail_job("job-1", "boom", ["a"]) is True
    sql, params = fake_db.executed[0]
    flat = _norm(sql)
    assert (
        'SET status = CASE WHEN "cancelRequestedAt" IS NULL THEN \'FAILED\'::"DiscoveryJobStatus" '
        "ELSE 'CANCELLED'::\"DiscoveryJobStatus\" END" in flat
    )
    assert '"errorMessage" = CASE WHEN "cancelRequestedAt" IS NULL THEN %s ELSE %s END' in flat
    assert flat.endswith("WHERE id = %s AND status = 'RUNNING' AND \"leaseOwner\" = %s")
    assert params == (
        "boom",
        api_main._CANCELLED_JOB_MESSAGE,
        '["a"]',
        "job-1",
        job_lease.LEASE_OWNER,
    )
    fake_db.script = [(None, 0)]
    assert api_main._fail_job("job-1", "boom", []) is False


def test_worker_failure_goes_through_the_cancel_aware_write(api_main, job_lease, monkeypatch):
    lease = job_lease.JobLease("job-w", lambda _j: job_lease.LEASE_HELD, interval=3600)

    def run(_progress):
        raise RuntimeError("azure exploded")

    writes, persisted = _patch_worker(api_main, monkeypatch, lambda _j: lease, run)
    failed: list[str] = []
    monkeypatch.setattr(api_main, "_fail_job", lambda job_id, *_a: failed.append(job_id) or True)
    api_main._run_azure_discovery(_request(api_main))
    assert failed == ["job-w"]
    assert not any(w.get("status") == "FAILED" for w in writes)
    assert persisted == []


def test_no_worker_writes_an_unconditional_failed_status(api_main):
    import inspect

    for runner in (api_main._run_azure_discovery, api_main._run_aws_discovery):
        source = inspect.getsource(runner)
        assert 'status="FAILED"' not in source
        assert "_fail_job(" in source


# ── PR #301 review: heartbeat starts at claim (finding 3) ────────────────────


def test_heartbeat_starts_at_claim_and_is_handed_to_the_worker(api_main, fake_db, monkeypatch):
    received: list[object] = []
    heartbeat_at_submit: list[bool] = []

    def worker(_request, lease=None):
        received.append(lease)

    real_submit = api_main._discovery_pool.submit

    def submit(fn, *args):
        lease = args[1]
        heartbeat_at_submit.append(lease is not None and lease._thread.is_alive())
        return real_submit(fn, *args)

    monkeypatch.setattr(api_main, "_run_azure_discovery", worker)
    monkeypatch.setattr(api_main._discovery_pool, "submit", submit)
    fake_db.script = [({"id": "job-1"}, 1)]
    try:
        assert _client(api_main).post("/discovery/start", json=_azure_body()).status_code == 200
        _drain_pool(api_main)
        assert heartbeat_at_submit == [True], "the heartbeat must run before the worker starts"
        assert received and received[0] is api_main.job_lease._active["job-1"]
    finally:
        lease = api_main.job_lease._active.pop("job-1", None)
        if lease is not None:
            lease.stop()


def test_failed_submission_stops_the_heartbeat_releases_the_job_and_is_503(
    api_main, job_lease, fake_db, monkeypatch
):
    lease = job_lease.JobLease("job-sched", lambda _j: job_lease.LEASE_HELD, interval=3600)
    lease.start()

    def refuse(*_a):
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(api_main._discovery_pool, "submit", refuse)
    released: list[tuple[str, str]] = []
    monkeypatch.setattr(
        api_main, "_fail_job", lambda job_id, message, _p: released.append((job_id, message))
    )
    with pytest.raises(api_main.HTTPException) as caught:
        api_main._submit_worker(lambda *_a: None, _request(api_main, "job-sched"), lease)
    assert caught.value.status_code == 503
    lease.join(timeout=2)
    assert "job-sched" not in job_lease._active
    assert not lease._thread.is_alive()
    assert released == [("job-sched", api_main._RESTARTING_JOB_ERROR)]


def test_worker_attaches_the_handed_lease_instead_of_starting_another(
    api_main, job_lease, monkeypatch
):
    lease = job_lease.JobLease("job-w", lambda _j: job_lease.LEASE_HELD, interval=3600)
    lease.start()
    _writes, persisted = _patch_worker(
        api_main, monkeypatch, lambda _j: pytest.fail("must not start a second heartbeat")
    )
    api_main._run_azure_discovery(_request(api_main), lease)
    assert persisted == ["job-w"]
    assert lease._attached.is_set()
    assert "job-w" not in job_lease._active, "the worker's finally stops the handed lease"


def test_unattached_lease_stops_heartbeating_after_the_start_bound(job_lease):
    renewals: list[str] = []

    def renew(job_id: str) -> str:
        renewals.append(job_id)
        return job_lease.LEASE_HELD

    lease = job_lease.JobLease("job-orphan", renew, interval=0.01, worker_start_timeout=0.05)
    lease.start()
    try:
        assert _wait_for(lambda: lease.reason is not None)
        assert lease.reason == job_lease.LEASE_LOST
        lease.join(timeout=2)
        settled = len(renewals)
        time.sleep(0.05)
        assert len(renewals) == settled, "no renewal after the start bound"
    finally:
        lease.stop()


def test_attached_lease_outlives_the_start_bound(job_lease):
    lease = job_lease.JobLease(
        "job-live", lambda _j: job_lease.LEASE_HELD, interval=0.01, worker_start_timeout=0.03
    )
    lease.attach()
    lease.start()
    try:
        time.sleep(0.15)
        assert lease.reason is None
    finally:
        lease.stop()


def test_worker_start_bound_exceeds_the_lease(job_lease):
    assert job_lease.JOB_WORKER_START_SECONDS > job_lease.JOB_LEASE_SECONDS


# ── PR #301 review: AWS runner is checkpointed (finding 6) ───────────────────


def test_aws_worker_passes_its_checkpointed_log_to_discovery(api_main):
    import inspect

    source = inspect.getsource(api_main._run_aws_discovery)
    assert "AWSDiscovery(store, options, progress_callback=_log)" in source


# ── PR #301 re-review: shutdown latch (finding 1) ────────────────────────────


def test_lease_registered_after_the_shutdown_latch_is_interrupted_at_once(job_lease):
    job_lease.begin_shutdown()
    lease = job_lease.JobLease("job-late", lambda _j: job_lease.LEASE_HELD, interval=3600)
    try:
        lease.start()
        assert lease.reason == job_lease.SHUTTING_DOWN
    finally:
        lease.stop()


def test_start_that_claims_after_the_shutdown_sweep_is_503_and_released(
    api_main, job_lease, fake_db, monkeypatch
):
    monkeypatch.setattr(
        api_main, "_run_azure_discovery", lambda *_a: pytest.fail("must not schedule a worker")
    )
    released: list[tuple[str, str]] = []
    monkeypatch.setattr(
        api_main, "_fail_job", lambda job_id, message, _p: released.append((job_id, message))
    )
    job_lease.begin_shutdown()  # the signal sweep has already run
    fake_db.script = [({"id": "job-1"}, 1)]  # ...and this start's claim lands after it

    resp = _client(api_main).post("/discovery/start", json=_azure_body())

    assert resp.status_code == 503
    assert resp.json()["detail"] == api_main._RESTARTING_JOB_ERROR
    assert released == [("job-1", api_main._RESTARTING_JOB_ERROR)]
    assert "job-1" not in job_lease._active
    assert api_main._discovery_pool._executor is None, "no executor revived during shutdown"


def test_shutdown_signal_latches_before_it_sweeps(api_main, job_lease, monkeypatch):
    seen: list[bool] = []
    real_interrupt_all = job_lease.interrupt_all

    def interrupt_all(reason):
        seen.append(job_lease.is_shutting_down())
        return real_interrupt_all(reason)

    monkeypatch.setattr(job_lease, "interrupt_all", interrupt_all)
    monkeypatch.setattr(api_main, "_release_owned_jobs", lambda: 0)
    api_main._on_shutdown_signal()
    assert seen and seen[0] is True


def test_lifespan_resets_the_latch_then_latches_before_its_sweep(api_main, job_lease, monkeypatch):
    import asyncio

    order: list[str] = []
    real_interrupt_all = job_lease.interrupt_all

    def interrupt_all(reason):
        order.append(f"sweep latched={job_lease.is_shutting_down()}")
        return real_interrupt_all(reason)

    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 0)
    monkeypatch.setattr(api_main, "_release_owned_jobs", lambda: order.append("release") or 0)
    monkeypatch.setattr(api_main, "_install_shutdown_signal_hooks", lambda: {})
    monkeypatch.setattr(api_main.db, "close_all", lambda: None)
    monkeypatch.setattr(job_lease, "interrupt_all", interrupt_all)
    monkeypatch.setattr(
        api_main._discovery_pool, "shutdown", lambda: order.append("executor shutdown")
    )
    job_lease.begin_shutdown()  # left over from a previous serve in this process

    async def serve() -> None:
        async with api_main._lifespan(api_main.app):
            order.append(f"serving latched={job_lease.is_shutting_down()}")

    asyncio.run(serve())
    assert order == [
        "serving latched=False",
        "sweep latched=True",
        "executor shutdown",
        "release",
    ]


# ── PR #301 re-review: abandoned leases unregister (finding 2) ───────────────


def test_unattached_lease_that_times_out_is_unregistered(job_lease):
    lease = job_lease.JobLease(
        "job-abandoned", lambda _j: job_lease.LEASE_HELD, interval=0.01, worker_start_timeout=0.03
    )
    lease.start()
    try:
        assert _wait_for(lambda: lease.reason is not None)
        lease.join(timeout=2)
        assert not lease._thread.is_alive()
        assert "job-abandoned" not in job_lease._active
    finally:
        lease.stop()


# ── PR #301 re-review: dedicated discovery executor (finding 3) ──────────────


def test_start_handler_takes_no_background_tasks(api_main):
    import inspect

    assert list(inspect.signature(api_main.start_discovery).parameters) == ["request"]


def test_discovery_runs_on_its_own_executor_and_cancel_is_served_meanwhile(
    api_main, job_lease, fake_db, monkeypatch
):
    running = threading.Event()
    release = threading.Event()
    thread_names: list[str] = []

    def worker(_request, lease=None):
        thread_names.append(threading.current_thread().name)
        running.set()
        release.wait(10)
        if lease is not None:
            lease.stop()

    monkeypatch.setattr(api_main, "_run_azure_discovery", worker)
    monkeypatch.setattr(api_main, "_reap_stale_jobs", lambda *_a: 0)
    fake_db.script = [({"id": "job-1"}, 1)]
    client = _client(api_main)
    try:
        # Returns while discovery is still running: nothing waits on the worker.
        assert client.post("/discovery/start", json=_azure_body()).status_code == 200
        assert running.wait(5)
        fake_db.script = [({"status": "RUNNING", "heartbeatAt": _HEARTBEAT}, 1), (None, 1)]
        cancel = client.post("/discovery/jobs/job-1/cancel")
        assert cancel.status_code == 200
        assert cancel.json()["cancel_requested"] is True
        assert not release.is_set()
    finally:
        release.set()
        _drain_pool(api_main)
    assert thread_names[0].startswith(api_main.DISCOVERY_THREAD_NAME_PREFIX)


def test_discovery_executor_is_bounded(api_main):
    future = api_main._discovery_pool.submit(lambda: None)
    future.result(5)
    executor = api_main._discovery_pool._executor
    assert executor._max_workers == api_main.DISCOVERY_MAX_WORKERS
    assert executor._thread_name_prefix == api_main.DISCOVERY_THREAD_NAME_PREFIX


def test_shutdown_cancels_queued_jobs_and_releases_them(api_main, job_lease, monkeypatch):
    monkeypatch.setattr(api_main, "DISCOVERY_MAX_WORKERS", 1)
    released: list[list[str]] = []
    monkeypatch.setattr(api_main, "_release_cancelled_jobs", lambda ids: released.append(ids) or 1)
    monkeypatch.setattr(api_main, "_fail_job", lambda *_a: pytest.fail("no per-job release"))
    busy = threading.Event()
    unblock = threading.Event()
    ran: list[str] = []

    def blocking(request, _lease=None):
        busy.set()
        unblock.wait(10)

    def queued(request, _lease=None):
        ran.append(request.job_id)

    api_main._submit_worker(blocking, _request(api_main, "job-busy"), None)
    assert busy.wait(5)
    lease = job_lease.JobLease("job-queued", lambda _j: job_lease.LEASE_HELD, interval=3600)
    lease.start()
    api_main._submit_worker(queued, _request(api_main, "job-queued"), lease)
    executor = api_main._discovery_pool._executor

    api_main._discovery_pool.shutdown()

    assert released == [["job-queued"]]
    assert "job-queued" not in job_lease._active
    unblock.set()
    executor.shutdown(wait=True)
    assert ran == [], "a cancelled queued job never runs"
    with pytest.raises(RuntimeError):
        job_lease.begin_shutdown()
        api_main._discovery_pool.submit(lambda: None)


# ── PR #301 re-review 2: admission backpressure (finding 3) ──────────────────


def test_backpressure_bound_covers_running_plus_queued(api_main):
    assert api_main.DISCOVERY_MAX_PENDING >= api_main.DISCOVERY_MAX_WORKERS
    assert api_main.DISCOVERY_RETRY_AFTER_SECONDS > 0


def test_start_at_capacity_is_503_with_retry_after_and_never_claims(
    api_main, job_lease, fake_db, monkeypatch
):
    monkeypatch.setattr(api_main, "DISCOVERY_MAX_PENDING", 2)
    monkeypatch.setattr(
        api_main, "_run_azure_discovery", lambda *_a: pytest.fail("must not schedule a worker")
    )
    assert api_main._discovery_pool.reserve_slot()
    assert api_main._discovery_pool.reserve_slot()

    resp = _client(api_main).post("/discovery/start", json=_azure_body())

    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == str(api_main.DISCOVERY_RETRY_AFTER_SECONDS)
    assert resp.json()["detail"] == api_main._DISCOVERY_BUSY_ERROR
    assert fake_db.executed == [], "the row must stay QUEUED: no claim at capacity"
    assert "job-1" not in job_lease._active
    assert api_main._discovery_pool.pending == 2


def test_accepted_job_holds_its_slot_until_it_finishes(api_main, fake_db, monkeypatch):
    running = threading.Event()
    finish = threading.Event()

    def worker(_request, lease=None):
        running.set()
        finish.wait(10)
        if lease is not None:
            lease.stop()

    monkeypatch.setattr(api_main, "_run_azure_discovery", worker)
    fake_db.script = [({"id": "job-1"}, 1)]
    try:
        assert _client(api_main).post("/discovery/start", json=_azure_body()).status_code == 200
        assert running.wait(5)
        assert api_main._discovery_pool.pending == 1
    finally:
        finish.set()
        _drain_pool(api_main)
    assert _wait_for(lambda: api_main._discovery_pool.pending == 0)


def test_refused_claim_gives_its_slot_back(api_main, fake_db, monkeypatch):
    monkeypatch.setattr(api_main, "_run_azure_discovery", lambda *_a: pytest.fail("no worker"))
    fake_db.script = [(None, 0), ({"status": "RUNNING"}, 1)]
    assert _client(api_main).post("/discovery/start", json=_azure_body()).status_code == 409
    assert api_main._discovery_pool.pending == 0


def test_refused_submission_gives_its_slot_back(api_main, job_lease, fake_db, monkeypatch):
    monkeypatch.setattr(api_main, "_run_azure_discovery", lambda *_a: pytest.fail("no worker"))
    monkeypatch.setattr(api_main, "_fail_job", lambda *_a: True)
    job_lease.begin_shutdown()
    fake_db.script = [({"id": "job-1"}, 1)]
    assert _client(api_main).post("/discovery/start", json=_azure_body()).status_code == 503
    assert api_main._discovery_pool.pending == 0


def test_job_cancelled_in_the_queue_gives_its_slot_back(api_main, job_lease, monkeypatch):
    monkeypatch.setattr(api_main, "DISCOVERY_MAX_WORKERS", 1)
    monkeypatch.setattr(api_main, "_fail_job", lambda *_a: True)
    busy = threading.Event()
    unblock = threading.Event()

    def blocking(_request, _lease=None):
        busy.set()
        unblock.wait(10)

    for job_id in ("job-busy", "job-queued"):
        assert api_main._discovery_pool.reserve_slot()
        api_main._submit_worker(blocking, _request(api_main, job_id), None)
    assert busy.wait(5)
    assert api_main._discovery_pool.pending == 2
    executor = api_main._discovery_pool._executor

    api_main._discovery_pool.shutdown()
    assert api_main._discovery_pool.pending == 1, "the cancelled queued job freed its slot"

    unblock.set()
    executor.shutdown(wait=True)
    assert api_main._discovery_pool.pending == 0


# ── PR #301 re-review 2: one polling helper (finding 2) ──────────────────────


def test_one_wait_helper_that_rechecks_after_the_deadline():
    """A second ``_wait_for`` silently shadowed the first one for every later test."""
    source = Path(__file__).read_text(encoding="utf-8")
    assert source.count("\ndef _wait_for(") == 1
    calls: list[int] = []
    # With no time left the loop never polls; only the final re-check can see the predicate.
    assert _wait_for(lambda: calls.append(1) or True, timeout=0)
    assert calls == [1]


# ── merge with CORE #193 (keyless AWS discovery) ─────────────────────────────

_AWS_ROLE = "arn:aws:iam::111111111111:role/CNA-ReadOnly"


def test_aws_start_refuses_a_bad_credential_source_before_any_slot_or_claim(
    api_main, fake_db, monkeypatch
):
    """The #193 credential-source refusal runs first: no slot taken, the row untouched."""
    monkeypatch.setattr(api_main, "_run_aws_discovery", lambda *_a: pytest.fail("no worker"))
    body = {
        "job_id": "job-1",
        "engagement_id": "eng-1",
        "platform": "AWS",
        "aws_role_arn": _AWS_ROLE,
        "aws_auth_mode": "ACCESS_KEY",
        "aws_access_key_id": "AKIAEXAMPLE",  # no secret: the mode's inputs are incomplete
    }

    resp = _client(api_main).post("/discovery/start", json=body)

    assert resp.status_code == api_main.status_for(api_main.Outcome.INVALID_REQUEST)
    assert resp.json()["detail"].startswith(api_main.STORED_AWS_CREDENTIAL_REFUSED_PREFIX)
    assert fake_db.executed == [], "refused before the claim: the row stays QUEUED"
    assert api_main._discovery_pool.pending == 0


def test_aws_refusal_is_written_by_the_owner_guarded_failure(
    api_main, job_lease, fake_db, monkeypatch
):
    """A categorised AWS refusal keeps its #193 message but is written owner-guarded,

    FAILED-or-CANCELLED in one UPDATE (CORE #164), never by an unconditional write.
    """
    from cna.modules.network.discovery import aws_discovery

    class _Refused:
        def __init__(self, _store, _options, progress_callback=None) -> None:
            pass

        def run(self):
            raise aws_discovery.AwsAssumeRoleError(
                f"{_AWS_ROLE} was refused.",
                category="assume_role_denied",
                remediation="Check the role's trust policy names this identity.",
            )

    monkeypatch.setattr(aws_discovery, "AWSDiscovery", _Refused)
    monkeypatch.setattr(api_main, "EngagementStore", lambda **_k: object())
    fake_db.script = [({"cancelRequestedAt": None}, 1)] * 20  # every progress write owns the job
    lease = job_lease.JobLease("job-a", lambda _j: job_lease.LEASE_HELD, interval=3600)
    request = api_main.DiscoveryStartRequest(
        job_id="job-a",
        engagement_id="eng-1",
        platform="AWS",
        aws_role_arn=_AWS_ROLE,
        aws_auth_mode="ACCESS_KEY",
        aws_access_key_id="AKIAEXAMPLE",
        aws_secret_access_key=uuid.uuid4().hex,
    )

    api_main._run_aws_discovery(request, lease)

    sql, params = fake_db.executed[-1]
    update = _norm(sql)
    assert 'CASE WHEN "cancelRequestedAt" IS NULL' in update
    assert "status = 'RUNNING' AND \"leaseOwner\" = %s" in update
    message = params[0]
    assert message.startswith("AWS discovery refused (assume_role_denied):")
    assert "Fix: Check the role's trust policy names this identity." in message
    assert params[-1] == job_lease.LEASE_OWNER


# ── PR #301 re-review 3: no blocking DB work in executor callbacks ───────────


class _BlockingConn(_Conn):
    """A connection whose every statement stalls until released (a hung database)."""

    def __init__(self, stall: float) -> None:
        super().__init__()
        self.release = threading.Event()
        self.stall = stall

    def cursor(self) -> _Cursor:
        conn = self

        class _Stalling(_Cursor):
            def execute(self, sql: str, params: Any = None) -> None:
                conn.release.wait(conn.stall)
                super().execute(sql, params)

        return _Stalling(self)


def test_shutdown_with_a_stalled_db_is_bounded_and_releases_in_one_update(
    api_main, job_lease, monkeypatch
):
    """Cancelled queued futures' callbacks run on the shutdown (event-loop) thread.

    They must not each do database I/O: with a hung database, shutdown waits at
    most ``JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS`` once, and the queued jobs are
    released by a single owner-guarded UPDATE.
    """
    bound = 0.2
    monkeypatch.setattr(job_lease, "JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS", bound)
    monkeypatch.setattr(api_main, "DISCOVERY_MAX_WORKERS", 1)
    conn = _BlockingConn(stall=3.0)
    monkeypatch.setattr(api_main, "DATABASE_URL", _DSN, raising=False)
    monkeypatch.setattr(api_main, "_get_db", lambda: conn)
    busy = threading.Event()
    unblock = threading.Event()

    def blocking(_request, _lease=None):
        busy.set()
        unblock.wait(10)

    api_main._submit_worker(blocking, _request(api_main, "job-busy"), None)
    assert busy.wait(5)
    queued = ["job-q1", "job-q2", "job-q3"]
    for job_id in queued:
        api_main._submit_worker(blocking, _request(api_main, job_id), None)
    executor = api_main._discovery_pool._executor

    started = time.monotonic()
    api_main._discovery_pool.shutdown()
    elapsed = time.monotonic() - started

    try:
        assert elapsed < bound + 1.0, f"shutdown blocked {elapsed:.2f}s on the database"
        conn.release.set()
        assert _wait_for(lambda: len(conn.executed) >= 1)
        assert len(conn.executed) == 1, "one batched UPDATE, not one per queued job"
        sql, params = conn.executed[0]
        update = _norm(sql)
        assert "WHERE id = ANY(%s) AND status = 'RUNNING' AND \"leaseOwner\" = %s" in update
        assert 'CASE WHEN "cancelRequestedAt" IS NULL' in update
        assert params[3] == queued and params[-1] == job_lease.LEASE_OWNER
        assert _wait_for(lambda: conn.commits == 1)
    finally:
        conn.release.set()
        unblock.set()
        executor.shutdown(wait=True)


def test_batched_release_sql_and_its_no_op_cases(api_main, fake_db, monkeypatch):
    fake_db.script = [(None, 2)]
    assert api_main._release_cancelled_jobs(["a", "b"]) == 2
    sql, params = fake_db.executed[0]
    assert "id = ANY(%s)" in _norm(sql)
    assert params[0] == api_main._RESTARTING_JOB_ERROR and params[3] == ["a", "b"]
    assert fake_db.commits == 1

    assert api_main._release_cancelled_jobs([]) == 0
    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    assert api_main._release_cancelled_jobs(["c"]) == 0
    assert len(fake_db.executed) == 1


# ── PR #301 re-review 5: re-entrant signal, bounded exit, attach race ────────


def test_a_second_signal_does_not_rerun_cleanup_but_still_chains(api_main, monkeypatch):
    import signal

    chained: list[int] = []
    cleanups: list[str] = []
    previous = signal.signal(signal.SIGTERM, lambda signum, _frame: chained.append(signum))
    try:
        originals = api_main._install_shutdown_signal_hooks()
        handler = signal.getsignal(signal.SIGTERM)

        def cleanup_interrupted_by_a_second_signal() -> None:
            cleanups.append("cleanup")
            if len(cleanups) == 1:
                handler(signal.SIGTERM, None)  # nested signal during the first cleanup

        monkeypatch.setattr(api_main, "_on_shutdown_signal", cleanup_interrupted_by_a_second_signal)
        handler(signal.SIGTERM, None)
        assert cleanups == ["cleanup"], "a nested signal must not re-enter cleanup"
        assert chained == [signal.SIGTERM, signal.SIGTERM], "every signal reaches uvicorn"
        api_main._restore_signal_handlers(originals)
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_discovery_workers_are_daemon_threads(api_main):
    started = threading.Event()
    unblock = threading.Event()

    def blocked() -> None:
        started.set()
        unblock.wait(10)

    future = api_main._discovery_pool.submit(blocked)
    try:
        assert started.wait(5)
        workers = [
            t
            for t in threading.enumerate()
            if t.name.startswith(api_main.DISCOVERY_THREAD_NAME_PREFIX)
        ]
        assert workers and all(t.daemon for t in workers)
    finally:
        unblock.set()
        future.result(5)


def test_a_blocked_discovery_worker_does_not_hold_process_exit(tmp_path):
    """Interpreter exit must not join a worker stuck in an SDK call or SQL statement."""
    import os
    import subprocess

    script = tmp_path / "exit_with_blocked_worker.py"
    script.write_text(
        "import importlib.util, sys, threading\n"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
        f"spec = importlib.util.spec_from_file_location('m', {str(_API_MAIN)!r})\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "sys.modules['m'] = m\n"
        "spec.loader.exec_module(m)\n"
        "started = threading.Event()\n"
        "def blocked():\n"
        "    started.set()\n"
        "    threading.Event().wait()\n"
        "m._discovery_pool.submit(blocked)\n"
        "assert started.wait(10)\n"
        "m.job_lease.begin_shutdown()\n"
        "m._discovery_pool.shutdown()\n"
        "print('exiting')\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    result = subprocess.run(  # noqa: S603 — fixed interpreter and a script this test wrote
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        cwd=str(_REPO_ROOT),
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "exiting" in result.stdout


def test_attach_and_the_start_deadline_are_one_locked_decision(job_lease):
    lease = job_lease.JobLease("job-attach", lambda _j: job_lease.LEASE_HELD, interval=3600)
    attached = threading.Event()
    with lease._lock:
        attacher = threading.Thread(target=lambda: (lease.attach(), attached.set()))
        attacher.start()
        assert not attached.wait(0.2), "attach must wait for the lease lock"
    assert attached.wait(5)
    attacher.join(5)


def test_an_idle_discovery_worker_keeps_no_reference_to_its_last_job(api_main):
    """The request carries decrypted credentials; an idle worker must not pin it."""
    import gc
    import weakref

    class _Request:
        pass

    request = _Request()
    ref = weakref.ref(request)
    future = api_main._discovery_pool.submit(lambda _r: None, request)
    future.result(5)
    del request, future
    for _ in range(50):
        gc.collect()
        if ref() is None:
            break
        time.sleep(0.02)
    assert ref() is None, "the idle worker still references the finished job's arguments"


def test_a_progress_write_reads_back_a_committed_cancel(api_main, job_lease, fake_db):
    """A cancel committed after the last heartbeat stops the worker at its next checkpoint."""
    lease = job_lease.JobLease("job-c", lambda _j: job_lease.LEASE_HELD, interval=3600)
    fake_db.script = [({"cancelRequestedAt": "2026-12-21T00:00:00Z"}, 1)]
    with pytest.raises(api_main._JobInterrupted) as stopped:
        api_main._record_progress("job-c", lease, ["Scanning account 2 of 5"])
    assert stopped.value.reason == job_lease.CANCEL_REQUESTED
    assert 'RETURNING "cancelRequestedAt"' in fake_db.executed[0][0]


def test_an_abandoned_queued_job_frees_its_admission_slot(api_main, job_lease, monkeypatch):
    monkeypatch.setattr(api_main, "DISCOVERY_MAX_WORKERS", 1)
    noted: list[str] = []
    monkeypatch.setattr(api_main._discovery_pool, "note_cancelled", noted.append)
    busy = threading.Event()
    unblock = threading.Event()
    ran: list[str] = []

    def blocking(request, _lease=None):
        busy.set()
        unblock.wait(10)

    def queued(request, _lease=None):
        ran.append(request.job_id)

    assert api_main._discovery_pool.reserve_slot()
    api_main._submit_worker(blocking, _request(api_main, "job-busy"), None)
    assert busy.wait(5)
    assert api_main._discovery_pool.reserve_slot()
    lease = job_lease.JobLease(
        "job-stuck", lambda _j: job_lease.LEASE_HELD, interval=0.05, worker_start_timeout=0.1
    )
    lease.start()
    try:
        api_main._submit_worker(queued, _request(api_main, "job-stuck"), lease)
        deadline = time.monotonic() + 5
        while api_main._discovery_pool.pending > 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert api_main._discovery_pool.pending == 1, "the abandoned job's slot is freed at once"
        assert lease.reason == job_lease.LEASE_LOST
        assert noted == [], "an abandoned job is not queued for the shutdown release"
    finally:
        unblock.set()
        _drain_pool(api_main)
    assert ran == [], "abandoned queued work never runs"


def test_a_cancelled_queued_job_releases_its_request_while_workers_are_busy(api_main, monkeypatch):
    import gc
    import weakref

    monkeypatch.setattr(api_main, "DISCOVERY_MAX_WORKERS", 1)
    busy = threading.Event()
    unblock = threading.Event()

    class _Request:
        pass

    def blocking() -> None:
        busy.set()
        unblock.wait(10)

    first = api_main._discovery_pool.submit(blocking)
    try:
        assert busy.wait(5)
        request = _Request()
        ref = weakref.ref(request)
        queued = api_main._discovery_pool.submit(lambda _r: None, request)
        del request
        assert queued.cancel()
        del queued
        gc.collect()
        assert ref() is None, "a cancelled queued item still pins its request"
    finally:
        unblock.set()
        first.result(5)
