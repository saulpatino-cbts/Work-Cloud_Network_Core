"""CNA API — discovery orchestration layer.

Accepts discovery jobs from cna-web, runs the Azure discovery engine in
background tasks, maps the resulting topology to security findings, and writes
everything back to PostgreSQL.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import signal
import sys
import threading
import unicodedata
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from tempfile import mkdtemp
from typing import Any

import psycopg2
import psycopg2.extras
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

# Ensure the repo root is on the path so `cna` package is importable.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
# The API directory is also importable so its standalone middleware module
# resolves both in the container entrypoint and in local TestClient runs.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from request_body_limit import RequestBodyLimitMiddleware

from cna.api_errors import sanitize_downstream_error
from cna.api_status import Outcome, status_for
from cna.core.auth import (
    API_AWS_CREDENTIAL_SOURCES,
    AWS_TEST_CONNECTION_SESSION_NAME,
    AWS_TEST_CONNECTION_SESSION_SECONDS,
    AwsCredentialSource,
    CredentialSourceError,
    parse_aws_role_arn,
    validate_aws_credential_source,
)
from cna.core.exceptions import CNAAuthError
from cna.core.finding_taxonomy import classify_traffic_direction
from cna.core.logging_config import JSONFormatter
from cna.core.persistence import EngagementStore
from cna.modules.network.analysis import (
    generate_bcdr_findings,
    generate_finops_findings,
)
from cna.modules.network.discovery.azure_discovery import (
    AZURE_BLOCK_REMEDIATION,
    AzureDiscovery,
    AzureDiscoveryOptions,
)
from cna.modules.network.discovery.azure_permissions import (
    discovery_blocked_recommendation,
)
from cna.modules.network.discovery.provider_errors import (
    ACCESS_DENIED,
    # Blocked-subscription finding text (CORE #312) lives with the display
    # check that must recognise it exactly (CORE #319).
    BLOCKED_FINDING_CAUSES,
    BLOCKED_FINDING_DESCRIPTION,
    BLOCKED_FINDING_LEGACY_DESCRIPTION,
    BLOCKED_FINDING_MISSING_REASON,
    BLOCKED_FINDING_TITLE_PREFIX,
    BLOCKED_FINDING_UNKNOWN_REASON,
    block_reason_category,
)


def _configure_structured_logging() -> None:
    """Emit API log records as single-line JSON (level + message + context).

    Requirement 8.2: an error the API emits must be captured as a *structured*
    log record. ``logging.basicConfig`` alone produces unstructured plain-text
    lines, so a JSON error surfaced by ``logger.exception(...)`` could not be
    parsed downstream. Attaching the core engine's :class:`JSONFormatter` to a
    stdout handler on the root logger makes every emitted record (including the
    ``cna-api`` logger and the ``cna`` engine loggers) a parseable JSON object
    carrying at least ``level`` and ``message``, so Container Apps / Log
    Analytics can ingest and query them.
    """
    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JSONFormatter())
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)


_configure_structured_logging()
logger = logging.getLogger("cna-api")

_MIN_ZONE_REDUNDANCY = 2
_MIN_NIC_COUNT = 2
_LOG_RETENTION_MIN_DAYS = 90
_GW_HIGH_UTILIZATION_PCT = 80
MAX_REQUEST_BODY_BYTES = 1_048_576

# The container starts uvicorn with module path "apps.cna-api.main" from /app,
# so only /app is on sys.path — make the API directory importable so the
# absolute `routers.*` imports resolve in both container and local runs.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from auth import BearerTokenMiddleware  # noqa: E402, I001
import db  # noqa: E402, I001
import job_lease  # noqa: E402, I001
from routers.chat import router as chat_router  # noqa: E402, I001
from routers.chat import ByoConfigObserver  # noqa: E402
from routers.metrics import rebuild_metrics  # noqa: E402
from routers.metrics import router as metrics_router  # noqa: E402
from routers.reports import router as reports_router  # noqa: E402
from routers.diagrams import router as diagrams_router  # noqa: E402

DATABASE_URL = os.environ.get("DATABASE_URL", "")
# Shared bearer secret the web tier must present (SEC-001). Empty in local dev.
CNA_API_TOKEN = os.environ.get("CNA_API_TOKEN", "")
# Set by the appliance Terraform ("azure" | "aws"); empty means local dev.
CNA_APPLIANCE_CLOUD = os.environ.get("CNA_APPLIANCE_CLOUD", "")

# Legacy rule only (CORE #164): a RUNNING job with no heartbeatAt was started
# by an image older than the job lease; if its updatedAt (bumped by every
# progress line — see _log) is older than this it has no live owner and is
# reaped to FAILED (REL-001 / DATA-003). Leased jobs use JOB_LEASE_SECONDS.


def _parse_stale_job_minutes(raw: str | None) -> int:
    """Parse ``CNA_STALE_JOB_MINUTES`` as a positive integer.

    A non-integer or non-positive value would either crash import with a bare
    ``ValueError`` or (for zero / negative) make the reaper fail every RUNNING
    job on each poll, so both are refused at startup with a clear message.
    """
    text = "30" if raw is None or raw.strip() == "" else raw.strip()
    try:
        minutes = int(text)
    except ValueError as exc:
        raise SystemExit(
            f"CNA_STALE_JOB_MINUTES must be a positive integer number of minutes, got {text!r}."
        ) from exc
    if minutes <= 0:
        raise SystemExit(
            f"CNA_STALE_JOB_MINUTES must be greater than zero, got {minutes} — a zero or "
            "negative threshold would mark every running discovery job as failed."
        )
    return minutes


_STALE_JOB_MINUTES = _parse_stale_job_minutes(os.environ.get("CNA_STALE_JOB_MINUTES"))
_STALE_JOB_ERROR = (
    "Discovery stopped reporting progress (the API restarted or the job was "
    "interrupted). Start discovery again."
)
# Written when this process shuts down with jobs it still owns (CORE #164).
_SHUTDOWN_JOB_ERROR = "Discovery was interrupted by an API restart — start discovery again."
# Written (and returned with the 503) when a start claims a job after this
# process began shutting down, or its worker could not be scheduled (CORE #164).
_RESTARTING_JOB_ERROR = "The API is restarting — start discovery again."
# Written when an operator cancels a job (CORE #164).
_CANCELLED_JOB_MESSAGE = "Discovery was cancelled at the operator's request."
# Written when a QUEUED job is reaped because its /discovery/start never arrived
# (CORE #164). Same text the web's own reap rule writes.
_NEVER_STARTED_JOB_ERROR = "Discovery never started — start it again."
# The PostgreSQL enum Prisma created for DiscoveryJob.status. A CASE expression
# yields text, which PostgreSQL will not assign to an enum column without a cast.
_JOB_STATUS_TYPE = '"DiscoveryJobStatus"'
# status = 'FAILED', or 'CANCELLED' when an operator asked to cancel the job.
_FAILED_OR_CANCELLED_STATUS = (
    f"CASE WHEN \"cancelRequestedAt\" IS NULL THEN 'FAILED'::{_JOB_STATUS_TYPE} "
    f"ELSE 'CANCELLED'::{_JOB_STATUS_TYPE} END"
)
_FAILED_OR_CANCELLED_MESSAGE = 'CASE WHEN "cancelRequestedAt" IS NULL THEN %s ELSE %s END'
# What _claim_job reports when the job row does not exist at all.
_JOB_MISSING = "MISSING"
# Discovery workers run on a dedicated bounded executor, not the anyio
# threadpool that serves sync request handlers: a burst of long discoveries
# could otherwise take every handler thread and starve /discovery/jobs/{id}/cancel
# — the request that exists to stop them. Jobs beyond this many wait in the
# executor queue with their heartbeat running (see JOB_WORKER_START_SECONDS).
DISCOVERY_MAX_WORKERS = 8
DISCOVERY_THREAD_NAME_PREFIX = "cna-discovery"
# Backpressure: at most this many discovery jobs may be accepted by this process
# at once — running plus waiting in the executor queue. Each accepted job holds
# a claimed lease and a heartbeat thread, so the queue must not grow without
# bound. A start beyond it is refused with 503 *before* the claim, so the row
# stays QUEUED: the web fails it while QUEUED, or the reaper does after
# JOB_QUEUED_START_SECONDS.
DISCOVERY_MAX_PENDING = 32
# Retry-After on that 503: roughly one heartbeat, long enough for a slot to free.
DISCOVERY_RETRY_AFTER_SECONDS = 30
_DISCOVERY_BUSY_ERROR = (
    "This API is already running or queueing its maximum number of discovery jobs — retry shortly."
)
# Detail of the 409 for cancelling a RUNNING job started by an API image older
# than the lease: its worker never reads cancelRequestedAt, so a cancel would
# be recorded and then silently ignored.
_LEGACY_CANCEL_CONFLICT = (
    "This job was started by an older API version and cannot be cancelled; "
    "it will finish or be reaped."
)

if not DATABASE_URL:
    logger.warning(
        "DATABASE_URL is not set — discovery results will NOT be persisted. "
        "Jobs, findings, and metrics writes will be silently skipped until it is configured."
    )


def _api_version() -> str:
    """Report the installed ``cna`` package version, or ``"unknown"``.

    The version is single-sourced from package metadata (pyproject) rather than
    a literal that drifts from the release. A source checkout with no installed
    dist reports ``"unknown"`` instead of a stale hardcoded number.
    """
    try:
        return _pkg_version("cna")
    except PackageNotFoundError:
        return "unknown"


def _validate_startup_config(env: Mapping[str, str]) -> None:
    """Fail fast on a misconfigured appliance deployment (PY-001 / SEC-001).

    Appliance mode is signalled by ``CNA_APPLIANCE_CLOUD``. In that mode both a
    database and the shared API token are mandatory; booting without them puts
    the API into the silent no-op / unauthenticated states that the audit
    flagged, so the process refuses to start instead. In local dev (no
    appliance cloud) an unauthenticated API is allowed with one warning.
    """
    appliance = bool(env.get("CNA_APPLIANCE_CLOUD"))
    token = env.get("CNA_API_TOKEN", "")
    database_url = env.get("DATABASE_URL", "")

    if appliance and not database_url:
        raise SystemExit(
            "DATABASE_URL is not set but CNA_APPLIANCE_CLOUD is — refusing to start. "
            "The appliance Terraform must inject DATABASE_URL as a container secret."
        )
    if appliance and not token:
        raise SystemExit(
            "CNA_API_TOKEN is not set but CNA_APPLIANCE_CLOUD is — refusing to start. "
            "The appliance Terraform must inject CNA_API_TOKEN as a container secret "
            "on both the api and the web containers."
        )
    if not token and not appliance:
        logger.warning(
            "CNA_API_TOKEN is not set and CNA_APPLIANCE_CLOUD is unset (local dev) — "
            "the API will accept UNAUTHENTICATED requests. Never run this way in production."
        )


_validate_startup_config(os.environ)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Reap orphaned jobs on startup and periodically; release this process's jobs on shutdown.

    Startup (REL-001, CORE #164): a RUNNING job whose lease has expired has no
    live owner and is reaped, and so is a QUEUED job whose start never arrived.
    Keyed on the lease, so it is safe while another API task or revision is
    still running its own jobs. A job whose lease was still fresh at startup (a
    crash followed by a fast restart) expires later, and the web reads job rows
    straight from the database rather than through the status poll, so a
    :class:`job_lease.PeriodicReaper` sweeps every ``JOB_REAP_INTERVAL_SECONDS``
    while the process runs. Shutdown: discovery workers run on their own bounded
    executor (:data:`_discovery_pool`), so uvicorn's drain does not wait for them;
    the shutdown-signal hook installed here still stops the workers and releases
    their jobs the moment SIGTERM/SIGINT arrives (:func:`_on_shutdown_signal`). On
    exit the original handlers are restored, the shutdown latch is set (a start
    that claims from now on is refused), running workers are told to stop, the
    executor's queued jobs are cancelled and released, the reaper stops, and the
    jobs this process still owns are marked FAILED. All of it is best effort — a
    failure never blocks startup or shutdown.
    """
    job_lease.reset_shutdown()
    try:
        reaped = _reap_stale_jobs()
        if reaped:
            logger.warning("startup reaper marked %d stale discovery job(s) as ended", reaped)
    except Exception:
        logger.exception("startup stale-job reaper failed")
    # CORE #179 / #318: record this process's AI configuration (the BYO
    # configuration epoch) and retire an ack it does not cover, even if no chat
    # reads it before a revert. One background task per process, in every mode,
    # re-observing every 60 s after a commit and retrying a failure with
    # backoff (an invalid configuration withdraws the ack and records nothing,
    # logged once); startup waits for the first attempt only up to
    # BYO_ACK_STARTUP_TIMEOUT_SECONDS and never cancels or duplicates it.
    # Cancelled at shutdown.
    byo_config_observer = ByoConfigObserver()
    byo_config_observer.start()
    await byo_config_observer.wait_first_attempt()
    reaper: job_lease.PeriodicReaper | None = None
    if DATABASE_URL:
        reaper = job_lease.PeriodicReaper(_reap_stale_jobs, job_lease.JOB_REAP_INTERVAL_SECONDS)
        reaper.start()
    original_signal_handlers = _install_shutdown_signal_hooks()
    try:
        yield
    finally:
        _restore_signal_handlers(original_signal_handlers)
        job_lease.begin_shutdown()
        job_lease.interrupt_all(job_lease.SHUTTING_DOWN)
        try:
            _discovery_pool.shutdown()
        except Exception:
            logger.exception("shutting down the discovery executor failed")
        if reaper is not None:
            reaper.stop()
        # Waits (bounded, never cancelling it) for an observation attempt still
        # in its worker thread, so the pool below is closed after it commits or
        # rolls back rather than under it.
        await byo_config_observer.stop()
        # The final sweep runs off the event loop, bounded like the signal path:
        # db.py bounds only pool acquisition, not statement execution.
        if _run_bounded(_release_owned_jobs_on_exit, "job-release-on-exit"):
            # Return every pooled connection to the server on shutdown (T-704).
            db.close_all()
        else:
            # Closing the pool under a release still in flight would break its
            # connection; process exit closes the sockets, and any row the
            # release did not reach is ended by lease expiry on another task.
            logger.warning(
                "shutdown: releasing this process's discovery jobs is still running after "
                "%ss; leaving the connection pool open",
                job_lease.JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS,
            )


app = FastAPI(title="CNA API", version=_api_version(), lifespan=_lifespan)
app.add_middleware(
    RequestBodyLimitMiddleware,
    max_body_size=MAX_REQUEST_BODY_BYTES,
)
app.include_router(metrics_router)
app.include_router(chat_router)
app.include_router(reports_router)
app.include_router(diagrams_router)


@app.exception_handler(db.PoolTimeout)
async def _handle_pool_timeout(_request, exc: db.PoolTimeout) -> JSONResponse:
    """503 when no pooled database connection frees up in time (T-704).

    The pool is bounded so a burst cannot exhaust the database server; a caller
    that waits past the budget is told to retry rather than handed a 500.
    """
    logger.warning("database connection pool timeout: %s", exc)
    return JSONResponse(
        status_code=status_for(Outcome.UNAVAILABLE),
        content={"detail": "database busy; retry shortly"},
        headers={"Retry-After": "2"},
    )


@app.exception_handler(RequestValidationError)
async def _handle_validation_error(_request, exc: RequestValidationError) -> JSONResponse:
    """Return validation errors without the request-body echo (PY-011).

    Pydantic v2 places the offending value in ``input`` and coercion detail in
    ``ctx``; for discovery requests ``input`` is the whole body, which carries
    plaintext cloud secrets. Strip both and return only ``loc``/``msg``/``type``.
    """
    safe = [{k: v for k, v in err.items() if k not in ("input", "ctx")} for err in exc.errors()]
    return JSONResponse(
        status_code=status_for(Outcome.INVALID_REQUEST),
        content={"detail": safe},
    )


# Enforce the shared bearer secret when it is configured. In local dev
# (CNA_API_TOKEN unset) no middleware is added — see _validate_startup_config,
# which already refused to start if that happens in appliance mode.
if CNA_API_TOKEN:
    app.add_middleware(BearerTokenMiddleware, token=CNA_API_TOKEN)


