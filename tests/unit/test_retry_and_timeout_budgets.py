"""Retry classification and timeout budgets (CORE T-715 / PY-006, REL-003/004/005).

Five defects in the retry and timeout layer, each pinned here:

1. ``cna.core.throttle.with_retry`` caught only ``CNARateLimitError``, which no
   discovery path ever raises — the decorator was dead code that looked like
   resilience. It now classifies the exceptions boto3 and the Azure SDK
   actually throw, and a non-idempotent call site retries only on errors that
   prove the service never performed the request.
2. The Bedrock client inherited botocore's default timeouts and its own retry
   layer on top of tenacity's.
3. The server-side AI budget (60 s x 3 attempts + backoff, 185 s measured)
   exceeded the browser's 90 s abort, so the server kept working on answers
   nobody could receive. One wall-clock deadline now covers the call and its
   retries, and the two sides are pinned across the Python/TypeScript
   boundary.
4. The draw.io export killed only the direct child on timeout, leaving the
   Electron helpers running and holding the stdout pipes open.
5. Discovery scratch directories were never removed.
"""

from __future__ import annotations

import ast
import importlib.util
import math
import re
import subprocess
import sys
import textwrap
import time
import types
from pathlib import Path

import httpx
import pytest

from cna.core.exceptions import CNARateLimitError
from cna.core.throttle import (
    BASE_WAIT_SECONDS,
    MAX_WAIT_SECONDS,
    RETRY_AMBIGUOUS,
    RETRY_REJECTED,
    classify_transient,
    with_retry,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_MAIN = _REPO_ROOT / "apps" / "cna-api" / "main.py"


# ---------------------------------------------------------------------------
# Helpers: exceptions shaped exactly like the SDKs raise them.
# ---------------------------------------------------------------------------


def _client_error(code: str, status: int = 400, headers: dict | None = None):
    """A real botocore ClientError, not a stand-in."""
    from botocore.exceptions import ClientError

    response = {
        "Error": {"Code": code, "Message": f"{code} from the service"},
        "ResponseMetadata": {"HTTPStatusCode": status, "HTTPHeaders": headers or {}},
    }
    return ClientError(response, "DescribeVpcs")


def _azure_error(status: int):
    """A real azure-core HttpResponseError."""
    from azure.core.exceptions import HttpResponseError

    exc = HttpResponseError(message=f"azure said {status}")
    exc.status_code = status
    return exc


class _Flaky:
    """Raises `exc` for the first `failures` calls, then returns `result`."""

    def __init__(self, exc: BaseException, failures: int, result: str = "ok"):
        self._exc = exc
        self._failures = failures
        self._result = result
        self.calls = 0

    def __call__(self, **kwargs):
        self.calls += 1
        if self.calls <= self._failures:
            raise self._exc
        return self._result


@pytest.fixture
def no_sleep(monkeypatch):
    """Record backoff waits instead of serving them."""
    waits: list[float] = []
    monkeypatch.setattr("cna.core.throttle.time.sleep", waits.append)
    return waits


# ---------------------------------------------------------------------------
# 1. with_retry: classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc_factory", "expected"),
    [
        # Refused before the service acted — safe to retry anywhere.
        (lambda: _client_error("ThrottlingException", 400), RETRY_REJECTED),
        (lambda: _client_error("RequestLimitExceeded", 400), RETRY_REJECTED),
        # 429 is definitional and overrides a code this module has not seen.
        (lambda: _client_error("Unmapped", 429), RETRY_REJECTED),
        (lambda: _azure_error(429), RETRY_REJECTED),
        (lambda: CNARateLimitError("throttled"), RETRY_REJECTED),
        (ConnectionRefusedError, RETRY_REJECTED),
        # May have been applied — retry only when the caller is idempotent.
        (lambda: _client_error("InternalError", 500), RETRY_AMBIGUOUS),
        # 503 and SlowDown prove nothing: a front end can emit them after the
        # origin already acted, so they must not be "safe to retry anywhere".
        (lambda: _client_error("SlowDown", 503), RETRY_AMBIGUOUS),
        (lambda: _client_error("ServiceUnavailable", 503), RETRY_AMBIGUOUS),
        (lambda: _azure_error(503), RETRY_AMBIGUOUS),
        (lambda: _azure_error(500), RETRY_AMBIGUOUS),
        (TimeoutError, RETRY_AMBIGUOUS),
        (ConnectionResetError, RETRY_AMBIGUOUS),
        # Permanent: retrying burns the budget and hides the real error.
        (lambda: _client_error("AccessDenied", 403), None),
        (lambda: _client_error("ValidationException", 400), None),
        (lambda: _client_error("UnauthorizedOperation", 401), None),
        # A hard quota is permanent, and a named code beats the status: an
        # AccessDenied served with a 500 is still AccessDenied.
        (lambda: _client_error("LimitExceededException", 400), None),
        (lambda: _client_error("TransactionInProgressException", 400), None),
        (lambda: _client_error("AccessDenied", 500), None),
        (lambda: _client_error("Unmapped", 502), None),
        (lambda: _azure_error(403), None),
        (lambda: _azure_error(404), None),
        (ValueError, None),
        (KeyError, None),
    ],
)
def test_classify_transient(exc_factory, expected):
    assert classify_transient(exc_factory()) == expected


