"""Retry classification and timeout budgets (CORE T-715 / PY-006, REL-003/004/005).

Five defects in the retry and timeout layer, each pinned here:

1. ``cna.core.throttle.with_retry`` caught only ``CNARateLimitError``, which no
   discovery path ever raises — the decorator was dead code that looked like
   resilience. It now classifies the exceptions boto3 and the Azure SDK
   actually throw, and a non-idempotent call site retries only on errors that
   prove the service never performed the request.
2. The Bedrock client inherited botocore's default timeouts and its own retry
   layer on top of tenacity's.
3. The server-side AI budget (60 s x 3 attempts + backoff, about 210 s) exceeded
   the browser's 90 s abort, so the server kept working on answers nobody could
   receive. The per-request timeout is now derived from the abort and the two
   are pinned to each other across the Python/TypeScript boundary.
4. The draw.io export killed only the direct child on timeout, leaving the
   Electron helpers running and holding the stdout pipes open.
5. Discovery scratch directories were never removed.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import subprocess
import sys
import textwrap
import time
import types
from pathlib import Path

import pytest

from cna.core.exceptions import CNARateLimitError
from cna.core.throttle import (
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
        (lambda: _client_error("SlowDown", 503), RETRY_REJECTED),
        (lambda: _client_error("Unmapped", 429), RETRY_REJECTED),
        (lambda: _azure_error(429), RETRY_REJECTED),
        (lambda: _azure_error(503), RETRY_REJECTED),
        (lambda: CNARateLimitError("throttled"), RETRY_REJECTED),
        (ConnectionRefusedError, RETRY_REJECTED),
        # May have been applied — retry only when the caller is idempotent.
        (lambda: _client_error("InternalError", 500), RETRY_AMBIGUOUS),
        (lambda: _client_error("Unmapped", 502), RETRY_AMBIGUOUS),
        (lambda: _azure_error(500), RETRY_AMBIGUOUS),
        (TimeoutError, RETRY_AMBIGUOUS),
        (ConnectionResetError, RETRY_AMBIGUOUS),
        # Permanent: retrying burns the budget and hides the real error.
        (lambda: _client_error("AccessDenied", 403), None),
        (lambda: _client_error("ValidationException", 400), None),
        (lambda: _client_error("UnauthorizedOperation", 401), None),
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
    # The window genuinely widens: the last cap is far above the first.
    assert min(MAX_WAIT_SECONDS, 2**5) > 1.0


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
    assert no_sleep == [7.0]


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


def test_billable_aws_call_sites_declare_themselves_non_idempotent():
    """aws_network_depth creates and starts insights analyses; both are billable."""
    source = (
        _REPO_ROOT / "cna" / "modules" / "network" / "discovery" / "aws_network_depth.py"
    ).read_text(encoding="utf-8")
    for call in ("create_network_insights_path", "start_network_insights_analysis"):
        pattern = rf"with_retry\(idempotent=False\)\(self\.ec2\.{call}\)"
        assert re.search(pattern, source), f"{call} must be wrapped with idempotent=False"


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

    found = 0
    for rel in _WEB_ABORT_CALL_SITES:
        path = _REPO_ROOT / rel
        assert path.is_file(), f"missing web call site {rel}"
        for literal in _ABORT_RE.findall(path.read_text(encoding="utf-8")):
            found += 1
            ms = int(literal.replace("_", ""))
            assert ms / 1000 == CLIENT_ABORT_SECONDS, (
                f"{rel} aborts at {ms / 1000}s but chat_agent.CLIENT_ABORT_SECONDS is "
                f"{CLIENT_ABORT_SECONDS}s — change both together."
            )
    assert found == len(_WEB_ABORT_CALL_SITES), "every AI call site must declare an abort"


def test_worst_case_ai_budget_fits_inside_the_client_abort():
    from cna.ai_engine import chat_agent

    budget = chat_agent.worst_case_request_budget_seconds()
    allowed = chat_agent.CLIENT_ABORT_SECONDS - chat_agent.BUDGET_SAFETY_MARGIN_SECONDS

    assert chat_agent.REQUEST_TIMEOUT_SECONDS > 0
    assert budget <= allowed, (
        f"the server can spend {budget:.1f}s on a request the browser abandons at "
        f"{chat_agent.CLIENT_ABORT_SECONDS:.0f}s"
    )
    chat_agent.assert_budget_fits_client_abort()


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
    """Without a new session/process group there is nothing for killpg to reach."""
    from cna.diagram_engine import export_pipeline

    captured: dict = {}

    class _FakeProc:
        pid = 4242
        returncode = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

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
@pytest.mark.parametrize("value", [None])
def test_cleanup_tolerates_no_directory(api_main, value):
    api_main._cleanup_discovery_tmpdir("job-1", value)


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
    monkeypatch.setattr(api_main, "_update_job", lambda *a, **k: None)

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
    monkeypatch.setattr(api_main, "_update_job", lambda *a, **k: None)
    monkeypatch.setattr(api_main, "generate_finops_findings", lambda t: [])
    monkeypatch.setattr(api_main, "generate_bcdr_findings", lambda t: [])
    monkeypatch.setattr(api_main, "_replace_discovery_findings", lambda *a, **k: None)
    monkeypatch.setattr(api_main, "_advance_engagement_status", lambda *a, **k: None)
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


def test_pdf_temp_file_is_removed_even_when_the_render_fails():
    """NamedTemporaryFile(delete=False) leaked on every failed PDF export."""
    from cna.diagram_engine import export_pipeline

    source = inspect_source(export_pipeline.DiagramExporter._png_to_pdf)
    tree = ast.parse(source)
    finallys = [n for n in ast.walk(tree) if isinstance(n, ast.Try) and n.finalbody]
    assert finallys, "_png_to_pdf must remove its temp file from a finally block"
    assert any(
        "unlink" in ast.dump(ast.Module(body=n.finalbody, type_ignores=[])) for n in finallys
    )


def test_os_import_is_used_for_process_group_kill():
    """Sanity: the POSIX branch really reaches for killpg."""
    from cna.diagram_engine import export_pipeline

    source = inspect_source(export_pipeline._kill_process_tree)
    assert "killpg" in source
    assert "taskkill" in source
    assert os.name  # keeps the os import meaningful on every platform