# ─── DB helpers ───────────────────────────────────────────────────────────────


def _get_db():
    """A pooled connection with ``with conn:`` transaction semantics (T-704).

    Every call site is ``with _get_db() as conn:``; the connection commits on a
    clean exit, rolls back on an exception, and returns to the pool either way.
    """
    return db.connection(DATABASE_URL)


class _JobInterrupted(Exception):
    """Ends a discovery worker that lost its lease or was cancelled (CORE #164).

    Raised at a checkpoint; the worker catches it and stops without writing
    findings. ``reason`` is :data:`job_lease.LEASE_LOST` or
    :data:`job_lease.CANCEL_REQUESTED`.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _update_job(job_id: str, *, lease: job_lease.JobLease | None = None, **kwargs: Any) -> bool:
    """Write columns of a job this process owns; ``False`` if it no longer does.

    Owner-guarded (CORE #164): the write applies only while the row is RUNNING
    and leased to this process, so a worker whose job was reaped, cancelled or
    released can never overwrite the state another actor wrote. Given the
    job's ``lease``, a cancellation already committed on the row interrupts it
    at once, without waiting for the next heartbeat. Local dev (no database)
    has nothing to guard and reports success.
    """
    if not DATABASE_URL:
        return True
    sets = ", ".join(f'"{k}" = %s' for k in kwargs)
    values = [*kwargs.values(), job_id, job_lease.LEASE_OWNER]
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f'UPDATE "DiscoveryJob" SET {sets}, "updatedAt" = NOW() '  # noqa: S608
                "WHERE id = %s AND status = 'RUNNING' AND \"leaseOwner\" = %s "
                'RETURNING "cancelRequestedAt"',
                values,
            )
            row = cur.fetchone()
        conn.commit()
    if row is None:
        return False
    if lease is not None and row["cancelRequestedAt"] is not None:
        lease.interrupt(job_lease.CANCEL_REQUESTED)
    return True


def _claim_job(job_id: str) -> str | None:
    """Claim a QUEUED job for this process; return ``None`` or the blocking status.

    One conditional UPDATE (CORE #164): only a QUEUED row moves to RUNNING, so a
    retried or doubled ``/discovery/start`` can never run one job twice. When
    nothing was claimed the row's current status is returned (``"MISSING"`` if
    there is no such row) for the caller's 409/404.
    """
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE "DiscoveryJob"
                   SET status = 'RUNNING', "startedAt" = NOW(), "leaseOwner" = %s,
                       "heartbeatAt" = NOW(), "updatedAt" = NOW()
                   WHERE id = %s AND status = 'QUEUED'
                   RETURNING id""",
                (job_lease.LEASE_OWNER, job_id),
            )
            if cur.fetchone():
                conn.commit()
                return None
            cur.execute('SELECT status FROM "DiscoveryJob" WHERE id = %s', (job_id,))
            row = cur.fetchone()
    return str(row["status"]) if row else _JOB_MISSING