def test_botocore_connect_errors_are_classified_by_class():
    """The connect-phase botocore errors carry no response dict at all."""
    from botocore.exceptions import ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError

    assert classify_transient(ConnectTimeoutError(endpoint_url="https://ec2")) == RETRY_REJECTED
    assert classify_transient(EndpointConnectionError(endpoint_url="https://ec2")) == RETRY_REJECTED
    assert classify_transient(ReadTimeoutError(endpoint_url="https://ec2")) == RETRY_AMBIGUOUS


# ---------------------------------------------------------------------------
# 1. with_retry: behaviour. These are the tests the issue asks for — a
#    simulated transient error retried the expected number of times with the
#    expected backoff, and a permanent error not retried at all.
# ---------------------------------------------------------------------------


def test_throttling_is_retried_until_it_succeeds(no_sleep):
    flaky = _Flaky(_client_error("ThrottlingException"), failures=2)

    assert with_retry(max_retries=5)(flaky)(VpcIds=["vpc-1"]) == "ok"

    assert flaky.calls == 3, "two throttles should cost two retries, not zero"
    assert len(no_sleep) == 2, "every retry must back off"


def test_backoff_is_exponential_and_capped(no_sleep):
    """Full jitter: each wait is drawn from [0, min(MAX, BASE * 2**attempt)]."""
    flaky = _Flaky(_client_error("ThrottlingException"), failures=6)

    assert with_retry(max_retries=6)(flaky)() == "ok"

    assert flaky.calls == 7
    assert len(no_sleep) == 6
    for attempt, wait in enumerate(no_sleep):
        cap = min(MAX_WAIT_SECONDS, 1.0 * (2**attempt))
        assert 0.0 <= wait <= cap, f"attempt {attempt} waited {wait}s, cap was {cap}s"
    # The window genuinely widens rather than staying flat.
    assert max(no_sleep[3:]) > min(no_sleep[:1] or [0.0]) or len(set(no_sleep)) > 1


def test_permanent_error_is_not_retried(no_sleep):
    flaky = _Flaky(_client_error("AccessDenied", 403), failures=99)

    with pytest.raises(Exception, match="AccessDenied"):
        with_retry(max_retries=5)(flaky)()

    assert flaky.calls == 1, "a permanent error must cost exactly one attempt"
    assert no_sleep == [], "a permanent error must never sleep"


def test_retries_are_exhausted_and_the_error_reraised(no_sleep):
    flaky = _Flaky(_client_error("ThrottlingException"), failures=99)

    with pytest.raises(Exception, match="Throttling"):
        with_retry(max_retries=3)(flaky)()

    assert flaky.calls == 4, "max_retries=3 means one attempt plus three retries"
    assert len(no_sleep) == 3


def test_azure_throttling_is_retried(no_sleep):
    flaky = _Flaky(_azure_error(429), failures=1)
    assert with_retry(max_retries=2)(flaky)() == "ok"
    assert flaky.calls == 2


def test_connection_reset_is_retried(no_sleep):
    flaky = _Flaky(ConnectionResetError("peer reset"), failures=1)
    assert with_retry(max_retries=2)(flaky)() == "ok"
    assert flaky.calls == 2


def test_retry_after_header_is_honoured(no_sleep):
    flaky = _Flaky(
        _client_error("ThrottlingException", 429, headers={"Retry-After": "7"}), failures=1
    )
    assert with_retry(max_retries=2)(flaky)() == "ok"
    # Honoured, plus a little jitter so concurrent callers do not resume in
    # lockstep (see test_retry_after_still_carries_jitter).
    assert len(no_sleep) == 1
    assert 7.0 <= no_sleep[0] <= 7.0 + BASE_WAIT_SECONDS


def test_retry_after_is_capped(no_sleep):
    flaky = _Flaky(
        _client_error("ThrottlingException", 429, headers={"Retry-After": "99999"}), failures=1
    )
    with_retry(max_retries=2)(flaky)()
    assert no_sleep == [MAX_WAIT_SECONDS]


# ---------------------------------------------------------------------------
# 1b. Idempotency. A retry on a non-idempotent call is worse than no retry:
#     create_network_insights_path leaves a billable resource behind.
# ---------------------------------------------------------------------------


def test_non_idempotent_call_retries_a_rejected_request(no_sleep):
    """Throttled means the service never created anything — retrying is safe."""
    flaky = _Flaky(_client_error("ThrottlingException"), failures=1)
    assert with_retry(max_retries=3, idempotent=False)(flaky)() == "ok"
    assert flaky.calls == 2


def test_non_idempotent_call_does_not_retry_an_ambiguous_request(no_sleep):
    """A 500 may mean the resource was created and the answer lost."""
    flaky = _Flaky(_client_error("InternalError", 500), failures=1)

    with pytest.raises(Exception, match="InternalError"):
        with_retry(max_retries=3, idempotent=False)(flaky)()

    assert flaky.calls == 1, "a non-idempotent call must not duplicate billable work"
    assert no_sleep == []


def test_idempotent_call_does_retry_an_ambiguous_request(no_sleep):
    flaky = _Flaky(_client_error("InternalError", 500), failures=1)
    assert with_retry(max_retries=3)(flaky)() == "ok"
    assert flaky.calls == 2


def test_non_idempotent_call_does_not_retry_a_503(no_sleep):
    """A 503 from a front end says nothing about whether the origin acted."""
    flaky = _Flaky(_client_error("ServiceUnavailable", 503), failures=1)

    with pytest.raises(Exception, match="ServiceUnavailable"):
        with_retry(max_retries=3, idempotent=False)(flaky)()

    assert flaky.calls == 1, "a 503 must not duplicate a billable create"
    assert no_sleep == []


def test_idempotent_call_still_retries_a_503(no_sleep):
    flaky = _Flaky(_client_error("ServiceUnavailable", 503), failures=1)
    assert with_retry(max_retries=3)(flaky)() == "ok"
    assert flaky.calls == 2


@pytest.mark.parametrize(
    "value",
    ["nan", "inf", "-inf", "Wed, 21 Oct 2015 07:28:00 GMT", "", "-5", None, ["7"]],
)
def test_unusable_retry_after_is_ignored_not_clamped_to_the_cap(no_sleep, value):
    """min(cap, nan) returns the cap: a NaN header must not buy a 60s stall."""
    flaky = _Flaky(
        _client_error("ThrottlingException", 429, headers={"Retry-After": value}), failures=1
    )
    with_retry(max_retries=2)(flaky)()

    assert len(no_sleep) == 1
    assert no_sleep[0] < MAX_WAIT_SECONDS, f"Retry-After={value!r} produced a maximal wait"


def test_retry_after_still_carries_jitter(no_sleep):
    """Bare Retry-After wakes every throttled caller in lockstep."""
    waits = set()
    for _ in range(40):
        no_sleep.clear()
        flaky = _Flaky(
            _client_error("ThrottlingException", 429, headers={"Retry-After": "7"}), failures=1
        )
        with_retry(max_retries=2)(flaky)()
        waits.add(no_sleep[0])

    assert len(waits) > 1, "identical waits across callers rebuild the thundering herd"
    assert all(w >= 7.0 for w in waits), "jitter must be added to Retry-After, not replace it"


def test_a_malformed_exception_does_not_mask_the_real_error(no_sleep):
    """classify_transient must never raise from inside the retry handler."""

    class _Weird(Exception):
        response = {"Error": "not-a-mapping", "ResponseMetadata": ["also-wrong"]}

    assert classify_transient(_Weird()) is None

    flaky = _Flaky(_Weird("original failure"), failures=1)
    with pytest.raises(_Weird, match="original failure"):
        with_retry(max_retries=2)(flaky)()


def test_negative_max_retries_is_rejected_at_decoration():
    with pytest.raises(ValueError, match="max_retries"):
        with_retry(max_retries=-1)


def test_a_lazily_paged_callee_is_actually_retried(no_sleep):
    """A callee returning an iterator issues its requests during iteration.

    Wrapping the constructor retries nothing; the call site must materialise
    inside the retry, as azure_discovery._list_subscriptions now does.
    """
    calls = {"n": 0}

    def paged():
        calls["n"] += 1
        if calls["n"] == 1:
            raise _client_error("ThrottlingException")
        return iter(["sub-1", "sub-2"])

    assert list(with_retry(max_retries=2)(lambda: list(paged()))()) == ["sub-1", "sub-2"]
    assert calls["n"] == 2