def _renew_job_lease(job_id: str) -> str:
    """One heartbeat: renew the lease if this process still owns the job.

    ``updatedAt`` is bumped too: during a mixed rollout an older API revision
    reaps RUNNING rows on ``updatedAt`` alone (``CNA_STALE_JOB_MINUTES``), and
    must see a live job as live even while the engine prints no progress.
    """
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE "DiscoveryJob" SET "heartbeatAt" = NOW(), "updatedAt" = NOW()
                   WHERE id = %s AND status = 'RUNNING' AND "leaseOwner" = %s
                   RETURNING "cancelRequestedAt"
                """,
                (job_id, job_lease.LEASE_OWNER),
            )
            row = cur.fetchone()
        conn.commit()
    if not row:
        return job_lease.LEASE_LOST
    if row["cancelRequestedAt"] is not None:
        return job_lease.CANCEL_REQUESTED
    return job_lease.LEASE_HELD


def _start_job_lease(job_id: str) -> job_lease.JobLease | None:
    """Start the heartbeat for a claimed job; ``None`` in local dev (no database)."""
    if not DATABASE_URL:
        return None
    lease = job_lease.JobLease(job_id, _renew_job_lease)
    lease.start()
    return lease


def _checkpoint(lease: job_lease.JobLease | None) -> None:
    """Stop the worker here if its lease was lost or cancellation was requested."""
    if lease is not None and lease.reason is not None:
        raise _JobInterrupted(lease.reason)


def _record_progress(job_id: str, lease: job_lease.JobLease | None, progress: list[str]) -> None:
    """A worker's progress line: checkpoint, then an owner-guarded progress write.

    A write that matches no row means this process no longer owns the job (it
    was reaped or released), so the worker stops here instead of running on. A
    cancel already committed on the row is read back by the same write, so the
    worker stops before its next account or region rather than a heartbeat later.
    """
    _checkpoint(lease)
    if not _update_job(job_id, lease=lease, progressLog=json.dumps(progress)) and lease is not None:
        lease.interrupt(job_lease.LEASE_LOST)
        raise _JobInterrupted(lease.reason or job_lease.LEASE_LOST)
    _checkpoint(lease)


def _lease_verdict(row: Mapping[str, Any] | None) -> str | None:
    """Why a locked job row may not be completed by this process, or ``None``."""
    if not row or row["status"] != "RUNNING" or row["leaseOwner"] != job_lease.LEASE_OWNER:
        return job_lease.LEASE_LOST
    if row["cancelRequestedAt"] is not None:
        return job_lease.CANCEL_REQUESTED
    return None


def _insert_findings(
    cur: Any, engagement_id: str, credential_id: str | None, findings: list[dict]
) -> None:
    """Replace one credential's discovery findings, inside the caller's transaction.

    Deletes the credential's previous non-AI findings (other credentials are
    untouched) and inserts the fresh ones. Called only on a successful run, so a
    failed discovery keeps the previous data.
    """
    if credential_id:
        cur.execute(
            'DELETE FROM "Finding" WHERE "engagementId" = %s AND "credentialId" = %s AND "aiGenerated" = false',
            (engagement_id, credential_id),
        )
    if findings:
        psycopg2.extras.execute_values(
            cur,
            """INSERT INTO "Finding"
                 (id, "engagementId", "credentialId", title, severity, category,
                  description, recommendation, "aiGenerated",
                  "trafficDirection", region, "resourceType", "estCostImpact",
                  "createdAt", "updatedAt")
               VALUES %s""",
            [
                (
                    str(uuid.uuid4()),
                    engagement_id,
                    credential_id,
                    f["title"],
                    f["severity"],
                    f["category"],
                    f["description"],
                    f.get("recommendation", ""),
                    False,
                    f.get("traffic_direction") or None,
                    f.get("region") or None,
                    f.get("resource_type") or None,
                    f.get("est_cost_impact"),
                    datetime.now(UTC),
                    datetime.now(UTC),
                )
                for f in findings
            ],
        )


def _persist_discovery_result(
    job_id: str,
    engagement_id: str,
    credential_id: str | None,
    findings: list[dict],
    topology_json: str,
    progress: list[str],
) -> None:
    """Write a finished discovery in ONE transaction, or nothing at all (CORE #164).

    Locks the job row ``FOR UPDATE`` and verifies this process still owns a
    RUNNING, not-cancelled job; then replaces the credential's findings,
    advances the engagement out of DRAFT and marks the job COMPLETED, and
    commits. A crash anywhere leaves nothing half-written, and a worker whose
    job was reaped or cancelled meanwhile rolls back and raises
    :class:`_JobInterrupted` instead of overwriting it.
    """
    if not DATABASE_URL:
        return
    with _get_db() as conn:
        with conn.cursor() as cur:
            if credential_id:
                # Serialize findings replacement per credential across concurrent
                # jobs; the web's start claim takes the same key, always before
                # any job-row lock, so the lock order is consistent.
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (credential_id,))
            cur.execute(
                """SELECT status, "leaseOwner", "cancelRequestedAt"
                   FROM "DiscoveryJob" WHERE id = %s FOR UPDATE""",
                (job_id,),
            )
            verdict = _lease_verdict(cur.fetchone())
            if verdict is not None:
                conn.rollback()
                raise _JobInterrupted(verdict)
            _insert_findings(cur, engagement_id, credential_id, findings)
            cur.execute(
                """UPDATE "Engagement"
                   SET status = 'DISCOVERY', "updatedAt" = NOW()
                   WHERE id = %s AND status = 'DRAFT'""",
                (engagement_id,),
            )
            cur.execute(
                """UPDATE "DiscoveryJob"
                   SET status = 'COMPLETED', "completedAt" = NOW(), "findingsCount" = %s,
                       "topologyJson" = %s, "progressLog" = %s, "updatedAt" = NOW()
                   WHERE id = %s AND status = 'RUNNING' AND "leaseOwner" = %s""",
                (
                    len(findings),
                    topology_json,
                    json.dumps(progress),
                    job_id,
                    job_lease.LEASE_OWNER,
                ),
            )
        conn.commit()


def _end_interrupted_job(job_id: str, reason: str, progress: list[str]) -> None:
    """Finish a worker stopped at a checkpoint: CANCELLED if requested, else write nothing.

    A lost lease means another actor (the reaper, a shutdown) already ended the
    row; the owner guard in :func:`_update_job` makes a late write a no-op anyway.
    """
    if reason == job_lease.SHUTTING_DOWN:
        logger.warning("[job:%s] API shutting down — recording the job as interrupted", job_id)
        _fail_job(job_id, _SHUTDOWN_JOB_ERROR, progress)
        return
    if reason != job_lease.CANCEL_REQUESTED:
        logger.warning("[job:%s] lease lost — stopping without writing results", job_id)
        return
    logger.info("[job:%s] cancelled at the operator's request", job_id)
    _update_job(
        job_id,
        status="CANCELLED",
        errorMessage=_CANCELLED_JOB_MESSAGE,
        completedAt=datetime.now(UTC),
        progressLog=json.dumps([*progress, _CANCELLED_JOB_MESSAGE]),
    )


def _fail_job(job_id: str, message: str, progress: list[str]) -> bool:
    """End a job this process owns as FAILED — or CANCELLED if a cancel was requested.

    Status and message are chosen in the UPDATE itself, from the row's
    ``cancelRequestedAt``, so a cancel that lands while the worker is failing is
    never overwritten by FAILED. Owner-guarded like :func:`_update_job`; returns
    ``False`` when this process no longer owns the job. Local dev: no-op.
    """
    if not DATABASE_URL:
        return True
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                'UPDATE "DiscoveryJob" '  # noqa: S608 — fragments are module constants; values are bound
                f"SET status = {_FAILED_OR_CANCELLED_STATUS}, "
                f'"errorMessage" = {_FAILED_OR_CANCELLED_MESSAGE}, '
                '"progressLog" = %s, "completedAt" = NOW(), "updatedAt" = NOW() '
                "WHERE id = %s AND status = 'RUNNING' AND \"leaseOwner\" = %s",
                (
                    message,
                    _CANCELLED_JOB_MESSAGE,
                    json.dumps(progress),
                    job_id,
                    job_lease.LEASE_OWNER,
                ),
            )
            updated = cur.rowcount
        conn.commit()
    return updated > 0


def _reap_stale_jobs(job_id: str | None = None) -> int:
    """End RUNNING and QUEUED jobs that have no live owner (REL-001, CORE #164).

    A leased job (``heartbeatAt`` set) is orphaned once its heartbeat is older
    than ``JOB_LEASE_SECONDS`` — its process crashed or was killed. A job started
    by an image older than the lease (``heartbeatAt IS NULL``) keeps the old rule:
    ``updatedAt`` older than ``_STALE_JOB_MINUTES``. Either becomes FAILED with
    the "start again" message. A QUEUED job older than
    ``JOB_QUEUED_START_SECONDS`` never received its start and becomes FAILED
    with the "never started" message. Any of them becomes CANCELLED instead if
    an operator had asked to cancel it. ``leaseOwner`` is kept for diagnostics.
    Keyed on the lease, so it is safe with two overlapping API tasks. Passing
    ``job_id`` scopes the reap to one job (status poll, cancel); omitting it
    reaps every orphan (startup and the periodic reaper). Returns the number of
    rows updated.
    """
    if not DATABASE_URL:
        return 0
    # Every SET expression reads the row as it was before the UPDATE, so the
    # message CASE sees the original QUEUED / RUNNING status.
    sql = (
        'UPDATE "DiscoveryJob" '  # noqa: S608 — fragments are module constants; values are bound
        f"SET status = {_FAILED_OR_CANCELLED_STATUS}, "
        '"errorMessage" = CASE WHEN "cancelRequestedAt" IS NOT NULL THEN %s '
        "WHEN status = 'QUEUED' THEN %s ELSE %s END, "
        '"completedAt" = NOW(), "updatedAt" = NOW() '
        "WHERE ((status = 'RUNNING' AND ("
        '("heartbeatAt" IS NOT NULL AND "heartbeatAt" < NOW() - (%s * INTERVAL \'1 second\')) '
        'OR ("heartbeatAt" IS NULL AND "updatedAt" < NOW() - (%s * INTERVAL \'1 minute\')))) '
        "OR (status = 'QUEUED' AND \"createdAt\" < NOW() - (%s * INTERVAL '1 second')))"
    )
    params: list[Any] = [
        _CANCELLED_JOB_MESSAGE,
        _NEVER_STARTED_JOB_ERROR,
        _STALE_JOB_ERROR,
        job_lease.JOB_LEASE_SECONDS,
        _STALE_JOB_MINUTES,
        job_lease.JOB_QUEUED_START_SECONDS,
    ]
    if job_id is not None:
        sql += " AND id = %s"
        params.append(job_id)
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            reaped = cur.rowcount
        conn.commit()
    return reaped


def _release_owned_jobs() -> int:
    """On shutdown, stop this process's workers and end the jobs it owns (CORE #164).

    The rows are marked FAILED ("interrupted by an API restart"), or CANCELLED
    if cancellation had been requested, so the UI shows it at once instead of
    after lease expiry. The workers are told their lease is gone; their own
    late writes are owner-guarded no-ops. Returns the number of rows released.
    """
    interrupted = job_lease.interrupt_all(job_lease.SHUTTING_DOWN)
    if interrupted:
        logger.warning("shutdown: stopping %d running discovery job(s)", len(interrupted))
    if not DATABASE_URL:
        return 0
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                'UPDATE "DiscoveryJob" '  # noqa: S608 — fragments are module constants
                f"SET status = {_FAILED_OR_CANCELLED_STATUS}, "
                f'"errorMessage" = {_FAILED_OR_CANCELLED_MESSAGE}, '
                '"completedAt" = NOW(), "updatedAt" = NOW() '
                "WHERE status = 'RUNNING' AND \"leaseOwner\" = %s",
                (_SHUTDOWN_JOB_ERROR, _CANCELLED_JOB_MESSAGE, job_lease.LEASE_OWNER),
            )
            released = cur.rowcount
        conn.commit()
    return released


# Signals that start a graceful shutdown (ECS / Container Apps send SIGTERM).
_SHUTDOWN_SIGNALS: tuple[signal.Signals, ...] = (signal.SIGTERM, signal.SIGINT)


def _release_owned_jobs_quietly() -> None:
    try:
        _release_owned_jobs()
    except Exception:
        logger.exception("releasing this process's discovery jobs on a shutdown signal failed")


def _release_owned_jobs_on_exit() -> None:
    try:
        _release_owned_jobs()
    except Exception:
        logger.exception("releasing this process's discovery jobs on shutdown failed")


def _run_bounded(target: Callable[[], None], name: str) -> bool:
    """Run ``target`` on a daemon thread; wait at most ``JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS``.

    Returns True when it finished in time. Used on the event loop at shutdown,
    where a stalled database statement must not hang the process.
    """
    worker = threading.Thread(target=target, name=name, daemon=True)
    worker.start()
    worker.join(job_lease.JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS)
    return not worker.is_alive()


def _on_shutdown_signal() -> None:
    """A shutdown signal arrived: stop this process's workers and release their jobs.

    The shutdown latch is set first, so a ``/discovery/start`` that claims after
    this sweep is refused instead of starting a worker nobody stops. Workers are
    interrupted at once (they stop at their next checkpoint and record the job
    as interrupted, owner-guarded); the database release runs on its own thread
    and is waited for at most ``JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS``, because
    this runs on the event loop. Best effort: never raises.
    """
    try:
        job_lease.begin_shutdown()
        stopped = job_lease.interrupt_all(job_lease.SHUTTING_DOWN)
        if stopped:
            logger.warning("shutdown signal: stopping %d running discovery job(s)", len(stopped))
        releaser = threading.Thread(
            target=_release_owned_jobs_quietly, name="job-release-on-signal", daemon=True
        )
        releaser.start()
        releaser.join(job_lease.JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS)
    except Exception:
        logger.exception("handling a shutdown signal for discovery jobs failed")


def _chain_signal(original: Any, signum: int, frame: Any) -> None:
    """Hand the signal on to whatever handler was installed before ours."""
    if callable(original):
        original(signum, frame)
    elif original == signal.SIG_DFL:
        signal.signal(signum, signal.SIG_DFL)
        signal.raise_signal(signum)
    # SIG_IGN, or None (a handler not installed from Python): nothing to chain to.


def _install_shutdown_signal_hooks() -> dict[int, Any]:
    """Wrap the current SIGTERM/SIGINT handlers; return the originals to restore.

    Called at lifespan startup: uvicorn (0.56, ``Server.capture_signals``) has
    already installed its own handlers with ``signal.signal`` by then, so ours
    runs first and then chains to uvicorn's, which starts its normal graceful
    shutdown. ``signal.signal`` only works on the main thread; elsewhere (a test
    client's portal thread, an embedded server) nothing is installed.
    """
    if threading.current_thread() is not threading.main_thread():
        return {}
    originals: dict[int, Any] = {}
    # A second signal can arrive while the first cleanup holds a non-reentrant
    # lock (``begin_shutdown``, a lease's ``interrupt``); running cleanup again
    # from the nested handler would deadlock the main thread. Clean up once per
    # install; every signal still chains to uvicorn straight away.
    cleanup_started = threading.Event()
    for sig in _SHUTDOWN_SIGNALS:
        try:
            original = signal.getsignal(sig)

            def _handler(signum: int, frame: Any, _original: Any = original) -> None:
                if not cleanup_started.is_set():
                    cleanup_started.set()
                    _on_shutdown_signal()
                _chain_signal(_original, signum, frame)

            signal.signal(sig, _handler)
            originals[sig] = original
        except (ValueError, OSError):
            logger.warning("could not install the discovery shutdown hook for %s", sig)
    return originals


def _restore_signal_handlers(originals: Mapping[int, Any]) -> None:
    """Put back the handlers :func:`_install_shutdown_signal_hooks` wrapped."""
    for sig, original in originals.items():
        try:
            signal.signal(sig, original if original is not None else signal.SIG_DFL)
        except (ValueError, OSError):
            logger.warning("could not restore the original handler for signal %s", sig)


def _abandon_claim(job_id: str, lease: job_lease.JobLease | None) -> None:
    """Undo a claim whose worker will never run: stop the heartbeat, release the job.

    Owner-guarded (:func:`_fail_job`), so it never touches a job another process
    or the shutdown sweep already ended. Best effort: never raises.
    """
    if lease is not None:
        lease.stop()
    try:
        _fail_job(job_id, _RESTARTING_JOB_ERROR, [_RESTARTING_JOB_ERROR])
    except Exception:
        logger.exception("[job:%s] releasing an unscheduled discovery job failed", job_id)


def _release_cancelled_jobs(job_ids: list[str]) -> int:
    """End jobs whose queued worker was cancelled, in ONE owner-guarded UPDATE (CORE #164).

    FAILED with the "API is restarting" message, or CANCELLED if a cancel was
    requested (chosen in the UPDATE, like :func:`_fail_job`). Only rows this
    process still owns and that are still RUNNING are touched. Returns the
    number of rows released. Local dev: no-op.
    """
    if not job_ids or not DATABASE_URL:
        return 0
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                'UPDATE "DiscoveryJob" '  # noqa: S608 — fragments are module constants; values are bound
                f"SET status = {_FAILED_OR_CANCELLED_STATUS}, "
                f'"errorMessage" = {_FAILED_OR_CANCELLED_MESSAGE}, '
                '"progressLog" = %s, "completedAt" = NOW(), "updatedAt" = NOW() '
                "WHERE id = ANY(%s) AND status = 'RUNNING' AND \"leaseOwner\" = %s",
                (
                    _RESTARTING_JOB_ERROR,
                    _CANCELLED_JOB_MESSAGE,
                    json.dumps([_RESTARTING_JOB_ERROR]),
                    list(job_ids),
                    job_lease.LEASE_OWNER,
                ),
            )
            released = cur.rowcount
        conn.commit()
    return released


def _release_cancelled_jobs_quietly(job_ids: list[str]) -> None:
    try:
        released = _release_cancelled_jobs(job_ids)
        logger.warning("shutdown: released %d cancelled queued discovery job(s)", released)
    except Exception:
        logger.exception("releasing %d cancelled queued discovery job(s) failed", len(job_ids))


def _release_cancelled_jobs_bounded(job_ids: list[str]) -> None:
    """Run the batched release on its own daemon thread; wait at most the signal bound.

    Called from :meth:`_DiscoveryPool.shutdown`, which runs on the lifespan's
    event-loop thread: a stalled database must not hold shutdown for longer
    than ``JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS``. If the release does not finish
    in time it carries on in the background, and the heartbeat-free rows are
    still ended by the lifespan sweep or, failing that, by lease expiry.
    """
    releaser = threading.Thread(
        target=_release_cancelled_jobs_quietly,
        args=(job_ids,),
        name="job-release-cancelled",
        daemon=True,
    )
    releaser.start()
    releaser.join(job_lease.JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS)
    if releaser.is_alive():
        logger.warning(
            "shutdown: releasing %d cancelled queued job(s) is still running after %ss",
            len(job_ids),
            job_lease.JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS,
        )


def _on_worker_done(job_id: str, lease: job_lease.JobLease | None, future: Future[None]) -> None:
    """Executor callback: free the job's slot; note a job cancelled before it ran.

    Never does database I/O: ``executor.shutdown(cancel_futures=True)`` runs
    this synchronously, once per queued job, on the thread that shuts down (the
    event loop). A cancelled job's heartbeat is stopped here (in memory) and its
    id recorded; :meth:`_DiscoveryPool.shutdown` releases them all in one
    bounded, owner-guarded UPDATE.
    """
    try:
        if future.cancelled():
            if lease is not None and lease.reason == job_lease.LEASE_LOST:
                # Abandoned before any worker started (start deadline passed):
                # the lease already stopped; lease expiry ends the row.
                logger.warning("[job:%s] queued discovery dropped: no worker started", job_id)
                return
            logger.warning("[job:%s] queued discovery cancelled by shutdown — releasing", job_id)
            if lease is not None:
                lease.stop()
            _discovery_pool.note_cancelled(job_id)
            return
        exc = future.exception()
        if exc is not None:  # the runners catch their own errors; this is a backstop
            logger.error("[job:%s] discovery worker crashed", job_id, exc_info=exc)
    finally:
        _discovery_pool.release_slot()


class _WorkItem:
    """One queued call. Cancelling its future drops the call's references at once.

    The args carry the discovery request with decrypted cloud credentials; a
    queued item whose future is cancelled (shutdown, or a start-deadline
    abandonment) must not keep them alive until a worker reaches it.
    """

    __slots__ = ("args", "fn", "future")

    def __init__(self, future: Future[Any], fn: Callable[..., Any], args: tuple[Any, ...]) -> None:
        self.future: Future[Any] | None = future
        self.fn: Callable[..., Any] | None = fn
        self.args: tuple[Any, ...] = args

    def drop_if_cancelled(self, future: Future[Any]) -> None:
        if future.cancelled():
            self.fn, self.args = None, ()


class _DaemonThreadExecutor:
    """A bounded thread pool whose workers are daemon threads (CORE #164).

    ``ThreadPoolExecutor`` workers are joined at interpreter exit even after
    ``shutdown(wait=False)``, so a discovery blocked in a cloud SDK call or a SQL
    statement would hold the process open after a graceful shutdown. Daemon
    workers are not joined: by the time the interpreter exits their jobs have
    already been released (owner-guarded), and any row a worker still holds is
    ended by lease expiry on another task. Workers start lazily, up to
    ``max_workers``, and pick submitted work in order.
    """

    def __init__(self, max_workers: int, thread_name_prefix: str) -> None:
        self._max_workers = max_workers
        self._thread_name_prefix = thread_name_prefix
        self._queue: queue.SimpleQueue[_WorkItem | None]
        self._queue = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._idle = threading.Semaphore(0)
        self._lock = threading.Lock()
        self._shutdown = False

    def submit(self, fn: Callable[..., Any], *args: Any) -> Future[Any]:
        with self._lock:
            if self._shutdown:
                raise RuntimeError("cannot schedule new futures after shutdown")
            future: Future[Any] = Future()
            item = _WorkItem(future, fn, args)
            future.add_done_callback(item.drop_if_cancelled)
            self._queue.put(item)
            if not self._idle.acquire(blocking=False) and len(self._threads) < self._max_workers:
                worker = threading.Thread(
                    target=self._work,
                    name=f"{self._thread_name_prefix}_{len(self._threads)}",
                    daemon=True,
                )
                worker.start()
                self._threads.append(worker)
            return future

    def _work(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            future, fn, args = item.future, item.fn, item.args
            item.future, item.fn, item.args = None, None, ()
            if future is not None and fn is not None and future.set_running_or_notify_cancel():
                try:
                    future.set_result(fn(*args))
                except BaseException as exc:  # noqa: BLE001 — delivered through the future
                    future.set_exception(exc)
            # Drop every reference to the finished job before waiting again: its
            # args carry the request, with decrypted cloud credentials.
            del item, future, fn, args
            self._idle.release()

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        with self._lock:
            self._shutdown = True
            threads = list(self._threads)
        if cancel_futures:
            # Cancelling runs each future's done-callbacks inline, outside our lock.
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is not None and item.future is not None:
                    item.future.cancel()
        for _ in threads:
            self._queue.put(None)
        if wait:
            for worker in threads:
                worker.join()


class _DiscoveryPool:
    """The bounded executor discovery workers run on (CORE #164).

    Created lazily, and again after a shutdown for a fresh serve in the same
    process — but never while the shutdown latch is set, so a late start cannot
    resurrect it during the drain. Admission is bounded too: a start reserves
    one of ``DISCOVERY_MAX_PENDING`` slots before it claims its job, and the
    slot is freed when the job's future completes (or at once if the claim or
    submission fails).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._executor: _DaemonThreadExecutor | None = None
        self._pending = 0
        # Jobs whose future was cancelled before running; released by ``shutdown``.
        self._cancelled: list[str] = []

    def reserve_slot(self) -> bool:
        """Take an admission slot; ``False`` when the process is at capacity."""
        with self._lock:
            if self._pending >= DISCOVERY_MAX_PENDING:
                return False
            self._pending += 1
            return True

    def release_slot(self) -> None:
        with self._lock:
            self._pending = max(0, self._pending - 1)

    @property
    def pending(self) -> int:
        return self._pending

    def note_cancelled(self, job_id: str) -> None:
        with self._lock:
            self._cancelled.append(job_id)

    def submit(self, fn: Callable[..., None], *args: Any) -> Future[None]:
        with self._lock:
            if job_lease.is_shutting_down():
                raise RuntimeError("the API is shutting down")
            if self._executor is None:
                self._executor = _DaemonThreadExecutor(
                    max_workers=DISCOVERY_MAX_WORKERS,
                    thread_name_prefix=DISCOVERY_THREAD_NAME_PREFIX,
                )
            return self._executor.submit(fn, *args)

    def shutdown(self) -> None:
        """Cancel queued jobs, release them in one bounded UPDATE, stop accepting work.

        Does not wait for workers: running ones were already interrupted and
        stop at their next checkpoint. The cancelled futures' callbacks run
        inline here and only record their job ids; the database release is one
        owner-guarded UPDATE on a daemon thread, waited for at most
        ``JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS``.
        """
        with self._lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            cancelled, self._cancelled = self._cancelled, []
        if cancelled:
            _release_cancelled_jobs_bounded(cancelled)


_discovery_pool = _DiscoveryPool()


def _check_db_ready() -> bool:
    """Return True if a ``SELECT 1`` against the database succeeds (PY-008).

    Used by ``/ready`` only. The connection comes from the pool and goes back
    to it (PY-002); a dead one is discarded there. Any failure is logged and
    reported as not-ready.
    """
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    return True


# ─── Topology → Findings mapper ───────────────────────────────────────────────

# Subnets managed by Azure — don't flag missing NSG on these.
_PLATFORM_SUBNETS = {
    "GatewaySubnet",
    "AzureBastionSubnet",
    "AzureFirewallSubnet",
    "AzureFirewallManagementSubnet",
    "RouteServerSubnet",
}


def _check_no_firewall(vnets, firewalls, sub_name):
    if vnets and not firewalls:
        return [
            {
                "title": f"No Azure Firewall deployed in '{sub_name}'",
                "severity": "HIGH",
                "category": "Network Security",
                "description": (
                    f"Subscription '{sub_name}' has {len(vnets)} VNet(s) but no Azure Firewall. "
                    "Without a centralized firewall, east-west and north-south traffic is uninspected."
                ),
                "recommendation": (
                    "Deploy Azure Firewall (Standard or Premium) in a hub VNet. "
                    "Route spoke subnets through the firewall via UDRs. "
                    "Enable Threat Intelligence in Deny mode."
                ),
            }
        ]
    return []


def _check_vnet(vnet):
    findings = []
    vnet_name = vnet.get("name", "unknown")
    location = vnet.get("location", "")
    rg = vnet.get("resource_group", "")
    if not vnet.get("ddos_protection_enabled"):
        findings.append(
            {
                "title": f"VNet '{vnet_name}' has no DDoS Protection Plan",
                "severity": "MEDIUM",
                "category": "Network Protection",
                "description": (
                    f"VNet '{vnet_name}' ({location}, RG: {rg}) has no Azure DDoS Protection Plan. "
                    "Basic DDoS protection lacks adaptive tuning and rapid response SLA."
                ),
                "recommendation": (
                    "Attach a DDoS Protection Plan to VNets hosting public-facing workloads, "
                    "especially those with App Gateways or public IPs."
                ),
            }
        )
    dns_servers = vnet.get("dns_servers", [])
    if dns_servers:
        non_azure = [d for d in dns_servers if d != "168.63.129.16"]
        if non_azure:
            findings.append(
                {
                    "title": f"VNet '{vnet_name}' uses custom DNS servers",
                    "severity": "INFORMATIONAL",
                    "category": "DNS & Name Resolution",
                    "description": (
                        f"VNet '{vnet_name}' ({location}) uses custom DNS servers: "
                        f"{', '.join(non_azure)}. Verify these forward Private DNS zones correctly "
                        "and are highly available. Misconfigured DNS can break private endpoint resolution."
                    ),
                    "recommendation": (
                        "Ensure custom DNS servers forward Azure Private DNS zones "
                        "(168.63.129.16 as forwarder). Consider Azure DNS Private Resolver "
                        "for a managed, HA solution."
                    ),
                }
            )
    for subnet in vnet.get("subnets", []):
        sname = subnet.get("name", "")
        if sname in _PLATFORM_SUBNETS:
            continue
        if not subnet.get("nsg_id"):
            findings.append(
                {
                    "title": f"Subnet '{sname}' in '{vnet_name}' has no NSG",
                    "severity": "MEDIUM",
                    "category": "Network Segmentation",
                    "description": (
                        f"Subnet '{sname}' (VNet: '{vnet_name}', {location}) has no Network Security "
                        "Group. All intra-VNet traffic to this subnet is permitted by default."
                    ),
                    "recommendation": (
                        "Attach an NSG with least-privilege inbound rules. Deny all by default, "
                        "permit only required ports from approved sources. Enable NSG Flow Logs."
                    ),
                }
            )
    for peering in vnet.get("peerings", []):
        if peering.get("allow_gateway_transit") or peering.get("use_remote_gateways"):
            findings.append(
                {
                    "title": f"VNet peering '{peering.get('name', 'unknown')}' allows gateway transit",
                    "severity": "INFORMATIONAL",
                    "category": "Routing & Transit",
                    "description": (
                        f"Peering between '{vnet_name}' and "
                        f"'{peering.get('remote_vnet_name', 'remote VNet')}' has gateway transit "
                        "enabled. Verify this is intentional (hub-spoke) and not a misconfiguration."
                    ),
                    "recommendation": (
                        "Confirm gateway transit is required for hub-spoke architecture. "
                        "Disable on spoke-to-spoke peerings to prevent unintended routing paths."
                    ),
                }
            )
    return findings


def _check_nsg(nsg):
    findings = []
    nsg_name = nsg.get("name", "unknown")
    rules = nsg.get("security_rules", [])
    internet_sources = {"*", "Internet", "0.0.0.0/0"}
    rdp_ssh_ports = {"3389", "22"}
    for rule in rules:
        if rule.get("access") != "Allow":
            continue
        src = rule.get("source_address_prefix", "")
        dst = rule.get("destination_address_prefix", "")
        dport = rule.get("destination_port_range", "")
        proto = rule.get("protocol", "")
        direction = rule.get("direction", "")
        if src in ("*", "Internet", "Any") and dport in ("*", "Any") and proto in ("*", "Any"):
            findings.append(
                {
                    "title": f"NSG '{nsg_name}' has a wildcard allow-all {direction} rule",
                    "severity": "HIGH",
                    "category": "Network Segmentation",
                    "description": (
                        f"NSG '{nsg_name}' rule '{rule.get('name', '?')}' (priority {rule.get('priority', '?')}) "
                        f"allows all {direction} traffic from '{src}' to '{dst}' on all ports. "
                        "This effectively disables network-layer access control."
                    ),
                    "recommendation": (
                        "Remove or narrow the wildcard allow rule. Replace with specific rules "
                        "permitting only required source CIDRs, ports, and protocols. "
                        "Apply least-privilege: deny all by default, allow explicitly."
                    ),
                }
            )
    for rule in rules:
        if rule.get("access") != "Allow" or rule.get("direction") != "Inbound":
            continue
        src = rule.get("source_address_prefix", "")
        ports: set = set()
        if rule.get("destination_port_range"):
            ports.add(rule.get("destination_port_range"))
        ports.update(rule.get("destination_port_ranges", []))
        if src in internet_sources and ports & rdp_ssh_ports:
            exposed = sorted(ports & rdp_ssh_ports)
            findings.append(
                {
                    "title": f"NSG '{nsg_name}' exposes {'RDP' if '3389' in exposed else 'SSH'} to the Internet",
                    "severity": "CRITICAL",
                    "category": "Remote Access",
                    "description": (
                        f"NSG '{nsg_name}' rule '{rule.get('name', '?')}' allows inbound "
                        f"traffic on port(s) {', '.join(exposed)} from the Internet. "
                        "Direct RDP/SSH exposure is a primary attack vector for brute-force and "
                        "ransomware campaigns."
                    ),
                    "recommendation": (
                        "Remove direct RDP/SSH internet exposure immediately. "
                        "Use Azure Bastion for browser-based access, or restrict source to "
                        "specific corporate IP ranges. Consider JIT VM Access via Microsoft Defender."
                    ),
                }
            )
    if not nsg.get("flow_logs_enabled"):
        findings.append(
            {
                "title": f"NSG '{nsg_name}' has no flow logs enabled",
                "severity": "LOW",
                "category": "Monitoring & Visibility",
                "description": (
                    f"NSG '{nsg_name}' does not have Network Watcher flow logs enabled. "
                    "Without flow logs, traffic analysis, threat detection, and forensic "
                    "investigation are severely limited."
                ),
                "recommendation": (
                    "Enable NSG Flow Logs v2 via Azure Network Watcher. "
                    "Configure a 90-day retention policy. Forward logs to a Log Analytics "
                    "workspace and enable Traffic Analytics for visualization."
                ),
            }
        )
    return findings


def _check_route_tables(route_tables):
    findings = []
    for rt in route_tables:
        rt_name = rt.get("name", "unknown")
        for route in rt.get("routes", []):
            if (
                route.get("address_prefix") == "0.0.0.0/0"
                and route.get("next_hop_type") == "Internet"
            ):
                findings.append(
                    {
                        "title": f"Route table '{rt_name}' sends default traffic directly to Internet",
                        "severity": "MEDIUM",
                        "category": "Routing & Transit",
                        "description": (
                            f"Route table '{rt_name}' has a default route (0.0.0.0/0) with next-hop "
                            f"'Internet'. Traffic from associated subnets bypasses centralized firewall "
                            "inspection and flows directly to the Internet."
                        ),
                        "recommendation": (
                            "Change the default route next-hop to the Azure Firewall private IP "
                            "(or NVA) for centralized egress inspection. "
                            "Only use direct Internet next-hop for dedicated egress subnets with explicit "
                            "justification."
                        ),
                    }
                )
        if rt.get("disable_bgp_route_propagation"):
            findings.append(
                {
                    "title": f"Route table '{rt_name}' has BGP route propagation disabled",
                    "severity": "INFORMATIONAL",
                    "category": "Routing & Transit",
                    "description": (
                        f"Route table '{rt_name}' has BGP route propagation disabled. "
                        "On-premises routes learned via VPN/ExpressRoute are not automatically added to "
                        "subnets associated with this table, which may break hybrid connectivity."
                    ),
                    "recommendation": (
                        "Verify this is intentional. If subnets need on-premises connectivity, "
                        "enable BGP route propagation or add explicit static routes for on-premises prefixes."
                    ),
                }
            )
    return findings


def _check_firewalls(firewalls):
    findings = []
    for fw in firewalls:
        fw_name = fw.get("name", "unknown")
        if fw.get("threat_intel_mode", "Alert") != "Deny":
            findings.append(
                {
                    "title": f"Firewall '{fw_name}' threat intelligence not in Deny mode",
                    "severity": "HIGH",
                    "category": "Network Security",
                    "description": (
                        f"Azure Firewall '{fw_name}' threat intelligence mode is "
                        f"'{fw.get('threat_intel_mode', 'Alert')}'. Known-malicious IPs are alerted "
                        "but not blocked, allowing C2 traffic to pass."
                    ),
                    "recommendation": (
                        "Set Threat Intelligence to Deny in the Firewall Policy. "
                        "Review alert logs first to identify legitimate traffic before switching."
                    ),
                }
            )
        zones = fw.get("zones", [])
        if not zones or len(zones) < _MIN_ZONE_REDUNDANCY:
            findings.append(
                {
                    "title": f"Azure Firewall '{fw_name}' is not zone-redundant",
                    "severity": "MEDIUM",
                    "category": "Resilience",
                    "description": (
                        f"Azure Firewall '{fw_name}' is deployed in {len(zones)} availability zone(s). "
                        "A single-zone or no-zone Firewall has no SLA protection against zonal failure."
                    ),
                    "recommendation": (
                        "Redeploy the Firewall with zones=[1,2,3] and a zone-redundant Public IP. "
                        "Use Standard SKU Firewall Policy. This requires a Standard tier Firewall."
                    ),
                }
            )
    return findings


def _check_app_gateways(app_gws):
    findings = []
    for agw in app_gws:
        agw_name = agw.get("name", "unknown")
        if not agw.get("waf_enabled"):
            findings.append(
                {
                    "title": f"Application Gateway '{agw_name}' has WAF disabled",
                    "severity": "HIGH",
                    "category": "Application Security",
                    "description": (
                        f"App Gateway '{agw_name}' is deployed without WAF. "
                        "Without WAF, OWASP Top 10 attacks (SQLi, XSS, request smuggling) are not inspected."
                    ),
                    "recommendation": (
                        "Upgrade to WAF_v2 SKU. Enable WAF in Detection mode first, "
                        "tune false positives, then switch to Prevention with OWASP 3.2 ruleset."
                    ),
                }
            )
        elif agw.get("waf_mode") and agw.get("waf_mode") != "Prevention":
            findings.append(
                {
                    "title": f"Application Gateway '{agw_name}' WAF is in Detection (not Prevention) mode",
                    "severity": "MEDIUM",
                    "category": "Application Security",
                    "description": (
                        f"App Gateway '{agw_name}' has WAF enabled but in Detection mode. "
                        "Attacks are logged but not blocked, providing no actual protection."
                    ),
                    "recommendation": (
                        "After reviewing and tuning Detection mode logs for false positives, "
                        "switch WAF mode to Prevention. Apply OWASP CRS 3.2 or later."
                    ),
                }
            )
        agw_zones = agw.get("zones", [])
        if not agw_zones or len(agw_zones) < _MIN_ZONE_REDUNDANCY:
            findings.append(
                {
                    "title": f"Application Gateway '{agw_name}' is not zone-redundant",
                    "severity": "MEDIUM",
                    "category": "Resilience",
                    "description": (
                        f"App Gateway '{agw_name}' has {len(agw_zones)} availability zone(s). "
                        "A non-zone-redundant App Gateway is a single point of failure for ingress traffic."
                    ),
                    "recommendation": (
                        "Migrate to Application Gateway v2 with zones=[1,2,3] configured. "
                        "Use a zone-redundant frontend public IP (Standard SKU)."
                    ),
                }
            )
    return findings


def _check_load_balancers(load_balancers):
    findings = []
    for lb in load_balancers:
        lb_name = lb.get("name", "unknown")
        lb_zones = lb.get("zones", [])
        if lb.get("sku_name") == "Basic":
            findings.append(
                {
                    "title": f"Load Balancer '{lb_name}' uses Basic SKU",
                    "severity": "MEDIUM",
                    "category": "Resilience",
                    "description": (
                        f"Load Balancer '{lb_name}' uses the Basic SKU which has no SLA, "
                        "no zone redundancy, and does not support HTTPS health probes or "
                        "integration with availability zones."
                    ),
                    "recommendation": (
                        "Upgrade to Standard SKU. Basic LBs are on the retirement path. "
                        "Standard LBs support zone redundancy, secure-by-default (no public access "
                        "without NSG), and HA ports."
                    ),
                }
            )
        elif not lb_zones or len(lb_zones) < _MIN_ZONE_REDUNDANCY:
            findings.append(
                {
                    "title": f"Load Balancer '{lb_name}' is not zone-redundant",
                    "severity": "LOW",
                    "category": "Resilience",
                    "description": (
                        f"Load Balancer '{lb_name}' ({lb.get('lb_type', 'Public')}) "
                        f"has {len(lb_zones)} availability zone(s). "
                        "Frontend IP configurations are not zone-redundant."
                    ),
                    "recommendation": (
                        "Configure the frontend IP as zone-redundant (specify zones=[1,2,3]) "
                        "when using Standard LB. Ensure backend VMs also span multiple zones."
                    ),
                }
            )
    return findings


def _check_vnet_gateway_connections(vnet_gateways):
    findings = []
    for gw in vnet_gateways:
        gw_name = gw.get("name", "unknown")
        if gw.get("gateway_type") != "Vpn":
            continue
        if not gw.get("active_active"):
            findings.append(
                {
                    "title": f"VPN Gateway '{gw_name}' is not in active-active mode",
                    "severity": "MEDIUM",
                    "category": "Resilience",
                    "description": (
                        f"VPN Gateway '{gw_name}' is in active-standby mode. "
                        "Active-standby has a failover time of 10-15 seconds for planned and "
                        "60-90 seconds for unplanned maintenance events."
                    ),
                    "recommendation": (
                        "Enable active-active mode on the VPN Gateway. This requires two public IPs "
                        "and VpnGw2 or higher SKU. Also configure BGP for automatic failover."
                    ),
                }
            )
        for conn in gw.get("connections", []):
            if conn.get("connection_status") not in ("Connected", "Unknown"):
                findings.append(
                    {
                        "title": f"VPN connection '{conn.get('name', '?')}' on gateway '{gw_name}' is not connected",
                        "severity": "HIGH",
                        "category": "Connectivity",
                        "description": (
                            f"Gateway connection '{conn.get('name', '?')}' (type: {conn.get('connection_type', '?')}) "
                            f"has status '{conn.get('connection_status', 'Unknown')}'. "
                            "A disconnected VPN tunnel breaks hybrid connectivity to on-premises."
                        ),
                        "recommendation": (
                            "Investigate the connection status in Azure Portal > VPN Gateways > Connections. "
                            "Check on-premises VPN device logs, verify pre-shared keys and IKE parameters, "
                            "and confirm firewall rules allow UDP 500/4500."
                        ),
                    }
                )
    return findings


def _check_public_ips(public_ips, sub_name):
    findings = []
    unassociated = [p for p in public_ips if not p.get("associated_resource_type")]
    if unassociated:
        findings.append(
            {
                "title": f"{len(unassociated)} unassociated Public IP(s) in '{sub_name}'",
                "severity": "LOW",
                "category": "Cost & Hygiene",
                "description": (
                    f"{len(unassociated)} Public IP(s) are not attached to any resource: "
                    f"{', '.join(p.get('name', '?') for p in unassociated[:5])}. "
                    "Unassociated IPs incur charges and may represent unused or orphaned resources."
                ),
                "recommendation": (
                    "Delete unassociated Public IPs that are no longer needed. "
                    "If reserved for future use, document the intent in resource tags. "
                    "Use Azure Policy to alert on orphaned public IPs."
                ),
            }
        )
    basic_pips = [p for p in public_ips if p.get("sku_name") == "Basic"]
    if basic_pips:
        findings.append(
            {
                "title": f"{len(basic_pips)} Basic SKU Public IP(s) in '{sub_name}'",
                "severity": "MEDIUM",
                "category": "Resilience",
                "description": (
                    f"{len(basic_pips)} Public IP(s) use the Basic SKU: "
                    f"{', '.join(p.get('name', '?') for p in basic_pips[:5])}. "
                    "Basic IPs are open by default, not zone-redundant, and on the retirement path "
                    "(retirement: September 30, 2025)."
                ),
                "recommendation": (
                    "Upgrade all Basic Public IPs to Standard SKU. "
                    "Standard IPs are secure by default (require NSG) and support zone redundancy. "
                    "Follow the migration guide at learn.microsoft.com/azure/virtual-network/ip-services/public-ip-basic-upgrade-guidance."
                ),
            }
        )
    return findings


def _check_bastion(bastion_hosts, vnets, sub_name):
    if not bastion_hosts and vnets:
        return [
            {
                "title": f"No Azure Bastion deployed in '{sub_name}'",
                "severity": "MEDIUM",
                "category": "Remote Access",
                "description": (
                    f"Subscription '{sub_name}' has {len(vnets)} VNet(s) but no Azure Bastion host. "
                    "Without Bastion, secure RDP/SSH access requires either public IPs on VMs or "
                    "complex VPN/JIT configurations."
                ),
                "recommendation": (
                    "Deploy Azure Bastion (Standard SKU) to provide browser-based RDP/SSH "
                    "without exposing VMs to the Internet. Enable tunneling and shareable links "
                    "for additional flexibility."
                ),
            }
        ]
    return []


def _check_private_endpoints(private_endpoints):
    findings = []
    for pe in private_endpoints:
        for sc in pe.get("service_connections", []):
            if sc.get("connection_state") == "Pending":
                findings.append(
                    {
                        "title": f"Private Endpoint '{pe.get('name', '?')}' has a pending connection",
                        "severity": "MEDIUM",
                        "category": "Connectivity",
                        "description": (
                            f"Private Endpoint '{pe.get('name', '?')}' connection to "
                            f"'{sc.get('private_link_service_id', '?').split('/')[-1]}' is in Pending state. "
                            "Traffic to the private service cannot flow until the connection is approved."
                        ),
                        "recommendation": (
                            "Approve the pending private endpoint connection in the target resource's "
                            "Networking > Private endpoint connections blade. "
                            "Verify the request is from an expected subscription and service."
                        ),
                    }
                )
    return findings


def _check_gateway_skus(vnet_gateways):
    findings = []
    for gw in vnet_gateways:
        gw_name = gw.get("name", "unknown")
        sku = gw.get("sku_name", "") or gw.get("sku_tier", "")
        gw_type = gw.get("gateway_type", "Vpn")
        gen = gw.get("generation", "") or ""
        zones = gw.get("zones", [])
        if gw_type == "Vpn" and sku == "Basic":
            findings.append(
                {
                    "title": f"VPN Gateway '{gw_name}' uses Basic SKU — no SLA or zone redundancy",
                    "severity": "HIGH",
                    "category": "Gateway",
                    "description": (
                        f"VPN Gateway '{gw_name}' is deployed with the Basic SKU. "
                        "Basic gateways are limited to 100 Mbps aggregate throughput, "
                        "do not support BGP, active-active configuration, or zone redundancy, "
                        "and carry no Microsoft SLA."
                    ),
                    "recommendation": (
                        "Upgrade to VpnGw2 or higher (Generation 2). "
                        "For zone redundancy, choose a *AZ SKU (e.g., VpnGw2AZ). "
                        "Enable BGP and active-active mode for resilient hybrid connectivity."
                    ),
                }
            )
        if gw_type == "Vpn" and gen and "Generation1" in gen:
            findings.append(
                {
                    "title": f"VPN Gateway '{gw_name}' is Generation 1 — limited throughput ceiling",
                    "severity": "LOW",
                    "category": "Gateway",
                    "description": (
                        f"VPN Gateway '{gw_name}' uses Generation 1 hardware. "
                        "Generation 2 provides up to 100 Gbps aggregate throughput (VpnGw5AZ) "
                        "vs. 1.25 Gbps maximum for Generation 1. "
                        "Throughput caps may become a bottleneck as workloads grow."
                    ),
                    "recommendation": (
                        "Redeploy or resize to a Generation 2 SKU (VpnGw2-VpnGw5 or their AZ variants). "
                        "Generation 2 supports higher throughput at the same or lower cost."
                    ),
                }
            )
        if (
            gw_type == "Vpn"
            and sku not in ("Basic",)
            and (not zones or len(zones) < _MIN_ZONE_REDUNDANCY)
        ):
            findings.append(
                {
                    "title": f"VPN Gateway '{gw_name}' is not zone-redundant",
                    "severity": "MEDIUM",
                    "category": "Gateway",
                    "description": (
                        f"VPN Gateway '{gw_name}' (SKU: {sku}) is not deployed across "
                        "availability zones. A zonal failure would interrupt all "
                        "VPN tunnels and hybrid connectivity."
                    ),
                    "recommendation": (
                        "Migrate to an AZ SKU (e.g., VpnGw2AZ) and deploy with "
                        "zones=[1,2,3]. Also configure a zone-redundant Public IP "
                        "(Standard SKU with zones=[1,2,3])."
                    ),
                }
            )
    return findings


def _check_nva(nva):
    findings = []
    nva_name = nva.get("name", "unknown")
    nics = nva.get("nics", [])
    method = nva.get("identification_method", "")
    if len(nics) < _MIN_NIC_COUNT:
        findings.append(
            {
                "title": f"NVA '{nva_name}' has only {len(nics)} NIC — possible hairpin or misconfiguration",
                "severity": "HIGH",
                "category": "Network Appliances",
                "description": (
                    f"NVA '{nva_name}' was identified as a network virtual appliance but has fewer than 2 NICs. "
                    "Most NGFWs require at least a LAN and a WAN interface to separate inside and outside traffic. "
                    "A single-NIC configuration often indicates a misconfiguration or a hairpin NAT design."
                ),
                "recommendation": (
                    "Verify the intended traffic model. If this NVA should inspect bidirectional traffic, "
                    "add a second NIC on a separate subnet. Review associated UDRs to ensure traffic is "
                    "actually traversing the appliance."
                ),
            }
        )
    mgmt_nics_without_nsg = [n for n in nics if not n.get("nsg_id")]
    if mgmt_nics_without_nsg:
        findings.append(
            {
                "title": f"NVA '{nva_name}': {len(mgmt_nics_without_nsg)} NIC(s) without NSG",
                "severity": "MEDIUM",
                "category": "Network Appliances",
                "description": (
                    f"NVA '{nva_name}' has {len(mgmt_nics_without_nsg)} network interface(s) "
                    "with no Network Security Group attached. Without an NSG, management-plane access "
                    "to the NVA is not filtered at the Azure layer, increasing the blast radius if "
                    "the appliance is compromised."
                ),
                "recommendation": (
                    "Attach an NSG to every NIC of the NVA. The management NIC NSG should restrict "
                    "inbound access to known jump-host IPs and deny all other inbound traffic. "
                    "Never expose the management interface directly to the internet."
                ),
            }
        )
    if method == "ip_forwarding":
        findings.append(
            {
                "title": f"VM '{nva_name}' has IP forwarding enabled — verify intent",
                "severity": "MEDIUM",
                "category": "Network Appliances",
                "description": (
                    f"VM '{nva_name}' has IP forwarding enabled on one or more NICs but does not match "
                    "any known NGFW marketplace publisher. IP forwarding is required for NVAs and routers "
                    "but is a security risk if enabled on general-purpose VMs, as it allows the VM to "
                    "forward traffic it did not originate."
                ),
                "recommendation": (
                    "Confirm this VM is intentionally acting as a router or NVA. If not, disable IP "
                    "forwarding on its NICs in the Azure portal. If it is an NVA, document the vendor, "
                    "version, and licensing and ensure it is under a formal change-management process."
                ),
            }
        )
    return findings


def _check_nvas(nvas, sub_name):
    if not nvas:
        return []
    findings = [
        {
            "title": f"{len(nvas)} Network Virtual Appliance(s) detected in '{sub_name}'",
            "severity": "INFORMATIONAL",
            "category": "Network Appliances",
            "description": (
                f"Subscription '{sub_name}' contains {len(nvas)} NVA(s) "
                f"({', '.join(n.get('name', '?') for n in nvas[:5])}). "
                "NVAs acting as NGFWs are critical chokepoints for East-West and North-South traffic. "
                "Their placement, licensing, and HA configuration must be validated."
            ),
            "recommendation": (
                "Verify each NVA is deployed in an Active/Active or Active/Standby HA pair. "
                "Confirm UDRs route traffic through the NVA in both inbound and outbound directions. "
                "Check that management interfaces are on a dedicated subnet with no default route to the internet."
            ),
        }
    ]
    for nva in nvas:
        findings += _check_nva(nva)
    return findings


def _check_bgp_gateway(bgp, vnet_gateways):
    findings = []
    gw_name = bgp.get("gateway_name", "unknown")
    bgp_enabled = bgp.get("bgp_enabled", False)
    peers = bgp.get("peers", [])
    if not bgp_enabled:
        matching_gw = next((g for g in vnet_gateways if g.get("name") == gw_name), {})
        if bool(matching_gw.get("connections")):
            findings.append(
                {
                    "title": f"VPN Gateway '{gw_name}' has connections but BGP is disabled",
                    "severity": "MEDIUM",
                    "category": "BGP & Routing",
                    "description": (
                        f"VPN Gateway '{gw_name}' has active connections but BGP is not enabled. "
                        "Without BGP, routes must be statically maintained and failover is not automatic. "
                        "This increases operational overhead and risk of routing gaps during maintenance."
                    ),
                    "recommendation": (
                        "Enable BGP on the VPN Gateway and on-premises VPN device. "
                        "Use a private ASN (64512-65534) and configure BGP peer IPs. "
                        "BGP enables dynamic route learning, path selection, and automatic failover "
                        "in active-active configurations."
                    ),
                }
            )
        return findings
    for peer in [p for p in peers if p.get("state") not in ("Connected", "Unknown")]:
        findings.append(
            {
                "title": f"BGP peer {peer.get('peer_ip', '?')} on '{gw_name}' is {peer.get('state', 'Disconnected')}",
                "severity": "HIGH",
                "category": "BGP & Routing",
                "description": (
                    f"BGP peer {peer.get('peer_ip', '?')} (ASN: {peer.get('peer_asn', 'unknown')}) "
                    f"on gateway '{gw_name}' is in state '{peer.get('state', 'Disconnected')}'. "
                    f"Routes received: {peer.get('routes_received', 0)}. "
                    "A disconnected BGP peer means dynamic routes from that peer are withdrawn and "
                    "traffic may black-hole."
                ),
                "recommendation": (
                    "Check BGP session state on the remote peer (on-premises router or remote gateway). "
                    "Verify ASN, peer IP, and BGP timers match. "
                    "Review Azure VPN Gateway diagnostics for IKE and BGP logs."
                ),
            }
        )
    learned_count = bgp.get("learned_routes_count", 0)
    adv_count = bgp.get("advertised_routes_count", 0)
    connected_peers = [p for p in peers if p.get("state") == "Connected"]
    if bgp_enabled and learned_count == 0 and connected_peers:
        findings.append(
            {
                "title": f"VPN Gateway '{gw_name}' has connected BGP peers but no learned routes",
                "severity": "HIGH",
                "category": "BGP & Routing",
                "description": (
                    f"Gateway '{gw_name}' has {len(connected_peers)} connected BGP peer(s) but is not "
                    "learning any routes. This indicates the remote side is not advertising any prefixes, "
                    "which would cause on-premises resources to be unreachable from Azure."
                ),
                "recommendation": (
                    "Verify the on-premises BGP configuration is advertising the correct prefixes to Azure. "
                    "Check for BGP route filters or prefix-lists that may be blocking advertisements. "
                    "Review route policies on the remote device."
                ),
            }
        )
    if bgp_enabled and (learned_count > 0 or adv_count > 0):
        findings.append(
            {
                "title": f"BGP Route Table: '{gw_name}' — {learned_count} learned, {adv_count} advertised",
                "severity": "INFORMATIONAL",
                "category": "BGP & Routing",
                "description": (
                    f"Gateway '{gw_name}' BGP route summary: "
                    f"{learned_count} route(s) learned from peers, {adv_count} route(s) advertised to peers. "
                    + (
                        f"Sample learned prefixes: {', '.join(bgp.get('learned_routes', [])[:5])}."
                        if bgp.get("learned_routes")
                        else ""
                    )
                ),
                "recommendation": (
                    "Review the learned routes to confirm all expected on-premises prefixes are present. "
                    "Verify advertised routes match the intended Azure address spaces. "
                    "Investigate unexpected or missing prefixes."
                ),
            }
        )
    return findings


def _check_observability(obs, vnets, sub_name):
    if not obs:
        return []
    findings = []
    nw_regions = {nw.get("location", "") for nw in obs.get("network_watchers", [])}
    vnet_regions = {v.get("location", "") for v in vnets}
    missing_nw = vnet_regions - nw_regions
    if missing_nw:
        findings.append(
            {
                "title": f"Network Watcher not enabled in {len(missing_nw)} region(s) in '{sub_name}'",
                "severity": "MEDIUM",
                "category": "Observability",
                "description": (
                    f"Azure Network Watcher is not enabled in {len(missing_nw)} region(s) that contain VNets: "
                    f"{', '.join(sorted(missing_nw))}. "
                    "Network Watcher is required for NSG flow logs, Connection Monitor, packet capture, "
                    "and topology visualization."
                ),
                "recommendation": (
                    "Enable Azure Network Watcher in every region where Azure resources are deployed. "
                    "Network Watcher is free and enables critical diagnostics: "
                    "NSG flow logs, Connection Monitor, IP flow verify, and next hop."
                ),
            }
        )
    workspaces = obs.get("log_analytics_workspaces", [])
    if not workspaces and vnets:
        findings.append(
            {
                "title": f"No Log Analytics workspace in '{sub_name}'",
                "severity": "HIGH",
                "category": "Observability",
                "description": (
                    f"Subscription '{sub_name}' has {len(vnets)} VNet(s) but no Log Analytics workspace. "
                    "Without a workspace, NSG flow logs, diagnostic settings, Azure Monitor alerts, "
                    "and Traffic Analytics cannot be centrally collected or queried."
                ),
                "recommendation": (
                    "Create a Log Analytics workspace in this subscription. "
                    "Configure a minimum 90-day retention policy. "
                    "Forward all diagnostic settings (NSGs, firewalls, gateways) to the workspace. "
                    "Enable Traffic Analytics for NSG flow logs."
                ),
            }
        )
    for ws in workspaces:
        ret = ws.get("retention_days", 30)
        if ret < _LOG_RETENTION_MIN_DAYS:
            findings.append(
                {
                    "title": f"Log Analytics workspace '{ws.get('name', 'unknown')}' has short retention ({ret} days)",
                    "severity": "MEDIUM",
                    "category": "Observability",
                    "description": (
                        f"Log Analytics workspace '{ws.get('name', 'unknown')}' retains data for only {ret} days. "
                        "Security investigations, compliance audits, and forensic analysis typically require "
                        "90+ days of log history. NIST 800-53 and CIS recommend at least 90 days online "
                        "retention (1 year for compliance workloads)."
                    ),
                    "recommendation": (
                        "Increase retention to at least 90 days in the workspace "
                        "Settings > Usage and estimated costs > Data Retention. "
                        "For compliance workloads (PCI, HIPAA, SOC 2), set 365 days "
                        "or archive to Azure Storage with immutability policies."
                    ),
                }
            )
    fl_enabled = obs.get("nsg_flow_logs_enabled", 0)
    fl_total = obs.get("nsg_flow_logs_total", 0)
    if fl_total > 0 and fl_enabled < fl_total:
        missing_fl = fl_total - fl_enabled
        findings.append(
            {
                "title": f"{missing_fl} of {fl_total} NSG(s) missing flow logs in '{sub_name}'",
                "severity": "MEDIUM",
                "category": "Observability",
                "description": (
                    f"{missing_fl} NSG(s) in '{sub_name}' do not have Network Watcher flow logs enabled. "
                    "Without flow logs, traffic analysis, threat hunting, and forensic investigation are "
                    "severely limited. Flow logs are required by NIST 800-53 AU-12 and CIS Azure Benchmark."
                ),
                "recommendation": (
                    "Enable NSG Flow Logs v2 for all NSGs via Azure Network Watcher. "
                    "Set a Log Analytics workspace destination and enable Traffic Analytics. "
                    "Configure at least 90-day retention. "
                    "Use Azure Policy to enforce flow logs at scale."
                ),
            }
        )
    return findings


def _check_network_metrics(net_metrics, vnet_gateways, sub_name):
    if not net_metrics or net_metrics.get("collection_error"):
        return []
    findings = []
    gw_metrics_list = net_metrics.get("gateway_metrics", [])
    for gm in gw_metrics_list:
        gm_name = gm.get("gateway_name", "unknown")
        ingress = gm.get("ingress_bytes_24h") or 0
        egress = gm.get("egress_bytes_24h") or 0
        util = gm.get("utilization_pct")
        if util and util > _GW_HIGH_UTILIZATION_PCT:
            findings.append(
                {
                    "title": f"High bandwidth utilization on '{gm_name}' ({util:.0f}%)",
                    "severity": "HIGH",
                    "category": "Performance",
                    "description": (
                        f"Gateway '{gm_name}' is operating at {util:.0f}% of its provisioned bandwidth capacity. "
                        "Sustained utilization above 80% risks congestion, increased latency, and packet drops "
                        "during peak periods."
                    ),
                    "recommendation": (
                        "Upgrade to a higher-throughput SKU. "
                        "Consider enabling ExpressRoute FastPath if applicable. "
                        "Review traffic patterns for optimization opportunities "
                        "(compression, caching, traffic shaping)."
                    ),
                }
            )
        matching_gw = next((g for g in vnet_gateways if g.get("name") == gm_name), {})
        if bool(matching_gw.get("connections")) and ingress == 0 and egress == 0:
            findings.append(
                {
                    "title": f"VPN Gateway '{gm_name}' shows zero traffic in the last 24 hours",
                    "severity": "MEDIUM",
                    "category": "Performance",
                    "description": (
                        f"Gateway '{gm_name}' has active connection(s) configured but recorded zero bytes "
                        "transferred in the last 24 hours. This may indicate a disconnected tunnel, unused "
                        "gateway (wasted cost), or a monitoring gap."
                    ),
                    "recommendation": (
                        "Verify tunnel connectivity via Azure Portal > VPN Gateway > Connections. "
                        "If the gateway is no longer needed, consider decommissioning to reduce costs. "
                        "If traffic is expected, investigate VPN client or on-premises routing configuration."
                    ),
                }
            )
    if gw_metrics_list:
        total_in_gb = (
            sum((gm.get("ingress_bytes_24h") or 0) for gm in gw_metrics_list) / 1_000_000_000
        )
        total_out_gb = (
            sum((gm.get("egress_bytes_24h") or 0) for gm in gw_metrics_list) / 1_000_000_000
        )
        findings.append(
            {
                "title": (
                    f"Gateway Traffic Summary (24 h): "
                    f"{total_in_gb:.2f} GB in / {total_out_gb:.2f} GB out — '{sub_name}'"
                ),
                "severity": "INFORMATIONAL",
                "category": "Performance",
                "description": (
                    f"Combined VPN gateway traffic for '{sub_name}' over the last 24 hours: "
                    f"Ingress {total_in_gb:.2f} GB, Egress {total_out_gb:.2f} GB across "
                    f"{len(gw_metrics_list)} gateway(s). "
                    "No latency metrics are available without Azure Network Watcher Connection Monitor configured."
                ),
                "recommendation": (
                    "Configure Azure Network Watcher Connection Monitor to capture "
                    "round-trip latency and packet loss between endpoints. "
                    "Set alerting thresholds for latency > 150 ms and packet loss > 1%."
                ),
            }
        )
    return findings


def _blocked_subscription_finding(sub_topo: dict, sub_name: str, sub_id: str) -> dict:
    """The finding for a subscription discovery could not read (CORE #312).

    Description and recommendation come from fixed text keyed by the stored
    reason's leading category; the reason's own text is never copied, because a
    run before CORE #312 stored raw Azure error text there.
    """
    category = block_reason_category(sub_topo.get("block_reason"))
    if category in BLOCKED_FINDING_CAUSES:
        description = BLOCKED_FINDING_DESCRIPTION.format(
            sub_id=sub_id, category=category, cause=BLOCKED_FINDING_CAUSES[category]
        )
        if category == ACCESS_DENIED:
            recommendation = discovery_blocked_recommendation()
        else:
            recommendation = AZURE_BLOCK_REMEDIATION[category]
    else:
        reason = (
            BLOCKED_FINDING_MISSING_REASON
            if not sub_topo.get("block_reason")
            else BLOCKED_FINDING_UNKNOWN_REASON
        )
        description = BLOCKED_FINDING_LEGACY_DESCRIPTION.format(sub_id=sub_id, reason=reason)
        recommendation = discovery_blocked_recommendation()
    return {
        "title": f"{BLOCKED_FINDING_TITLE_PREFIX} '{sub_name}'",
        "severity": "HIGH",
        "category": "Access Control",
        "description": description,
        "recommendation": recommendation,
    }


def _topology_to_findings(sub_topo: dict) -> list[dict]:
    """Rule-based security checks on a single AzureSubscriptionTopology dict."""
    sub_name = sub_topo.get("subscription_name") or sub_topo.get("subscription_id", "unknown")
    sub_id = sub_topo.get("subscription_id", "unknown")
    if sub_topo.get("discovery_blocked"):
        return [_blocked_subscription_finding(sub_topo, sub_name, sub_id)]
    vnets = sub_topo.get("vnets", [])
    firewalls = sub_topo.get("firewalls", [])
    vnet_gws = sub_topo.get("virtual_network_gateways", [])
    findings: list[dict] = []
    findings += _check_no_firewall(vnets, firewalls, sub_name)
    for vnet in vnets:
        findings += _check_vnet(vnet)
    for nsg in sub_topo.get("nsgs", []):
        findings += _check_nsg(nsg)
    findings += _check_route_tables(sub_topo.get("route_tables", []))
    findings += _check_firewalls(firewalls)
    findings += _check_app_gateways(sub_topo.get("application_gateways", []))
    findings += _check_load_balancers(sub_topo.get("load_balancers", []))
    findings += _check_vnet_gateway_connections(vnet_gws)
    findings += _check_public_ips(sub_topo.get("public_ips", []), sub_name)
    findings += _check_bastion(sub_topo.get("bastion_hosts", []), vnets, sub_name)
    findings += _check_private_endpoints(sub_topo.get("private_endpoints", []))
    findings += _check_gateway_skus(vnet_gws)
    findings += _check_nvas(sub_topo.get("nvas") or [], sub_name)
    for bgp in sub_topo.get("bgp_data") or []:
        findings += _check_bgp_gateway(bgp, vnet_gws)
    findings += _check_observability(sub_topo.get("observability") or {}, vnets, sub_name)
    findings += _check_network_metrics(sub_topo.get("network_metrics") or {}, vnet_gws, sub_name)
    return findings


def _finding_model_to_dict(finding: Any) -> dict:
    """Map a cna.core.findings_schema.Finding to the flat dict shape used by
    _insert_findings (Prisma Finding columns).

    The Prisma Finding table has no ruleId column, so the rule id is embedded
    as a title prefix; the stat-master / encyclopedia / copilot loaders all
    recover it with the shared _RULE_ID_RE extraction."""
    rule_id = finding.rule_id or ""
    title = finding.title
    if rule_id and rule_id not in title:
        title = f"{rule_id}: {title}"
    return {
        "rule_id": rule_id,
        "title": title,
        "severity": str(finding.severity.value).upper(),
        "category": finding.category or "General",
        "description": finding.description or finding.observed_state.fact,
        "recommendation": finding.recommendation
        or (finding.recommendations[0].text if finding.recommendations else ""),
        "traffic_direction": finding.traffic_direction,
        "region": finding.region or "",
        "resource_type": finding.resource_type or "",
        "est_cost_impact": finding.est_monthly_cost_usd,
    }


# ─── Routes ───────────────────────────────────────────────────────────────────


@app.get("/health")
def health() -> dict:
    # Pure liveness probe — no dependency checks (readiness is /ready). Exempt
    # from bearer auth so orchestrators can probe without the shared secret.
    # CNA_BUILD_SHA is baked into the image by 200-build-images so a deployed
    # instance can say which core commit it runs (Admin → Updates in the web tier).
    return {
        "status": "ok",
        "service": "cna-api",
        "version": _api_version(),
        "build_sha": os.environ.get("CNA_BUILD_SHA", ""),
    }


@app.get("/ready")
def ready() -> JSONResponse:
    """Readiness probe (PY-008): 200 only when the database answers ``SELECT 1``.

    ``/health`` stays a pure liveness signal; this endpoint gates traffic on the
    dependency the API cannot function without. Exempt from bearer auth.
    """
    if not DATABASE_URL:
        return JSONResponse(
            status_code=status_for(Outcome.NOT_CONFIGURED),
            content={"status": "not_ready", "checks": {"database": "not_configured"}},
        )
    try:
        _check_db_ready()
    except Exception:
        logger.exception("readiness check failed")
        return JSONResponse(
            status_code=status_for(Outcome.NOT_CONFIGURED),
            content={"status": "not_ready", "checks": {"database": "unreachable"}},
        )
    return JSONResponse(
        status_code=status_for(Outcome.SUCCESS),
        content={"status": "ready", "checks": {"database": "ok"}},
    )


# Legacy phase endpoints — honest 501s until the phases are actually wired up.
# The status flows through the single outcome→status mapping so this endpoint
# can never regress to a fabricated 2xx: NOT_IMPLEMENTED maps to 501 (a 5xx),
# which honestly reflects that the intake phase does not run yet (Requirement
# 2.1).
@app.post("/intake", status_code=status_for(Outcome.NOT_IMPLEMENTED))
def intake(body: dict) -> dict:
    raise HTTPException(
        status_code=status_for(Outcome.NOT_IMPLEMENTED),
        detail="The intake phase is not yet implemented in the API.",
    )


# ─── Client portal publishing (CNA-0.90 §3: the publish story) ───────────────

#: Signing TTL handed to a deployer that will not sign anything, because the
#: publication is appliance-mediated (board CORE #260). Declared rather than
#: written at the call site, and deliberately the smallest legal value: if a
#: future edit ever did sign with it, the result would expire immediately
#: rather than quietly become a long-lived credential nobody meant to issue.
_UNUSED_SIGNING_TTL_HOURS = 1


class PublishRequest(BaseModel):
    engagement_id: str
    # Only the floor is stated here: zero or negative would ask the SDK to sign
    # an already-expired link, which surfaces as a sanitised downstream error
    # rather than a 422. The ceiling is AccessManager's and depends on which
    # kind of link this publication issues — see `portal_link_base`.
    ttl_hours: int = Field(168, ge=1)
    # Board CORE #260. When the caller supplies an appliance portal link base,
    # this publication is APPLIANCE-MEDIATED: nothing is signed, the generated
    # index links back to the appliance, and the returned portal URL is the
    # base itself. The caller mints and owns the portal access token embedded
    # in that base; this handler never parses, logs or stores it. When the
    # field is absent the publication is DIRECT and behaves exactly as before,
    # which is what `cna publish` and workflow 320 rely on.
    portal_link_base: str | None = None


def _slugify_filename(title: str, extension: str) -> str:
    """Turn a deliverable title into an object name both tiers accept.

    ASCII-folded and forced to start with an alphanumeric, because this name
    has a READER now (board CORE #260). ``str.isalnum`` is Unicode-aware, so
    "Café Ltd" used to slugify to ``café-ltd`` and a title beginning "_Draft"
    to ``_draft``; the appliance's redirect endpoint refuses both
    (``PORTAL_OBJECT_NAME`` in ``apps/cna-web/lib/blob.ts``), and because every
    portal refusal is deliberately the same 404, the client would have seen
    "this link is not available" on every download with nothing in the trail
    to say why. ``tests/unit/test_portal_object_name_contract.py`` reconciles
    this function against that regex directly, so the two cannot drift again.

    Folding changes the object name for a non-ASCII title on the direct path
    too. That is intended: an ASCII key is what both clouds, both tiers and a
    URL can carry without re-encoding, and the name is an internal storage
    identifier — the title the client reads comes from the manifest.
    """
    folded = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    safe = "".join(c if c.isalnum() or c in " -_" else "" for c in folded)
    safe = "-".join(safe.lower().split())[:80]
    # Trim leading characters the reader will not accept as the first one.
    safe = safe.lstrip("-_")
    return f"{safe or 'deliverable'}{extension}"


def _load_published_deliverables(engagement_id: str) -> list[dict]:
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, title, type, content, "blobPath", "updatedAt"
                   FROM "Deliverable"
                   WHERE "engagementId" = %s
                     AND "publishedAt" IS NOT NULL
                     AND status = 'COMPLETED'
                   ORDER BY "createdAt" ASC""",
                (engagement_id,),
            )
            rows = cur.fetchall()
    return [dict(row) for row in rows]


def _load_latest_publication(engagement_id: str) -> dict | None:
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, "issuedAt", "expiresAt", "ttlHours",
                          "storageLocation", "deliverableCount"
                   FROM "PortalPublication"
                   WHERE "engagementId" = %s
                   ORDER BY "issuedAt" ASC LIMIT 1""",
                (engagement_id,),
            )
            row = cur.fetchone()
    return dict(row) if row else None


def _record_publication(engagement_id: str, record: dict) -> None:
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO "PortalPublication"
                     (id, "engagementId", cloud, "storageLocation",
                      "deliverableCount", "ttlHours", "issuedAt", "expiresAt", "createdAt")
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
                (
                    str(uuid.uuid4()),
                    engagement_id,
                    record["cloud"],
                    record["storage_location"],
                    record["deliverable_count"],
                    record["ttl_hours"],
                    record["issued_at"],
                    record["expires_at"],
                ),
            )
        conn.commit()


@app.post("/publish")
def publish(request: PublishRequest) -> dict:
    """Publish the engagement's published deliverables to a client portal.

    Uploads them to a private per-engagement scope of the appliance's object
    storage — an Azure Blob container, or the matching ``portal-<id>/`` prefix
    of the AWS artifacts bucket — generates the portal index via
    cna.delivery_portal, and returns a TTL-capped signed portal URL. Which
    cloud that is comes from cna.delivery_portal.portal_publisher, which reads
    CNA_APPLIANCE_CLOUD; this handler never names a cloud itself (board
    CORE #70). The signed URL itself is never persisted (AccessManager's
    contract) — only the publication metadata is recorded, so the caller must
    surface the URL immediately. The cna-worker placeholder that once sketched
    this job is superseded by this endpoint.
    """
    if not DATABASE_URL:
        raise HTTPException(
            status_code=status_for(Outcome.NOT_CONFIGURED),
            detail="DATABASE_URL not configured",
        )

    engagement_id = request.engagement_id

    # Configuration only: no SDK, no credential, no network. A misconfigured
    # appliance is rejected before anything is queried or uploaded.
    from cna.delivery_portal.portal_publisher import (
        InvalidPortalLinkBase,
        InvalidPortalScope,
        PortalStorageNotConfigured,
        resolve_portal_storage,
        validate_portal_link_base,
    )

    try:
        storage_target = resolve_portal_storage(engagement_id)
    except PortalStorageNotConfigured as exc:
        raise HTTPException(
            status_code=status_for(Outcome.NOT_CONFIGURED), detail=str(exc)
        ) from None
    except InvalidPortalScope as exc:
        raise HTTPException(
            status_code=status_for(Outcome.INVALID_REQUEST), detail=str(exc)
        ) from None

    # Board CORE #260. Validated before anything is uploaded, and never logged:
    # the base carries the caller's portal access token, which is a bearer
    # credential for the whole publication.
    link_base: str | None = None
    if request.portal_link_base is not None:
        try:
            link_base = validate_portal_link_base(request.portal_link_base)
        except InvalidPortalLinkBase as exc:
            raise HTTPException(
                status_code=status_for(Outcome.INVALID_REQUEST), detail=str(exc)
            ) from None

    deliverables = _load_published_deliverables(engagement_id)
    if not deliverables:
        raise HTTPException(
            status_code=status_for(Outcome.CONFLICT),
            detail=(
                "No published deliverables for this engagement — publish at least one "
                "deliverable in the app before creating the client portal."
            ),
        )

    # Lazy: the delivery_portal stack needs a cloud storage SDK, which older
    # API images may not carry. build_portal_publisher imports only the one the
    # resolved target needs.
    from cna.delivery_portal.access_manager import (
        APPLIANCE_LINK_MAX_TTL_HOURS,
        DIRECT_LINK_MAX_TTL_HOURS,
        AccessManager,
    )
    from cna.delivery_portal.portal_generator import PortalGenerator
    from cna.delivery_portal.portal_publisher import build_portal_publisher, portal_object_link
    from cna.delivery_portal.retention_engine import RetentionEngine, RetentionExpiredError
    from cna.report_engine.deliverable_manifest import DeliverableManifest, DeliverableRecord

    # DD-019: the retention clock starts at the FIRST publication.
    first_publication = _load_latest_publication(engagement_id)
    delivery_date = (
        first_publication["issuedAt"].isoformat()
        if first_publication and first_publication.get("issuedAt")
        else None
    )
    try:
        RetentionEngine.check(engagement_id, delivery_date)
    except RetentionExpiredError as exc:
        raise HTTPException(status_code=status_for(Outcome.GONE), detail=str(exc)) from None

    try:
        import tempfile

        with tempfile.TemporaryDirectory(prefix="cna-portal-") as tmp:
            tmpdir = Path(tmp)
            manifest = DeliverableManifest(engagement_id=engagement_id)
            file_paths: list[Path] = []
            for row in deliverables:
                content = row.get("content")
                if not content:
                    # Blob-only deliverables would need a download leg; every
                    # current generator stores inline content, so skip and log
                    # rather than fail the whole publication.
                    logger.warning(
                        "publish: deliverable %s has no inline content — skipped", row["id"]
                    )
                    continue
                extension = ".html" if content.lstrip().startswith("<") else ".md"
                path = tmpdir / _slugify_filename(row["title"], extension)
                path.write_text(content, encoding="utf-8")
                file_paths.append(path)
                manifest.add(
                    DeliverableRecord(
                        label=row["title"],
                        path=str(path),
                        format=extension.lstrip("."),
                        lang="en",
                        rendered_at=(
                            row["updatedAt"].isoformat()
                            if row.get("updatedAt")
                            else datetime.now(UTC).isoformat()
                        ),
                    )
                )

            if not file_paths:
                raise HTTPException(
                    status_code=status_for(Outcome.CONFLICT),
                    detail="No publishable deliverable content found for this engagement.",
                )

            # One private scope per engagement, signed-URL-only and deletable
            # as a unit when DD-019 retention expires: a container on Azure,
            # the matching key prefix on AWS. apps/cna-web/lib/blob.ts deletes
            # the same scope on engagement teardown.
            # CORE #260. An appliance-mediated publication signs nothing: the
            # deployer's own signing TTL is irrelevant because no URL it could
            # produce is ever handed out, so it is built with the smallest
            # legal value rather than one the deployer would have to cap and
            # warn about.
            publisher = build_portal_publisher(
                storage_target,
                ttl_hours=_UNUSED_SIGNING_TTL_HOURS if link_base else request.ttl_hours,
            )
            if link_base:
                object_names = publisher.upload_unsigned(file_paths)
                entry_urls = {
                    local_path: portal_object_link(link_base, name)
                    for local_path, name in object_names.items()
                }
            else:
                entry_urls = publisher.upload_all(file_paths)
            storage_location = storage_target.storage_location

            access_record = AccessManager.build_record(
                engagement_id=engagement_id,
                cloud=storage_target.cloud,
                storage_location=storage_location,
                deliverable_count=len(file_paths),
                ttl_hours=request.ttl_hours,
                # The ceiling follows the kind of link, not the cloud: an
                # appliance link outlives any object credential because the
                # object credential is minted per request.
                max_ttl_hours=(
                    APPLIANCE_LINK_MAX_TTL_HOURS if link_base else DIRECT_LINK_MAX_TTL_HOURS
                ),
            )

            entries = PortalGenerator.build_entries(
                manifest=manifest,
                signed_urls=entry_urls,
                current_findings_checksum="",
            )
            portal_path = tmpdir / "index.html"
            PortalGenerator().generate(
                manifest=manifest,
                entries=entries,
                published_at=access_record.issued_at,
                expires_at=access_record.expires_at,
                output_path=portal_path,
            )
            index_object: str | None = None
            if link_base:
                # The index is uploaded unsigned and reached through the
                # appliance, so the base IS the portal URL.
                index_object = publisher.publish_portal_unsigned(portal_path)
                portal_url = link_base
            else:
                portal_url = publisher.publish_portal(portal_path)

        _record_publication(
            engagement_id,
            {
                "cloud": storage_target.cloud,
                "storage_location": storage_location,
                "deliverable_count": len(file_paths),
                "ttl_hours": access_record.ttl_hours,
                "issued_at": access_record.issued_at,
                "expires_at": access_record.expires_at,
            },
        )

        return {
            "ok": True,
            "portal_url": portal_url,
            "deliverable_count": len(file_paths),
            "issued_at": access_record.issued_at,
            "expires_at": access_record.expires_at,
            # CORE #260: present only for an appliance-mediated publication.
            # The caller records them against its portal access token so the
            # redirect endpoint can rebuild the object reference without
            # re-deriving a name this handler already chose.
            "storage_scope": storage_target.scope if link_base else None,
            "index_object": index_object,
        }
    except HTTPException:
        raise
    except Exception as exc:
        # Raw SDK detail is logged server-side; the caller gets a sanitized,
        # category-level message with no raw exception text (Requirement 2.3).
        sanitized = sanitize_downstream_error(
            exc, logger=logger, context=f"publish for engagement {engagement_id}"
        )
        raise HTTPException(
            status_code=status_for(sanitized.outcome),
            detail=sanitized.client_message,
        ) from None


class TestConnectionRequest(BaseModel):
    tenant_id: str
    sp_client_id: str
    sp_client_secret: str


@app.post("/discovery/test-connection")
def test_connection(request: TestConnectionRequest) -> dict:
    """Validate SP credentials against the Azure tenant.

    Plain ``def`` on purpose (T-705): the Azure SDK calls below block, and a
    blocking call inside ``async def`` stalls the event loop — and with it the
    liveness probe. FastAPI runs a sync handler in its threadpool instead.
    """
    try:
        from azure.identity import ClientSecretCredential
        from azure.mgmt.subscription import SubscriptionClient

        cred = ClientSecretCredential(
            request.tenant_id, request.sp_client_id, request.sp_client_secret
        )
        client = SubscriptionClient(cred)
        subs = list(client.subscriptions.list())
        return {
            "ok": True,
            "subscriptions": [{"id": s.subscription_id, "name": s.display_name} for s in subs],
        }
    except Exception as exc:
        # Raw Azure SDK detail is logged server-side; the caller gets a
        # sanitized, category-level message with no raw text (Requirement 2.3).
        sanitized = sanitize_downstream_error(
            exc, logger=logger, context=f"test-connection for tenant {request.tenant_id}"
        )
        raise HTTPException(
            status_code=status_for(sanitized.outcome),
            detail=sanitized.client_message,
        ) from None


# Prefix on a /discovery/start 422 for a stored AWS credential (review R3): the
# strict validator now also applies to rows saved before it existed, so the
# message tells the operator the row itself needs re-saving, not the request.
STORED_AWS_CREDENTIAL_REFUSED_PREFIX = "Re-save this AWS credential on Cloud Credentials:"
# Progress-log note when the hosting account was skipped (review R1).
AWS_OWN_ACCOUNT_NOT_ASSESSED_NOTE = (
    "The appliance's own hosting account is not assessed in appliance-identity "
    "mode; add an access-key credential for it if it is in scope."
)


class AwsTestConnectionRequest(BaseModel):
    role_arn: str
    external_id: str | None = None
    # Board CORE #193. Defaults to ACCESS_KEY so a web tier that predates the
    # field keeps its behaviour; the value is validated, never inferred.
    auth_mode: AwsCredentialSource = AwsCredentialSource.ACCESS_KEY
    access_key_id: str | None = None
    secret_access_key: str | None = None  # plaintext — decrypted by web layer


def _refuse_aws_credential_source(
    source: AwsCredentialSource,
    *,
    role_arn: str,
    access_key_id: str | None,
    secret_access_key: str | None,
    external_id: str | None,
    detail_prefix: str | None,
) -> None:
    """422 unless ``source`` is an API mode and its inputs match it exactly.

    The 422 detail is the refusal plus its remediation, so it says what to
    fix; ``detail_prefix`` (when given) says where.

    The server enforces the mode — never the client: ``APPLIANCE_IDENTITY``
    is refused unless this container's ``CNA_APPLIANCE_CLOUD`` is ``aws`` and
    the ExternalId is one this appliance generated, ``AMBIENT`` (the CLI's) is
    never accepted here, a key sent with a keyless mode is refused rather than
    ignored, and ``role_arn`` must be a strict IAM role ARN (cna.core.auth).
    """

    def refuse(message: str) -> HTTPException:
        detail = f"{detail_prefix} {message}" if detail_prefix else message
        return HTTPException(status_code=status_for(Outcome.INVALID_REQUEST), detail=detail)

    if source not in API_AWS_CREDENTIAL_SOURCES:
        raise refuse(f"AWS credential mode {source.value} is not accepted by the API.")
    try:
        parse_aws_role_arn(role_arn)
        validate_aws_credential_source(
            source,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            external_id=external_id,
        )
    except CredentialSourceError as exc:
        # The message names the mode and the missing input, never a value.
        raise refuse(f"{exc} {exc.remediation}".strip()) from None


@app.post("/discovery/test-connection-aws")
def test_connection_aws(request: AwsTestConnectionRequest) -> dict:
    """Prove the CNA read-only role can be assumed with the chosen credential source.

    ACCESS_KEY: the submitted key pair calls STS. APPLIANCE_IDENTITY: this
    container's own chain (the ECS task role) calls STS with no static key,
    and the role is refused first (409) when it is in the appliance's own
    account or can be assumed WITHOUT the ExternalId (review F2).
    Plain ``def`` on purpose (T-705): boto3 blocks; see ``test_connection``.
    """
    _refuse_aws_credential_source(
        request.auth_mode,
        role_arn=request.role_arn,
        access_key_id=request.access_key_id,
        secret_access_key=request.secret_access_key,
        external_id=request.external_id,
        detail_prefix=None,
    )
    try:
        import boto3  # lazy: keeps Azure-only deployments importable without boto3

        # Lazy for the same reason: the module imports boto3.
        from cna.modules.network.discovery.aws_discovery import (
            TRUST_REFUSAL_CATEGORIES,
            AwsAssumeRoleError,
            refuse_unsafe_appliance_trust,
        )

        if request.auth_mode is AwsCredentialSource.ACCESS_KEY:
            session = boto3.Session(
                aws_access_key_id=request.access_key_id,
                aws_secret_access_key=request.secret_access_key,
            )
        else:
            session = boto3.Session()
        sts = session.client("sts")
        identity = sts.get_caller_identity()
        if request.auth_mode is AwsCredentialSource.APPLIANCE_IDENTITY:
            try:
                # Same session name and duration as the assumption below:
                # only the ExternalId varies, so a RoleSessionName-restricted
                # trust policy cannot pass for ExternalId enforcement.
                refuse_unsafe_appliance_trust(
                    session,
                    parse_aws_role_arn(request.role_arn),
                    own_account_id=identity["Account"],
                    external_id=request.external_id or "",
                    session_name=AWS_TEST_CONNECTION_SESSION_NAME,
                    duration_seconds=AWS_TEST_CONNECTION_SESSION_SECONDS,
                )
            except AwsAssumeRoleError as refusal:
                if refusal.category not in TRUST_REFUSAL_CATEGORIES:
                    raise
                # The message names the operator's role ARN and the fix only.
                raise HTTPException(
                    status_code=status_for(Outcome.CONFLICT), detail=str(refusal)
                ) from None
        kwargs: dict[str, Any] = {
            "RoleArn": request.role_arn,
            "RoleSessionName": AWS_TEST_CONNECTION_SESSION_NAME,
            "DurationSeconds": AWS_TEST_CONNECTION_SESSION_SECONDS,
        }
        if request.external_id:
            kwargs["ExternalId"] = request.external_id
        assumed = sts.assume_role(**kwargs)
        return {
            "ok": True,
            "caller_account": identity["Account"],
            "assumed_role_arn": assumed["AssumedRoleUser"]["Arn"],
        }
    except HTTPException:
        raise  # the 409 trust refusal above: already client-safe
    except Exception as exc:
        # Raw AWS SDK detail is logged server-side; the caller gets a
        # sanitized, category-level message with no raw text (Requirement 2.3).
        sanitized = sanitize_downstream_error(
            exc, logger=logger, context=f"test-connection-aws for role {request.role_arn}"
        )
        raise HTTPException(
            status_code=status_for(sanitized.outcome),
            detail=sanitized.client_message,
        ) from None


class DiscoveryStartRequest(BaseModel):
    job_id: str
    engagement_id: str
    credential_id: str | None = None
    platform: str = "AZURE"  # "AZURE" | "AWS"
    # Azure
    tenant_id: str | None = None
    subscription_ids: list[str] = []
    sp_client_id: str | None = None
    sp_client_secret: str | None = None  # plaintext — decrypted by web layer
    # AWS
    aws_role_arn: str | None = None
    aws_external_id: str | None = None
    aws_regions: list[str] = []
    # Board CORE #193; ACCESS_KEY when absent, for a web tier that predates it.
    aws_auth_mode: AwsCredentialSource = AwsCredentialSource.ACCESS_KEY
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None  # plaintext — decrypted by web layer


@app.post("/discovery/start")
def start_discovery(request: DiscoveryStartRequest) -> dict:
    # Plain ``def`` on purpose (T-705): the job-row writes below block on the
    # database; a sync handler runs in the threadpool, off the event loop. The
    # discovery itself runs on ``_discovery_pool``, not on that threadpool.
    if request.platform.upper() == "AWS":
        if not request.aws_role_arn:
            raise HTTPException(
                status_code=status_for(Outcome.INVALID_REQUEST),
                detail="aws_role_arn is required for AWS discovery",
            )
        _refuse_aws_credential_source(
            request.aws_auth_mode,
            role_arn=request.aws_role_arn,
            access_key_id=request.aws_access_key_id,
            secret_access_key=request.aws_secret_access_key,
            external_id=request.aws_external_id,
            detail_prefix=STORED_AWS_CREDENTIAL_REFUSED_PREFIX,
        )
        _start_job(_run_aws_discovery, request)
        return {"job_id": request.job_id, "status": "RUNNING"}

    if not request.tenant_id:
        raise HTTPException(
            status_code=status_for(Outcome.INVALID_REQUEST),
            detail="tenant_id is required",
        )
    _start_job(_run_azure_discovery, request)
    return {"job_id": request.job_id, "status": "RUNNING"}


def _start_job(
    worker: Callable[[DiscoveryStartRequest, job_lease.JobLease | None], None],
    request: DiscoveryStartRequest,
) -> None:
    """Admit, claim and submit one job (CORE #164).

    The admission slot is reserved *before* the claim: at capacity the start is
    refused with 503 + Retry-After and the row is left QUEUED, untouched. Once
    reserved, the slot is freed by the job's done-callback, or here if the
    claim or the submission fails.
    """
    if not _discovery_pool.reserve_slot():
        logger.warning(
            "[job:%s] refused: %d discovery job(s) already accepted",
            request.job_id,
            DISCOVERY_MAX_PENDING,
        )
        raise HTTPException(
            status_code=status_for(Outcome.UNAVAILABLE),
            detail=_DISCOVERY_BUSY_ERROR,
            headers={"Retry-After": str(DISCOVERY_RETRY_AFTER_SECONDS)},
        )
    try:
        lease = _claim_or_raise(request.job_id)
        _submit_worker(worker, request, lease)
    except BaseException:
        _discovery_pool.release_slot()
        raise


def _submit_worker(
    worker: Callable[[DiscoveryStartRequest, job_lease.JobLease | None], None],
    request: DiscoveryStartRequest,
    lease: job_lease.JobLease | None,
) -> None:
    """Hand a claimed job, with its already-running heartbeat, to the discovery executor.

    Refused with 503 when the process began shutting down — the executor checks
    the shutdown latch *after* the claim, because a claim can land after the
    shutdown sweep — or when the executor will not take the job. Either way the
    heartbeat is stopped and the claimed job released (owner-guarded) so it does
    not wait for lease expiry.
    """
    job_id = request.job_id
    try:
        future = _discovery_pool.submit(worker, request, lease)
    except Exception as exc:
        logger.warning("[job:%s] discovery not scheduled: %s", job_id, exc)
        _abandon_claim(job_id, lease)
        raise HTTPException(
            status_code=status_for(Outcome.UNAVAILABLE), detail=_RESTARTING_JOB_ERROR
        ) from None
    future.add_done_callback(partial(_on_worker_done, job_id, lease))
    if lease is not None:
        lease.on_abandon = future.cancel


def _claim_or_raise(job_id: str) -> job_lease.JobLease | None:
    """Claim the job for this process and start its heartbeat, or refuse (CORE #164).

    404 when the row does not exist; 409 with the current status when it is not
    QUEUED (already running, finished or cancelled) — a retried or doubled POST
    never starts a second worker. The heartbeat starts here, on its own daemon
    thread, the moment the claim commits: the job may wait in the discovery
    executor's queue when every worker is busy, and the claim must not expire meanwhile.
    Local dev (no database) has no row to claim and returns ``None``.
    """
    if not DATABASE_URL:
        return None
    current = _claim_job(job_id)
    if current is None:
        return _start_job_lease(job_id)
    if current == _JOB_MISSING:
        raise HTTPException(status_code=status_for(Outcome.NOT_FOUND), detail="job not found")
    raise HTTPException(
        status_code=status_for(Outcome.CONFLICT),
        detail=f"job is {current}, not QUEUED — it cannot be started again",
    )


# The DiscoveryJob columns GET /discovery/jobs/{job_id} returns (CORE #324).
# "errorMessage" and "progressLog" are deliberately absent: rows written before
# CORE #316 can hold raw provider error text in them, and nothing reads them
# here (the web tier reads the database and redacts them for display).
_JOB_STATUS_FIELDS: tuple[str, ...] = (
    "id",
    "status",
    "startedAt",
    "completedAt",
    "findingsCount",
    "updatedAt",
    "heartbeatAt",
    "cancelRequestedAt",
)


@app.get("/discovery/jobs/{job_id}")
def get_job_status(job_id: str) -> dict:
    if not DATABASE_URL:
        raise HTTPException(
            status_code=status_for(Outcome.NOT_CONFIGURED),
            detail="DATABASE_URL not configured",
        )
    # Reap this job first if its lease has expired, so the row read below
    # reflects the ended state rather than a RUNNING spinner forever (REL-001).
    _reap_stale_jobs(job_id)
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, status, "startedAt", "completedAt",
                          "findingsCount", "updatedAt",
                          "heartbeatAt", "cancelRequestedAt"
                   FROM "DiscoveryJob" WHERE id = %s""",
                (job_id,),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=status_for(Outcome.NOT_FOUND), detail="job not found")
    # Only the listed fields, whatever the row holds (CORE #324).
    return {key: value for key, value in dict(row).items() if key in _JOB_STATUS_FIELDS}


@app.post("/discovery/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict:
    """Cancel a discovery job (CORE #164).

    QUEUED ends CANCELLED at once. RUNNING is cooperative: ``cancelRequestedAt``
    is set and the worker ends CANCELLED at its next checkpoint without writing
    findings (cloud SDK calls already in flight finish first); if the job's lease
    has already expired it is reaped to CANCELLED right here. A RUNNING job with
    no heartbeat was started by an API image older than the lease, whose worker
    never reads ``cancelRequestedAt`` and writes unconditionally: nothing is
    recorded, an expired one is reaped (FAILED, as before), and otherwise the
    cancel is refused with 409 rather than accepted and silently ignored. A
    finished job is a 409 carrying its status; an unknown id is a 404.
    """
    if not DATABASE_URL:
        raise HTTPException(
            status_code=status_for(Outcome.NOT_CONFIGURED),
            detail="DATABASE_URL not configured",
        )
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                'SELECT status, "heartbeatAt" FROM "DiscoveryJob" WHERE id = %s FOR UPDATE',
                (job_id,),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(
                    status_code=status_for(Outcome.NOT_FOUND), detail="job not found"
                )
            status = str(row["status"])
            legacy = status == "RUNNING" and row["heartbeatAt"] is None
            if status == "QUEUED":
                cur.execute(
                    """UPDATE "DiscoveryJob"
                       SET status = 'CANCELLED', "errorMessage" = %s,
                           "completedAt" = NOW(), "updatedAt" = NOW()
                       WHERE id = %s AND status = 'QUEUED'""",
                    (_CANCELLED_JOB_MESSAGE, job_id),
                )
            elif status == "RUNNING" and not legacy:
                # Only leased rows reach here; the CASE also keeps a legacy row's
                # updatedAt (its liveness timestamp) untouched if one ever does.
                cur.execute(
                    """UPDATE "DiscoveryJob"
                       SET "cancelRequestedAt" = COALESCE("cancelRequestedAt", NOW()),
                           "updatedAt" = CASE WHEN "heartbeatAt" IS NOT NULL
                                              THEN NOW() ELSE "updatedAt" END
                       WHERE id = %s AND status = 'RUNNING'""",
                    (job_id,),
                )
            elif status != "RUNNING":
                raise HTTPException(
                    status_code=status_for(Outcome.CONFLICT),
                    detail=f"job is already {status}; there is nothing to cancel",
                )
        conn.commit()
    if status == "QUEUED":
        return {"job_id": job_id, "status": "CANCELLED", "cancel_requested": False}
    if legacy:
        # An expired legacy job is reaped (FAILED — no cancel was recorded);
        # a live one cannot be stopped by this API.
        if _reap_stale_jobs(job_id):
            raise HTTPException(
                status_code=status_for(Outcome.CONFLICT),
                detail="job is already FAILED (it had stopped reporting progress); "
                "there is nothing to cancel",
            )
        raise HTTPException(
            status_code=status_for(Outcome.CONFLICT), detail=_LEGACY_CANCEL_CONFLICT
        )
    # An orphaned RUNNING job will never reach a checkpoint: reap it now.
    if _reap_stale_jobs(job_id):
        return {"job_id": job_id, "status": "CANCELLED", "cancel_requested": True}
    return {"job_id": job_id, "status": "RUNNING", "cancel_requested": True}


# ─── Background discovery task ────────────────────────────────────────────────


def _cleanup_discovery_tmpdir(job_id: str, tmpdir: Path | None) -> None:
    """Remove a discovery job's scratch directory (T-715).

    EngagementStore writes the raw topology under this tree. Nothing reads it
    once the job has written its findings and topologyJson to the database, but
    before T-715 it was never removed: every discovery run leaked a directory
    into the container filesystem for the life of the pod.

    Called from a `finally`, so it also runs when the job raises. It must never
    turn a completed discovery into a failed one — cleanup problems are logged
    and swallowed.
    """
    if tmpdir is None:
        return
    try:
        shutil.rmtree(tmpdir)
    except OSError:
        logger.warning(
            "[job:%s] could not remove scratch directory %s", job_id, tmpdir, exc_info=True
        )


def _attach_job_lease(job_id: str, lease: job_lease.JobLease | None) -> job_lease.JobLease | None:
    """The worker takes over the heartbeat the start handler began (CORE #164).

    A worker called without one (a direct call, not via ``/discovery/start``)
    starts its own, as before.
    """
    if lease is None:
        lease = _start_job_lease(job_id)
    if lease is not None:
        lease.attach()
    return lease


def _run_azure_discovery(
    request: DiscoveryStartRequest, lease: job_lease.JobLease | None = None
) -> None:
    job_id = request.job_id
    engagement_id = request.engagement_id
    progress: list[str] = []
    lease = _attach_job_lease(job_id, lease)

    def _log(msg: str) -> None:
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        entry = f"[{ts} UTC] {msg}"
        progress.append(entry)
        logger.info("[job:%s] %s", job_id, msg)
        _record_progress(job_id, lease, progress)

    tmpdir: Path | None = None
    try:
        _log("Initialising discovery engine…")
        tmpdir = Path(mkdtemp(prefix="cna-discovery-"))
        store = EngagementStore(data_dir=tmpdir, engagement_id=engagement_id)

        options = AzureDiscoveryOptions(
            tenant_id=request.tenant_id,  # type: ignore[arg-type]
            subscription_ids=request.subscription_ids,
            client_id=request.sp_client_id,
            client_secret=request.sp_client_secret,
        )

        using_sp = bool(request.sp_client_id and request.sp_client_secret)
        auth_method = "service principal" if using_sp else "managed identity (no SP secret)"
        _log(f"Auth: {auth_method} | tenant {request.tenant_id}")
        if request.subscription_ids:
            sub_list = ", ".join(request.subscription_ids)
            _log(f"Targeting {len(request.subscription_ids)} subscription(s): {sub_list}")
        else:
            _log("No subscription filter — will discover all accessible subscriptions.")

        # Wire the discovery engine's internal progress into the job's progress log.
        discovery = AzureDiscovery(store, options, progress_callback=_log)

        _log("Running discovery — this may take a few minutes…")
        topology = discovery.run()

        _log(f"Scanned {len(topology.subscriptions)} subscription(s).")

        all_findings: list[dict] = []
        for sub_topo in topology.subscriptions:
            sub_dict: dict[str, Any] = json.loads(sub_topo.model_dump_json())
            sub_findings = _topology_to_findings(sub_dict)
            all_findings.extend(sub_findings)
            _log(
                f"  {sub_dict.get('subscription_name') or sub_dict.get('subscription_id')} "
                f"→ {len(sub_findings)} finding(s)"
            )

        # Phase B: FinOps + BC/DR generators from the cna package
        try:
            enriched = generate_finops_findings(topology) + generate_bcdr_findings(topology)
            all_findings.extend(_finding_model_to_dict(f) for f in enriched)
            _log(f"FinOps/BC-DR analysis → {len(enriched)} additional finding(s).")
        except Exception as exc:  # analysis must never fail the discovery run
            logger.exception("[job:%s] finops/bcdr analysis failed", job_id)
            _log(f"FinOps/BC-DR analysis skipped: {exc}")

        # Tag ALL findings (existing + new) with a traffic-direction plane
        for f in all_findings:
            if not f.get("traffic_direction"):
                f["traffic_direction"] = classify_traffic_direction(
                    f.get("rule_id", ""),
                    f.get("category", ""),
                    f.get("resource_type", ""),
                )

        if not DATABASE_URL:
            logger.warning(
                "[job:%s] DATABASE_URL is not set — %d finding(s) will NOT be persisted.",
                job_id,
                len(all_findings),
            )
        _log(f"Writing {len(all_findings)} finding(s) to database…")
        _persist_discovery_result(
            job_id,
            engagement_id,
            request.credential_id,
            all_findings,
            topology.model_dump_json(),
            [*progress, "Done."],
        )

        # Phase C: materialize stat-master records (best effort — never fail the job)
        try:
            count = rebuild_metrics(engagement_id)
            logger.info("[job:%s] rebuilt %d stat-master record(s)", job_id, count)
        except Exception:
            logger.exception("[job:%s] stat-master rebuild failed", job_id)

    except _JobInterrupted as stop:
        _end_interrupted_job(job_id, stop.reason, progress)
    except Exception as exc:
        if lease is not None and lease.reason is not None:
            # The stop signal surfaced as another error (an SDK wrapped it).
            _end_interrupted_job(job_id, lease.reason, progress)
            return
        # Raw exception text can embed tenant/client ids, AAD endpoints, DB host
        # or a plaintext secret; persist only the sanitized, category-level
        # message (PY-011). The full detail is logged server-side by the
        # sanitizer and the logger.exception above.
        sanitized = sanitize_downstream_error(
            exc, logger=logger, context=f"azure discovery job {job_id}"
        )
        logger.exception("[job:%s] discovery failed", job_id)
        _fail_job(job_id, sanitized.client_message, progress)
    finally:
        if lease is not None:
            lease.stop()
        _cleanup_discovery_tmpdir(job_id, tmpdir)


def _aws_refusal_message(exc: Exception) -> str | None:
    """The operator-facing text for a categorised AWS assumption refusal, else None.

    ``AwsAssumeRoleError`` (trust refusals, denied AssumeRole, ListAccounts
    denied) carries a fixed message naming the operator's own role ARN, a
    category and a remediation — never AWS's error text (that stays on the
    chained ``__cause__``, which is not read here). Anything else goes to
    ``sanitize_downstream_error``.
    """
    if not isinstance(exc, CNAAuthError):
        return None
    # Lazy: the module imports boto3 (Azure-only deployments stay importable).
    from cna.modules.network.discovery.aws_discovery import AwsAssumeRoleError

    if not isinstance(exc, AwsAssumeRoleError):
        return None
    message = f"AWS discovery refused ({exc.category}): {exc}"
    if exc.remediation:
        message += f" Fix: {exc.remediation}"
    return message


def _run_aws_discovery(
    request: DiscoveryStartRequest, lease: job_lease.JobLease | None = None
) -> None:
    """AWS counterpart of _run_azure_discovery (CNA-0.90 §3: AWS end-to-end).

    Findings come from the cna package's AnalysisEngine AWS rules rather than
    a second bespoke rule set here — the ~1,000 lines of _check_* helpers
    above are Azure-shaped, and the engine's AWS rules are already tested.
    The FinOps/BC-DR generators are typed AzureTopology-only and are skipped.
    """
    job_id = request.job_id
    engagement_id = request.engagement_id
    progress: list[str] = []
    lease = _attach_job_lease(job_id, lease)

    def _log(msg: str) -> None:
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        entry = f"[{ts} UTC] {msg}"
        progress.append(entry)
        logger.info("[job:%s] %s", job_id, msg)
        _record_progress(job_id, lease, progress)

    tmpdir: Path | None = None
    try:
        # Lazy: keeps Azure-only deployments importable without boto3.
        from cna.ai_engine.analysis_engine import AnalysisEngine, AnalysisOptions
        from cna.modules.network.discovery.aws_discovery import (
            OWN_ACCOUNT_REFUSED,
            AWSDiscovery,
        )
        from cna.modules.network.discovery.aws_discovery import (
            DiscoveryOptions as AwsDiscoveryOptions,
        )

        _log("Initialising AWS discovery engine…")
        tmpdir = Path(mkdtemp(prefix="cna-discovery-"))
        store = EngagementStore(data_dir=tmpdir, engagement_id=engagement_id)

        options = AwsDiscoveryOptions(
            org_role_arn=request.aws_role_arn,  # type: ignore[arg-type]  # validated at the endpoint
            external_id=request.aws_external_id,
            regions=request.aws_regions,
            credential_source=request.aws_auth_mode,
            access_key_id=request.aws_access_key_id,
            secret_access_key=request.aws_secret_access_key,
        )

        _log(f"Role: {request.aws_role_arn}")
        _log(f"Credential source: {request.aws_auth_mode.value}")
        if request.aws_regions:
            _log(
                f"Targeting {len(request.aws_regions)} region(s): {', '.join(request.aws_regions)}"
            )
        else:
            _log("No region filter — will discover all enabled regions.")

        discovery = AWSDiscovery(store, options, progress_callback=_log)

        _log("Running discovery — this may take a few minutes…")
        topology = discovery.run()

        blocked = sum(1 for r in topology.regions if r.discovery_blocked)
        _log(
            f"Scanned {len(topology.regions)} region(s) across "
            f"{len(topology.accounts)} account(s)" + (f" — {blocked} blocked." if blocked else ".")
        )
        # Review R1: every account not entered is named, with its category.
        # The list also travels in topologyJson (AWSTopology.skipped_accounts).
        for skipped in topology.skipped_accounts:
            _log(f"Skipped AWS account {skipped.account_id} ({skipped.reason}).")
        if any(s.reason == OWN_ACCOUNT_REFUSED for s in topology.skipped_accounts):
            _log(AWS_OWN_ACCOUNT_NOT_ASSESSED_NOTE)
        # Review F4: the member role actually assumed in each account (root path
        # or the org role's path). Derived from the operator's own role ARN.
        for account_id, role_arn in discovery.assumed_member_roles.items():
            _log(f"AWS account {account_id}: assumed {role_arn}.")

        _log("Running analysis rules…")
        engine = AnalysisEngine(
            store=store,
            options=AnalysisOptions(load_aws=True, load_azure=False, dry_run=True),
        )
        report = engine.run(aws_topology=topology)
        all_findings = [_finding_model_to_dict(f) for f in report.findings]
        _log(f"Analysis → {len(all_findings)} finding(s).")

        # Tag findings with a traffic-direction plane (same as the Azure path)
        for f in all_findings:
            if not f.get("traffic_direction"):
                f["traffic_direction"] = classify_traffic_direction(
                    f.get("rule_id", ""),
                    f.get("category", ""),
                    f.get("resource_type", ""),
                )

        if not DATABASE_URL:
            logger.warning(
                "[job:%s] DATABASE_URL is not set — %d finding(s) will NOT be persisted.",
                job_id,
                len(all_findings),
            )
        _log(f"Writing {len(all_findings)} finding(s) to database…")
        _persist_discovery_result(
            job_id,
            engagement_id,
            request.credential_id,
            all_findings,
            topology.model_dump_json(),
            [*progress, "Done."],
        )

    except _JobInterrupted as stop:
        _end_interrupted_job(job_id, stop.reason, progress)
    except Exception as exc:
        if lease is not None and lease.reason is not None:
            # The stop signal surfaced as another error (an SDK wrapped it).
            _end_interrupted_job(job_id, lease.reason, progress)
            return
        # Sanitize before persisting — raw boto3/psycopg2 text can carry ARNs,
        # endpoints, or a plaintext secret into DiscoveryJob.errorMessage (PY-011).
        error_message = _aws_refusal_message(exc)
        if error_message is None:
            error_message = sanitize_downstream_error(
                exc, logger=logger, context=f"aws discovery job {job_id}"
            ).client_message
        else:
            progress.append(error_message)
        logger.exception("[job:%s] AWS discovery failed", job_id)
        _fail_job(job_id, error_message, progress)
    finally:
        if lease is not None:
            lease.stop()
        _cleanup_discovery_tmpdir(job_id, tmpdir)