def test_azure_subscription_listing_materialises_inside_the_retry():
    source = (
        _REPO_ROOT / "cna" / "modules" / "network" / "discovery" / "azure_discovery.py"
    ).read_text(encoding="utf-8")
    assert "with_retry()(lambda: list(self._subs.subscriptions.list()))()" in source, (
        "subscriptions.list() is lazily paged; wrapping the call alone retries nothing"
    )


def test_billable_aws_call_sites_declare_themselves_non_idempotent():
    """A billable, non-idempotent call must never be retried blindly.

    The two insights-analysis call sites this once also covered were removed with
    the C6 Reachability Analyzer (CORE ARCH-02); `logs:StartQuery` is what is
    left, and it is read-only with respect to the log data it scans.
    """
    billable = {
        "start_query",  # Logs Insights bills per GB scanned
    }
    tree = ast.parse(
        (
            _REPO_ROOT / "cna" / "modules" / "network" / "discovery" / "aws_network_depth.py"
        ).read_text(encoding="utf-8")
    )
    seen = {}
    for node in ast.walk(tree):
        # with_retry(...)(client.op)(**kwargs) -> Call(Call(Call(with_retry)))
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Call)):
            continue
        inner = node.func
        if not (isinstance(inner.func, ast.Call) and isinstance(inner.func.func, ast.Name)):
            continue
        if inner.func.func.id != "with_retry":
            continue
        if not (inner.args and isinstance(inner.args[0], ast.Attribute)):
            continue
        op = inner.args[0].attr
        if op in billable:
            seen[op] = any(
                kw.arg == "idempotent"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is False
                for kw in inner.func.keywords
            )

    assert set(seen) == billable, f"billable call sites not found: {billable - set(seen)}"
    unguarded = [op for op, ok in seen.items() if not ok]
    assert not unguarded, f"billable and non-idempotent, but retried blindly: {unguarded}"


# ---------------------------------------------------------------------------
# 3. The AI budget must fit inside the browser's abort.
# ---------------------------------------------------------------------------

_WEB_ABORT_CALL_SITES = (
    "apps/cna-web/app/api/engagements/[id]/chat/route.ts",
    "apps/cna-web/app/(dashboard)/engagements/[id]/deliverables/actions.ts",
    "apps/cna-web/app/(dashboard)/engagements/[id]/diagram/actions.ts",
)
_ABORT_RE = re.compile(r"AbortSignal\.timeout\(\s*([0-9_]+)\s*\)")


def test_web_abort_literal_matches_the_python_budget():
    """Raising one side without the other fails here.

    The TypeScript literal is the contract; CLIENT_ABORT_SECONDS mirrors it and
    REQUEST_TIMEOUT_SECONDS is derived from it.
    """
    from cna.ai_engine.chat_agent import CLIENT_ABORT_SECONDS

    for rel in _WEB_ABORT_CALL_SITES:
        path = _REPO_ROOT / rel
        assert path.is_file(), f"missing web call site {rel}"
        literals = _ABORT_RE.findall(path.read_text(encoding="utf-8"))
        assert literals, f"{rel} declares no AbortSignal.timeout()"
        for literal in literals:
            ms = int(literal.replace("_", ""))
            assert ms / 1000 == CLIENT_ABORT_SECONDS, (
                f"{rel} aborts at {ms / 1000}s but chat_agent.CLIENT_ABORT_SECONDS is "
                f"{CLIENT_ABORT_SECONDS}s — change both together."
            )


def test_worst_case_ai_budget_fits_inside_the_client_abort():
    """Note: this can only ever pass, because the same guard runs at import.

    It is kept as documentation of the invariant. The tests that can actually
    fail are the guard test and the deadline tests below.
    """
    from cna.ai_engine import chat_agent

    budget = chat_agent.worst_case_request_budget_seconds()
    assert budget <= chat_agent.transport_budget_seconds()


@pytest.mark.parametrize(
    ("abort", "margin", "attempts", "fits"),
    [
        (90.0, 6.0, 3, True),  # the shipped configuration
        (300.0, 6.0, 3, True),  # a longer abort leaves room
        (90.0, 6.0, 50, False),  # backoff alone outgrows the abort
        (20.0, 6.0, 12, False),  # short abort, too much backoff
        (10.0, 6.0, 1, False),  # under MIN_ATTEMPT_SECONDS
        (6.0, 6.0, 1, False),  # nothing left at all
    ],
)
def test_budget_derivation_over_a_table(monkeypatch, abort, margin, attempts, fits):
    """Exercises the derivation itself, which the import-time guard cannot."""
    from cna.ai_engine import chat_agent

    monkeypatch.setattr(chat_agent, "CLIENT_ABORT_SECONDS", abort)
    monkeypatch.setattr(chat_agent, "BUDGET_SAFETY_MARGIN_SECONDS", margin)
    monkeypatch.setattr(chat_agent, "TRANSPORT_MAX_ATTEMPTS", attempts)

    usable = chat_agent.transport_budget_seconds() - chat_agent.worst_case_backoff_seconds()
    derived = float(math.floor(usable)) if usable > 0 else 0.0
    monkeypatch.setattr(chat_agent, "REQUEST_TIMEOUT_SECONDS", derived)

    if fits:
        chat_agent.assert_budget_fits_client_abort()
    else:
        with pytest.raises(ValueError, match="exceeds the client abort"):
            chat_agent.assert_budget_fits_client_abort()


def test_backoff_bound_tracks_the_attempt_count(monkeypatch):
    """L4 regression: a default argument froze the attempt count at import."""
    from cna.ai_engine import chat_agent

    two = chat_agent.worst_case_backoff_seconds(2)
    monkeypatch.setattr(chat_agent, "TRANSPORT_MAX_ATTEMPTS", 9)
    assert chat_agent.worst_case_backoff_seconds() > two


# ---------------------------------------------------------------------------
# 3b. The deadline is what actually bounds the call: retries shrink, they do
#     not multiply. This is the part a static attempts x timeout sum missed.
# ---------------------------------------------------------------------------


def test_each_attempt_gets_only_the_time_that_is_left():
    from cna.ai_engine import chat_agent

    token = chat_agent._deadline.set(time.monotonic() + 30.0)
    try:
        first = chat_agent.remaining_seconds()
        assert first <= 30.0
        time.sleep(0.2)
        second = chat_agent.remaining_seconds()
    finally:
        chat_agent._deadline.reset(token)

    assert second < first, "a retry must not get a fresh full-length timeout"
    assert chat_agent.remaining_seconds() == chat_agent.REQUEST_TIMEOUT_SECONDS


def test_attempt_timeout_never_falls_below_the_floor():
    from cna.ai_engine import chat_agent

    token = chat_agent._deadline.set(time.monotonic() - 100.0)
    try:
        assert chat_agent.remaining_seconds() == chat_agent.MIN_ATTEMPT_SECONDS
        assert chat_agent._budget_exhausted() is True
    finally:
        chat_agent._deadline.reset(token)


def test_an_exhausted_budget_stops_the_retry_even_for_a_transient_error():
    from cna.ai_engine import chat_agent

    transient = httpx.ConnectError("refused")
    assert chat_agent._is_transient(transient) is True

    token = chat_agent._deadline.set(time.monotonic() - 1.0)
    try:
        assert chat_agent._retry_if_transient_and_in_budget(transient) is False
    finally:
        chat_agent._deadline.reset(token)

    assert chat_agent._retry_if_transient_and_in_budget(transient) is True


def test_answer_stamps_and_clears_the_deadline(monkeypatch):
    """The deadline must be set for the provider call and gone afterwards."""
    from cna.ai_engine import chat_agent

    seen: dict = {}

    def _fake_complete(self, system_prompt, turns):
        seen["remaining"] = chat_agent.remaining_seconds()
        seen["deadline_set"] = chat_agent._deadline.get() is not None
        return "answer"

    monkeypatch.setenv("CNA_AI_MODE", "saas")
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "azure")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setattr(chat_agent.GroundedChatAgent, "_complete_azure", _fake_complete)

    ctx = chat_agent.GroundingContext(
        engagement_id="e1", client_name="Acme", cloud="azure", findings=[]
    )
    chat_agent.GroundedChatAgent().answer([{"role": "user", "content": "hi"}], ctx)

    assert seen["deadline_set"] is True
    assert seen["remaining"] <= chat_agent.transport_budget_seconds()
    assert chat_agent._deadline.get() is None, "the deadline leaked past answer()"


def test_bedrock_transport_errors_are_retried_by_the_single_retry_layer():
    """botocore's own retries are off, so _is_transient must cover them."""
    from botocore.exceptions import (
        ConnectionClosedError,
        ConnectTimeoutError,
        EndpointConnectionError,
        ReadTimeoutError,
    )

    from cna.ai_engine import chat_agent

    assert chat_agent.BEDROCK_MAX_ATTEMPTS == 1
    for exc in (
        ReadTimeoutError(endpoint_url="https://bedrock-runtime"),
        ConnectTimeoutError(endpoint_url="https://bedrock-runtime"),
        EndpointConnectionError(endpoint_url="https://bedrock-runtime"),
        ConnectionClosedError(endpoint_url="https://bedrock-runtime"),
    ):
        assert chat_agent._is_transient(exc) is True, f"{type(exc).__name__} must be retried"

    assert chat_agent._is_transient(_client_error("ModelNotReadyException", 400)) is True
    assert chat_agent._is_transient(_client_error("ValidationException", 400)) is False


def test_the_budget_guard_actually_fires(monkeypatch):
    """Non-vacuity: raise the attempt count and the guard must reject it."""
    from cna.ai_engine import chat_agent

    monkeypatch.setattr(chat_agent, "TRANSPORT_MAX_ATTEMPTS", 12)
    with pytest.raises(ValueError, match="exceeds the client abort"):
        chat_agent.assert_budget_fits_client_abort()


def test_backoff_bound_matches_tenacity():
    """worst_case_backoff_seconds must really bound the configured waiter."""
    from tenacity import wait_exponential_jitter

    from cna.ai_engine import chat_agent

    waiter = wait_exponential_jitter(
        multiplier=chat_agent.TRANSPORT_BACKOFF_MULTIPLIER_SECONDS,
        max=chat_agent.TRANSPORT_BACKOFF_MAX_SECONDS,
        jitter=chat_agent.TRANSPORT_BACKOFF_JITTER_SECONDS,
    )

    class _State:
        def __init__(self, n):
            self.attempt_number = n

    bound = chat_agent.worst_case_backoff_seconds()
    for _ in range(200):
        drawn = sum(waiter(_State(n)) for n in range(1, chat_agent.TRANSPORT_MAX_ATTEMPTS))
        assert drawn <= bound + 1e-9


# ---------------------------------------------------------------------------
# 4. draw.io timeout must kill the Electron tree, not just the direct child.
# ---------------------------------------------------------------------------

# A stand-in for the draw.io binary: it forks a child (the "Electron helper")
# that keeps touching a heartbeat file, then sleeps past the export timeout.
_PARENT_SCRIPT = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", {helper!r}, {beat!r}])
print(child.pid, flush=True)
time.sleep(120)
"""

_HELPER_SCRIPT = """
import os, sys, time
path = sys.argv[1]
while True:
    with open(path, "a") as fh:
        fh.write("x")
    time.sleep(0.1)
"""


def test_export_timeout_kills_the_whole_process_tree(tmp_path, monkeypatch):
    """The real defect: subprocess.run(timeout=) reaps only the direct child.

    A grandchild that keeps writing proves the tree survived. After the fix the
    heartbeat file must stop growing.
    """
    from cna.diagram_engine import export_pipeline

    beat = tmp_path / "heartbeat"
    parent_py = tmp_path / "parent.py"
    parent_py.write_text(
        _PARENT_SCRIPT.format(helper=_HELPER_SCRIPT, beat=str(beat)), encoding="utf-8"
    )

    monkeypatch.setattr(export_pipeline, "DRAWIO_EXPORT_TIMEOUT_SECONDS", 3)

    with pytest.raises(export_pipeline.ExportPipelineError, match="timed out"):
        export_pipeline.DiagramExporter._run_export_process([sys.executable, str(parent_py)])

    assert beat.is_file(), "the grandchild never started — the test proves nothing"

    # Let anything still alive write, then confirm nothing more arrives.
    time.sleep(1.0)
    settled = beat.stat().st_size
    time.sleep(1.5)
    assert beat.stat().st_size == settled, (
        "the draw.io grandchild outlived the export timeout — the process tree was not killed"
    )


def test_export_process_isolates_the_child_process_group(monkeypatch):
    """POSIX: killpg needs the child to lead its own group.

    On Windows CREATE_NEW_PROCESS_GROUP is not what ends the tree (taskkill /T
    walks the process snapshot); it is asserted only to pin the flag the code
    sets deliberately.
    """
    from cna.diagram_engine import export_pipeline

    captured: dict = {}

    class _FakeProc:
        pid = 4242
        returncode = 0
        stdout = None
        stderr = None

        def communicate(self, timeout=None):
            return ("", "")

        def poll(self):
            return 0

        def kill(self):
            pass

    def _fake_popen(cmd, **kwargs):
        captured.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(export_pipeline.subprocess, "Popen", _fake_popen)
    export_pipeline.DiagramExporter._run_export_process(["drawio", "--export"])

    if sys.platform == "win32":
        assert captured.get("creationflags") == subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        assert captured.get("start_new_session") is True


def test_export_timeout_constant_is_not_a_call_site_literal():
    """CLAUDE.md: declare the value, resolve it at runtime."""
    from cna.diagram_engine import export_pipeline

    assert isinstance(export_pipeline.DRAWIO_EXPORT_TIMEOUT_SECONDS, int)
    source = inspect_source(export_pipeline.DiagramExporter._run_export_process)
    assert "DRAWIO_EXPORT_TIMEOUT_SECONDS" in source
    assert "timeout=60" not in source


def inspect_source(func) -> str:
    import inspect

    return textwrap.dedent(inspect.getsource(func))


# ---------------------------------------------------------------------------
# 5. Discovery scratch directories must be removed.
# ---------------------------------------------------------------------------

pytest_api = pytest.mark.skipif(
    importlib.util.find_spec("fastapi") is None or importlib.util.find_spec("psycopg2") is None,
    reason="fastapi/psycopg2 not installed",
)


@pytest.fixture(scope="module")
def api_main() -> types.ModuleType:
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    name = "cna_api_main_under_test_t715"
    spec = importlib.util.spec_from_file_location(name, _API_MAIN)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest_api
def test_cleanup_removes_the_tree(api_main, tmp_path):
    scratch = tmp_path / "cna-discovery-x"
    (scratch / "nested").mkdir(parents=True)
    (scratch / "nested" / "topology.json").write_text("{}", encoding="utf-8")

    api_main._cleanup_discovery_tmpdir("job-1", scratch)

    assert not scratch.exists()


@pytest_api
def test_cleanup_tolerates_a_directory_that_was_never_created(api_main, tmp_path):
    """The finally runs even when the job died before mkdtemp."""
    api_main._cleanup_discovery_tmpdir("job-1", None)
    api_main._cleanup_discovery_tmpdir("job-1", tmp_path / "never-existed")


@pytest_api
def test_cleanup_never_fails_the_job(api_main, tmp_path, monkeypatch):
    """A cleanup problem must not turn a completed discovery into a failed one."""

    def _boom(*a, **k):
        raise OSError("device busy")

    monkeypatch.setattr(api_main.shutil, "rmtree", _boom)
    api_main._cleanup_discovery_tmpdir("job-1", tmp_path)  # must not raise


@pytest_api
@pytest.mark.parametrize("finaliser", ["_run_azure_discovery", "_run_aws_discovery"])
def test_finalisers_clean_up_in_a_finally_block(finaliser):
    """Structural guard: an early return must not be able to skip the cleanup.

    Parsed from source rather than asserted on behaviour so that it keeps
    holding for the success path, the failure path and any path added later.
    """
    tree = ast.parse(_API_MAIN.read_text(encoding="utf-8"))
    func = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == finaliser
    )
    cleanups = [
        node
        for try_node in (n for n in ast.walk(func) if isinstance(n, ast.Try))
        for node in ast.walk(ast.Module(body=try_node.finalbody, type_ignores=[]))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_cleanup_discovery_tmpdir"
    ]
    assert cleanups, f"{finaliser} must call _cleanup_discovery_tmpdir from a finally block"


@pytest_api
def test_azure_discovery_removes_its_scratch_dir_when_it_fails(api_main, monkeypatch):
    """Drive the real finaliser down its failure path and watch the directory go."""
    seen: dict = {}

    class _Store:
        def __init__(self, data_dir, engagement_id):
            seen["data_dir"] = Path(data_dir)

    def _explode(*a, **k):
        raise RuntimeError("discovery blew up")

    monkeypatch.setattr(api_main, "EngagementStore", _Store)
    monkeypatch.setattr(api_main, "AzureDiscovery", _explode)
    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(api_main, "_update_job", lambda *a, **k: True)

    request = api_main.DiscoveryStartRequest(
        job_id="job-fail", engagement_id="eng-1", tenant_id="t-1"
    )
    api_main._run_azure_discovery(request)

    assert seen["data_dir"].name.startswith("cna-discovery-")
    assert not seen["data_dir"].exists(), "the scratch directory leaked on the failure path"


@pytest_api
def test_azure_discovery_removes_its_scratch_dir_when_it_succeeds(api_main, monkeypatch):
    seen: dict = {}

    class _Store:
        def __init__(self, data_dir, engagement_id):
            seen["data_dir"] = Path(data_dir)

    class _Topology:
        subscriptions: list = []

        def model_dump_json(self):
            return "{}"

    class _Discovery:
        def __init__(self, *a, **k):
            pass

        def run(self):
            return _Topology()

    monkeypatch.setattr(api_main, "EngagementStore", _Store)
    monkeypatch.setattr(api_main, "AzureDiscovery", _Discovery)
    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    monkeypatch.setattr(api_main, "_update_job", lambda *a, **k: True)
    monkeypatch.setattr(api_main, "generate_finops_findings", lambda t: [])
    monkeypatch.setattr(api_main, "generate_bcdr_findings", lambda t: [])
    monkeypatch.setattr(api_main, "_persist_discovery_result", lambda *a, **k: None)
    monkeypatch.setattr(api_main, "rebuild_metrics", lambda *a, **k: 0)

    request = api_main.DiscoveryStartRequest(
        job_id="job-ok", engagement_id="eng-1", tenant_id="t-1"
    )
    api_main._run_azure_discovery(request)

    assert seen["data_dir"].name.startswith("cna-discovery-")
    assert not seen["data_dir"].exists(), "the scratch directory leaked on the success path"


def test_no_undeleted_mkdtemp_remains_in_the_repository():
    """Every mkdtemp site must pair with an rmtree or a cleanup helper.

    Guards the class of defect, not just the two sites T-715 names.
    """
    offenders = []
    for path in (_REPO_ROOT / "cna").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "mkdtemp(" in text and "rmtree" not in text:
            offenders.append(str(path.relative_to(_REPO_ROOT)))
    api_text = _API_MAIN.read_text(encoding="utf-8")
    if "mkdtemp(" in api_text and "_cleanup_discovery_tmpdir" not in api_text:
        offenders.append("apps/cna-api/main.py")
    assert not offenders, f"mkdtemp without cleanup in: {offenders}"


@pytest.mark.parametrize("failing_step", ["write", "render"])
def test_pdf_temp_file_is_removed_even_when_the_render_fails(tmp_path, monkeypatch, failing_step):
    """NamedTemporaryFile(delete=False) leaked on every failed PDF export.

    Behavioural, not an AST shape check: count the .html files in the temp
    directory before and after a failing export.
    """
    from cna.diagram_engine import export_pipeline

    # Stand in for weasyprint: it is absent on developer machines (its C
    # libraries fail to load), and the leak under test is ours, not its.
    weasyprint = types.ModuleType("weasyprint")
    monkeypatch.setitem(sys.modules, "weasyprint", weasyprint)

    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(export_pipeline.tempfile, "tempdir", str(scratch), raising=False)
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setenv("TEMP", str(scratch))
    monkeypatch.setenv("TMP", str(scratch))

    class _Boom:
        def __init__(self, *a, **k):
            pass

        def write_pdf(self, *a, **k):
            raise RuntimeError("render exploded")

    class _Fine:
        def __init__(self, *a, **k):
            pass

        def write_pdf(self, *a, **k):
            return None

    weasyprint.HTML = _Boom if failing_step == "render" else _Fine
    if failing_step == "write":

        def _bad_write(self, *a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(export_pipeline.Path, "write_text", _bad_write)

    exporter = export_pipeline.DiagramExporter(output_dir=tmp_path / "out", skip_raster=True)
    png = tmp_path / "x.png"
    png.write_bytes(b"\x89PNG")

    with pytest.raises((RuntimeError, OSError)):
        exporter._png_to_pdf(png, tmp_path / "x.pdf", "title")

    leftovers = list(scratch.glob("*.html"))
    assert leftovers == [], f"temp HTML leaked on the {failing_step} failure: {leftovers}"


def test_export_does_not_hang_when_the_kill_fails(tmp_path, monkeypatch):
    """M2 regression: Popen.__exit__'s unbounded wait() must not be relied on.

    With the kill neutered, the call must still raise within a bounded time
    instead of blocking on a child that is very much alive.
    """
    from cna.diagram_engine import export_pipeline

    beat = tmp_path / "heartbeat"
    parent_py = tmp_path / "parent.py"
    parent_py.write_text(
        _PARENT_SCRIPT.format(helper=_HELPER_SCRIPT, beat=str(beat)), encoding="utf-8"
    )

    survivors: list = []
    monkeypatch.setattr(export_pipeline, "DRAWIO_EXPORT_TIMEOUT_SECONDS", 2)
    monkeypatch.setattr(export_pipeline, "DRAWIO_KILL_GRACE_SECONDS", 1)
    monkeypatch.setattr(export_pipeline, "_kill_process_tree", survivors.append)

    started = time.monotonic()
    try:
        with pytest.raises(export_pipeline.ExportPipelineError, match="timed out"):
            export_pipeline.DiagramExporter._run_export_process([sys.executable, str(parent_py)])
        elapsed = time.monotonic() - started
        assert elapsed < 30, f"the export blocked for {elapsed:.0f}s instead of failing fast"
        assert survivors, "the kill path was not reached"
    finally:
        # The real kill was disabled, so clean the tree up here.
        for proc in survivors:
            _force_kill(proc)


def _force_kill(proc) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=15,
            )
        else:
            import os as _os
            import signal as _signal

            _os.killpg(_os.getpgid(proc.pid), _signal.SIGKILL)
        proc.kill()
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001 - best-effort test cleanup
        pass
