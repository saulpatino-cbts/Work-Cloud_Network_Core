"""FastAPI ``TestClient`` tests for the ``apps/cna-api`` error paths (Requirement 2).

This is the integration-level companion to the ``cna.api_status`` /
``cna.api_errors`` unit tests. Where those pin the pure mapping and sanitizer in
isolation, these drive the real FastAPI app end to end and assert the behaviour a
caller actually observes:

  * **2.1 — ``/intake`` honesty.** ``POST /intake`` returns an honest ``501``
    (not a fabricated ``200``); the response body carries no fake success flag.
  * **2.2 / 2.4 — outcome→status class.** Error paths return the matching
    4xx/5xx class and never a ``200``; validation failures are 4xx.
  * **2.3 — downstream SDK sanitization.** When a downstream SDK raises, the
    client response excludes the raw exception text and returns only the
    generic, category-level message from :mod:`cna.api_errors`.

**Importing the app.** ``apps/cna-api`` has a hyphen, so ``apps.cna-api.main`` is
not a valid dotted import. The app is loaded from its file path with
``importlib`` (see ``_load_api_module``), mirroring how the container launches it
by file/module path rather than as an installed package.

**Environment.** The API module imports ``fastapi`` and ``psycopg2`` at import
time, and ``TestClient`` needs ``httpx``/``starlette``. When any of those are not
installed in the current interpreter (e.g. a minimal ``cna``-only checkout), the
whole module is skipped with a clear reason — the tests are still collected and
run in the full dev environment / CI (workflow 300), which installs the API
dependencies. Nothing here mocks the framework itself; only the downstream SDKs
(``azure.identity`` / ``boto3``) are replaced so the sanitizer's real catch sites
execute.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_DIR = _REPO_ROOT / "apps" / "cna-api"
_API_MAIN = _API_DIR / "main.py"

# The raw downstream-SDK detail a handler must never leak to the client. Mirrors
# the shape of real boto3 / azure exception text (endpoints, ARNs, secrets).
_RAW_DETAIL = (
    "AuthorizationFailed: client 'sp-1234' does not have permission at scope "
    "/subscriptions/00000000-0000-0000-0000-000000000000; endpoint "
    "https://login.microsoftonline.com/deadbeef arn:aws:iam::123456789012:role/x"
)
_RAW_FRAGMENTS = (
    "AuthorizationFailed",
    "sp-1234",
    "login.microsoftonline.com",
    "arn:aws:iam",
    "00000000-0000-0000-0000-000000000000",
)


def _load_api_module() -> types.ModuleType:
    """Load ``apps/cna-api/main.py`` as a module despite the hyphenated path.

    The hyphen makes ``apps.cna-api.main`` un-importable via ``import``. We load
    the file directly under a synthetic, import-safe name. ``main.py`` itself
    prepends its own directory to ``sys.path`` so its ``routers.*`` imports
    resolve, so no extra path wiring is needed here — but we ensure the repo
    root is importable first so the top-level ``from cna...`` imports resolve
    when the package is not installed.
    """
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    module_name = "cna_api_main_under_test"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, _API_MAIN)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


# Skip the whole module cleanly when the API's runtime deps are absent, so the
# suite stays green on a minimal checkout while still running in CI. The reason
# names the missing piece so an environment gap is never mistaken for a bug.
def _import_or_skip_reason() -> str | None:
    for dep in ("fastapi", "httpx", "starlette", "pydantic"):
        if importlib.util.find_spec(dep) is None:
            return f"{dep} not installed in this environment"
    if importlib.util.find_spec("psycopg2") is None:
        return "psycopg2 not installed in this environment"
    if not _API_MAIN.exists():
        return f"{_API_MAIN} not found"
    return None


_SKIP_REASON = _import_or_skip_reason()
pytestmark = pytest.mark.skipif(
    _SKIP_REASON is not None,
    reason=f"cna-api TestClient tests require the API deps: {_SKIP_REASON}",
)


@pytest.fixture(scope="module")
def api_main() -> types.ModuleType:
    """The loaded ``apps/cna-api/main`` module under test."""
    return _load_api_module()


@pytest.fixture
def client(api_main: types.ModuleType):
    """A FastAPI ``TestClient`` bound to the real app.

    ``raise_server_exceptions=False`` lets a handler's 5xx flow back as a
    response (as a real client would see it) instead of re-raising in the test,
    which is what the error-path assertions need to inspect.
    """
    from fastapi.testclient import TestClient

    return TestClient(api_main.app, raise_server_exceptions=False)


# ── 2.1 — /intake returns an honest 501, never a fabricated 200 ───────────────


def test_intake_returns_honest_501_not_200(client):
    """2.1: /intake reports the real result — a 501, not a fake success."""
    resp = client.post("/intake", json={"anything": "here"})
    assert resp.status_code == 501
    assert resp.status_code != 200
    body = resp.json()
    # An honest not-implemented response carries the error detail and no
    # fabricated success signal.
    assert "detail" in body
    assert body.get("ok") is not True
    assert body["detail"]  # non-empty explanation


def test_intake_501_is_server_error_class(client, api_main):
    """2.2/2.4: the /intake status flows through the single outcome mapping."""
    from cna.api_status import Outcome, OutcomeClass, status_class_of, status_for

    resp = client.post("/intake", json={})
    assert resp.status_code == status_for(Outcome.NOT_IMPLEMENTED)
    assert status_class_of(resp.status_code) is OutcomeClass.SERVER_ERROR


# ── 2.2 / 2.4 — error paths map to the correct non-2xx class ──────────────────


def test_health_success_is_2xx(client):
    """2.4: a successful request returns a 2xx status."""
    resp = client.get("/health")
    assert 200 <= resp.status_code < 300
    assert resp.json()["status"] == "ok"


def test_publish_missing_database_url_is_503_not_200(client, api_main, monkeypatch):
    """2.2: an unconfigured dependency is a 5xx (503), never a fake 200."""
    from cna.api_status import Outcome, status_for

    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    resp = client.post("/publish", json={"engagement_id": "e-1"})
    assert resp.status_code == status_for(Outcome.NOT_CONFIGURED)
    assert resp.status_code == 503
    assert resp.status_code != 200


def test_publish_on_aws_without_a_bucket_is_503_naming_the_variable(client, api_main, monkeypatch):
    """2.2: an AWS appliance whose portal bucket is unset is a 503, not a 500.

    The check is configuration-only and runs before any database or cloud call
    (board CORE #70), so nothing is contacted here.
    """
    from cna.api_status import Outcome, status_for

    monkeypatch.setattr(api_main, "DATABASE_URL", "postgresql://unused/db", raising=False)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    monkeypatch.setenv("CNA_STORAGE_BUCKET", "")
    resp = client.post("/publish", json={"engagement_id": "e1"})
    assert resp.status_code == status_for(Outcome.NOT_CONFIGURED)
    assert "CNA_STORAGE_BUCKET" in resp.json()["detail"]


def test_publish_rejects_an_engagement_id_that_escapes_its_portal_scope(
    client, api_main, monkeypatch
):
    """2.2: a traversal-shaped engagement id is a 4xx client fault, not a 5xx."""
    monkeypatch.setattr(api_main, "DATABASE_URL", "postgresql://unused/db", raising=False)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    monkeypatch.setenv("CNA_STORAGE_BUCKET", "cna-dev-use1-artifacts")
    resp = client.post("/publish", json={"engagement_id": "../other"})
    assert 400 <= resp.status_code < 500


def test_discovery_start_invalid_request_is_4xx(client):
    """2.2: a client-fault request (missing tenant_id) maps to a 4xx class."""
    resp = client.post(
        "/discovery/start",
        json={"job_id": "j-1", "engagement_id": "e-1", "platform": "AZURE"},
    )
    assert 400 <= resp.status_code < 500
    assert resp.status_code != 200


def test_discovery_start_aws_missing_role_is_4xx(client):
    """2.2: AWS discovery without a role ARN is a client error, not a 200."""
    resp = client.post(
        "/discovery/start",
        json={"job_id": "j-1", "engagement_id": "e-1", "platform": "AWS"},
    )
    assert 400 <= resp.status_code < 500
    assert resp.status_code != 200


def test_get_job_status_unconfigured_is_503(client, api_main, monkeypatch):
    """2.2: reading a job without a DB configured is a 5xx (503)."""
    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    resp = client.get("/discovery/jobs/does-not-exist")
    assert resp.status_code == 503
    assert resp.status_code != 200


# ── 2.3 — downstream SDK errors are sanitized in the client response ──────────


def _install_fake_azure_sdk(monkeypatch, raw_detail: str) -> None:
    """Replace the Azure SDK modules the handler imports so a call raises.

    ``/discovery/test-connection`` lazily imports ``ClientSecretCredential``
    from ``azure.identity`` and ``SubscriptionClient`` from
    ``azure.mgmt.subscription`` *inside* the handler. We fake both so the
    credential constructs cleanly and listing subscriptions raises a real,
    ``azure``-rooted exception through the handler's genuine catch site — which
    is what exercises the sanitizer's Azure classification (not the generic
    fallback).
    """

    class _FakeAzureError(Exception):
        # The sanitizer classifies by the exception type's ``__module__`` root.
        __module__ = "azure.core.exceptions"

    # azure (package) → azure.identity, azure.mgmt → azure.mgmt.subscription
    fake_azure = types.ModuleType("azure")
    fake_azure.__path__ = []  # type: ignore[attr-defined]  # mark as a package

    fake_identity = types.ModuleType("azure.identity")

    class _FakeCredential:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

    fake_identity.ClientSecretCredential = _FakeCredential  # type: ignore[attr-defined]

    fake_mgmt = types.ModuleType("azure.mgmt")
    fake_mgmt.__path__ = []  # type: ignore[attr-defined]
    fake_subscription = types.ModuleType("azure.mgmt.subscription")

    class _FakeSubscriptionClient:
        def __init__(self, *_args, **_kwargs) -> None:
            raise _FakeAzureError(raw_detail)

    fake_subscription.SubscriptionClient = _FakeSubscriptionClient  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "azure", fake_azure)
    monkeypatch.setitem(sys.modules, "azure.identity", fake_identity)
    monkeypatch.setitem(sys.modules, "azure.mgmt", fake_mgmt)
    monkeypatch.setitem(sys.modules, "azure.mgmt.subscription", fake_subscription)


def test_test_connection_sanitizes_downstream_azure_error(client, monkeypatch):
    """2.3: a raw Azure SDK exception never reaches the client response."""
    _install_fake_azure_sdk(monkeypatch, _RAW_DETAIL)
    resp = client.post(
        "/discovery/test-connection",
        json={
            "tenant_id": "tenant-abc",
            "sp_client_id": "sp-1234",
            "sp_client_secret": "shh-secret",
        },
    )
    # A downstream failure is a 5xx, never a fabricated 200.
    assert resp.status_code >= 500
    assert resp.status_code != 200
    detail = resp.json()["detail"]
    # The generic, category-level message is returned — no raw SDK text leaks.
    assert "Azure" in detail
    for fragment in _RAW_FRAGMENTS:
        assert fragment not in detail
    assert _RAW_DETAIL not in detail
    # The server-side context (tenant id) is never surfaced to the client.
    assert "tenant-abc" not in detail


def test_test_connection_aws_sanitizes_downstream_error(client, monkeypatch):
    """2.3: a raw AWS (boto3) SDK exception is sanitized before the client sees it."""
    fake_boto3 = types.ModuleType("boto3")

    class _FakeBotoError(Exception):
        __module__ = "botocore.exceptions"

    def _session(*_args, **_kwargs):
        raise _FakeBotoError(_RAW_DETAIL)

    fake_boto3.Session = _session  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    resp = client.post(
        "/discovery/test-connection-aws",
        json={
            "role_arn": "arn:aws:iam::123456789012:role/x",
            "access_key_id": "AKIAEXAMPLE",
            "secret_access_key": "shh-secret",
        },
    )
    assert resp.status_code >= 500
    assert resp.status_code != 200
    detail = resp.json()["detail"]
    assert "AWS" in detail
    for fragment in _RAW_FRAGMENTS:
        assert fragment not in detail
    assert _RAW_DETAIL not in detail


# ── CORE #193 — the API enforces the AWS credential mode, never the client ───


# Non-credential stand-in for the access-key half of a key-mode request.
_FAKE_KEY_MATERIAL = "placeholder-not-real"
# An ExternalId in the shape the web tier generates; low-entropy on purpose.
_APPLIANCE_EXTERNAL_ID = "cna-clengagement01-" + "0" * 32
# The account the fake task role belongs to — never a client account.
_APPLIANCE_ACCOUNT = "999999999999"
_CLIENT_ROLE = "arn:aws:iam::123456789012:role/x"
# Client trust-policy shapes the fake STS models (see `_install_recording_boto3`).
_TRUST_STRICT = "strict"
_TRUST_WILDCARD = "wildcard"
_TRUST_NONE = "none"
_TRUST_PREFIX_WILDCARD = "prefix-wildcard"  # StringLike "cna-c*": every cuid engagement
_TRUST_SESSION_NAME_ONLY = "session-name-only"  # sts:RoleSessionName only, no ExternalId


def _install_recording_boto3(
    monkeypatch, *, trust: str = _TRUST_STRICT
) -> list[tuple[tuple, dict]]:
    """A fake ``boto3`` whose ``Session`` records its arguments and succeeds.

    Its STS models a client trust policy: strict (StringEquals on
    :data:`_APPLIANCE_EXTERNAL_ID`), wildcard (any ExternalId), none,
    prefix-wildcard (StringLike "cna-c*") or session-name-only (no ExternalId
    condition; RoleSessionName limited to CNA's real session names).
    """
    import botocore.exceptions

    # Cache the real discovery module first: imported for the first time while
    # the fake is installed, it would keep the fake boto3 for later tests.
    import cna.modules.network.discovery.aws_discovery  # noqa: F401
    from cna.core.auth import AWS_DISCOVERY_SESSION_NAME, AWS_TEST_CONNECTION_SESSION_NAME

    calls: list[tuple[tuple, dict]] = []
    fake_boto3 = types.ModuleType("boto3")

    class _Sts:
        def get_caller_identity(self):
            return {
                "Account": _APPLIANCE_ACCOUNT,
                "Arn": f"arn:aws:sts::{_APPLIANCE_ACCOUNT}:assumed-role/t/x",
            }

        def assume_role(self, **kwargs):
            calls.append((("assume_role",), kwargs))
            given = kwargs.get("ExternalId")
            allowed = {
                _TRUST_STRICT: given == _APPLIANCE_EXTERNAL_ID,
                _TRUST_WILDCARD: given is not None,
                _TRUST_NONE: True,
                _TRUST_PREFIX_WILDCARD: given is not None and given.startswith("cna-c"),
                _TRUST_SESSION_NAME_ONLY: kwargs["RoleSessionName"]
                in {AWS_DISCOVERY_SESSION_NAME, AWS_TEST_CONNECTION_SESSION_NAME},
            }[trust]
            if not allowed:
                raise botocore.exceptions.ClientError(
                    {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "AssumeRole"
                )
            return {"AssumedRoleUser": {"Arn": "arn:aws:sts::123456789012:assumed-role/r/s"}}

    class _Session:
        def __init__(self, *args, **kwargs):
            calls.append((args, kwargs))

        def client(self, _name):
            return _Sts()

    fake_boto3.Session = _Session  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    return calls


def _appliance_test(client, role_arn: str = _CLIENT_ROLE, external_id=_APPLIANCE_EXTERNAL_ID):
    return client.post(
        "/discovery/test-connection-aws",
        json={"role_arn": role_arn, "external_id": external_id, "auth_mode": "APPLIANCE_IDENTITY"},
    )


def test_test_connection_aws_appliance_identity_refused_off_aws(client, monkeypatch):
    calls = _install_recording_boto3(monkeypatch)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "azure")
    resp = _appliance_test(client)
    assert 400 <= resp.status_code < 500
    assert calls == []


def test_test_connection_aws_ambient_mode_is_never_accepted(client, monkeypatch):
    calls = _install_recording_boto3(monkeypatch)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = client.post(
        "/discovery/test-connection-aws",
        json={"role_arn": _CLIENT_ROLE, "external_id": "ext-value", "auth_mode": "AMBIENT"},
    )
    assert 400 <= resp.status_code < 500
    assert calls == []


def test_test_connection_aws_appliance_identity_uses_default_chain(client, monkeypatch):
    calls = _install_recording_boto3(monkeypatch)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = _appliance_test(client)
    assert resp.status_code == 200
    assert calls[0] == ((), {})  # boto3.Session() — no static key
    assumes = [kwargs for args, kwargs in calls if args == ("assume_role",)]
    # Review F2/R2: both probes run first and are refused — no ExternalId,
    # then a well-formed wrong one — and only then the real assumption.
    assert "ExternalId" not in assumes[0]
    assert assumes[1]["ExternalId"] not in (None, _APPLIANCE_EXTERNAL_ID)
    assert assumes[1]["ExternalId"].startswith("cna-clengagement01-")
    assert assumes[2]["ExternalId"] == _APPLIANCE_EXTERNAL_ID
    # PR #307 review: the probes differ from the real call only in the ExternalId.
    for probe in assumes[:2]:
        assert {k: v for k, v in probe.items() if k != "ExternalId"} == {
            k: v for k, v in assumes[2].items() if k != "ExternalId"
        }


def test_test_connection_aws_appliance_identity_refuses_a_user_chosen_external_id(
    client, monkeypatch
):
    """Review F1: only an appliance-generated ExternalId is accepted in this mode."""
    calls = _install_recording_boto3(monkeypatch)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = _appliance_test(client, external_id="client-chosen-value")
    assert resp.status_code == 422
    assert "client-chosen-value" not in resp.text
    assert calls == []


@pytest.mark.parametrize(
    "role_arn",
    [
        "arn:aws:iam::123456789012:role/*",
        "arn:aws:iam::*:role/x",
        "arn:aws-iso:iam::123456789012:role/x",
        "arn:aws:iam::123456789012:user/x",
    ],
)
def test_test_connection_aws_refuses_a_malformed_role_arn(client, monkeypatch, role_arn):
    """Review F6: the strict shared validator runs before any session exists."""
    calls = _install_recording_boto3(monkeypatch)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = _appliance_test(client, role_arn=role_arn)
    assert resp.status_code == 422
    assert calls == []


def test_test_connection_aws_refuses_a_role_without_the_external_id_condition(client, monkeypatch):
    """Review F2: assumable WITHOUT the ExternalId means the trust is unsafe — 409."""
    calls = _install_recording_boto3(monkeypatch, trust=_TRUST_NONE)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = _appliance_test(client)
    assert resp.status_code == 409
    assert "sts:ExternalId" in resp.json()["detail"]
    assumes = [kwargs for args, kwargs in calls if args == ("assume_role",)]
    assert len(assumes) == 1 and "ExternalId" not in assumes[0]


def test_test_connection_aws_refuses_a_role_accepting_any_external_id(client, monkeypatch):
    """Review R2: a StringLike "*" trust passes the no-ID probe; the wrong-ID one catches it."""
    calls = _install_recording_boto3(monkeypatch, trust=_TRUST_WILDCARD)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = _appliance_test(client)
    assert resp.status_code == 409
    assert "wildcard" in resp.json()["detail"]
    assumes = [kwargs for args, kwargs in calls if args == ("assume_role",)]
    assert len(assumes) == 2
    assert _APPLIANCE_EXTERNAL_ID not in [a.get("ExternalId") for a in assumes]


def test_test_connection_aws_refuses_a_role_accepting_a_cuid_wide_prefix(client, monkeypatch):
    """PR #307 review: StringLike "cna-c*" accepts every engagement's ExternalId."""
    calls = _install_recording_boto3(monkeypatch, trust=_TRUST_PREFIX_WILDCARD)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = _appliance_test(client)
    assert resp.status_code == 409
    assert "wildcard" in resp.json()["detail"]
    assumes = [kwargs for args, kwargs in calls if args == ("assume_role",)]
    assert len(assumes) == 2
    assert _APPLIANCE_EXTERNAL_ID not in [a.get("ExternalId") for a in assumes]


def test_test_connection_aws_refuses_a_session_name_only_trust(client, monkeypatch):
    """PR #307 review: a RoleSessionName restriction is not ExternalId enforcement."""
    calls = _install_recording_boto3(monkeypatch, trust=_TRUST_SESSION_NAME_ONLY)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = _appliance_test(client)
    assert resp.status_code == 409
    assert "sts:ExternalId" in resp.json()["detail"]
    assumes = [kwargs for args, kwargs in calls if args == ("assume_role",)]
    assert len(assumes) == 1 and "ExternalId" not in assumes[0]


def test_test_connection_aws_refuses_a_role_in_the_appliances_own_account(client, monkeypatch):
    calls = _install_recording_boto3(monkeypatch)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = _appliance_test(client, role_arn=f"arn:aws:iam::{_APPLIANCE_ACCOUNT}:role/x")
    assert resp.status_code == 409
    assert "own AWS account" in resp.json()["detail"]
    assert not [c for c in calls if c[0] == ("assume_role",)]


def test_test_connection_aws_key_with_appliance_identity_is_refused(client, monkeypatch):
    calls = _install_recording_boto3(monkeypatch)
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = client.post(
        "/discovery/test-connection-aws",
        json={
            "role_arn": _CLIENT_ROLE,
            "external_id": _APPLIANCE_EXTERNAL_ID,
            "auth_mode": "APPLIANCE_IDENTITY",
            "access_key_id": "AKIAEXAMPLE",
            "secret_access_key": "shh-secret",
        },
    )
    assert 400 <= resp.status_code < 500
    assert "shh-secret" not in resp.text
    assert calls == []


def test_discovery_start_aws_refuses_a_malformed_role_arn(client, api_main, monkeypatch):
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "aws")
    resp = client.post(
        "/discovery/start",
        json={
            "job_id": "j-1",
            "engagement_id": "e-1",
            "platform": "AWS",
            "aws_role_arn": "arn:aws:iam::123456789012:role/*",
            "aws_external_id": _APPLIANCE_EXTERNAL_ID,
            "aws_auth_mode": "APPLIANCE_IDENTITY",
        },
    )
    assert resp.status_code == 422
    # Review R3: says the stored row needs re-saving, and what to fix in it.
    detail = resp.json()["detail"]
    assert detail.startswith(api_main.STORED_AWS_CREDENTIAL_REFUSED_PREFIX)
    assert "Copy the role ARN from the IAM console" in detail


def test_discovery_start_names_the_fix_for_a_legacy_access_key_external_id(
    client, api_main, monkeypatch
):
    """Review R3: a key row saved before the strict ExternalId rule gets an actionable 422."""
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "azure")
    resp = client.post(
        "/discovery/start",
        json={
            "job_id": "j-1",
            "engagement_id": "e-1",
            "platform": "AWS",
            "aws_role_arn": _CLIENT_ROLE,
            "aws_external_id": "has a space",
            "aws_auth_mode": "ACCESS_KEY",
            "aws_access_key_id": "AKIAEXAMPLE",
            "aws_secret_access_key": _FAKE_KEY_MATERIAL,
        },
    )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail.startswith(api_main.STORED_AWS_CREDENTIAL_REFUSED_PREFIX)
    assert "External ID must be 2-1224 characters" in detail
    assert "has a space" not in detail
    assert _FAKE_KEY_MATERIAL not in resp.text


def _record_job_writes(api_main, monkeypatch) -> list[dict]:
    """Record a worker's job-row writes in order, as the fields each one sets.

    Progress goes through ``_update_job``; the terminal FAILED write goes through
    the owner-guarded ``_fail_job`` (CORE #164), recorded here with the fields it
    sets so a test reads the final write the same way either path took.
    """
    writes: list[dict] = []

    def _fail(_job_id: str, message: str, progress: list[str]) -> bool:
        writes.append(
            {"status": "FAILED", "errorMessage": message, "progressLog": json.dumps(progress)}
        )
        return True

    monkeypatch.setattr(api_main, "_update_job", lambda _job_id, **fields: writes.append(fields))
    monkeypatch.setattr(api_main, "_fail_job", _fail)
    return writes


@pytest.mark.parametrize("mode", ["ACCESS_KEY", "APPLIANCE_IDENTITY"])
def test_run_aws_discovery_always_states_the_credential_source(api_main, monkeypatch, mode):
    """Review F9: the API never relies on a DiscoveryOptions default for the source."""
    from cna.core.auth import AwsCredentialSource
    from cna.modules.network.discovery import aws_discovery

    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    captured: list = []

    class _Stop(Exception):
        pass

    def _capture(_store, options, progress_callback=None):
        captured.append(options)
        raise _Stop

    monkeypatch.setattr(aws_discovery, "AWSDiscovery", _capture)
    keyed = mode == "ACCESS_KEY"
    request = api_main.DiscoveryStartRequest(
        job_id="j-1",
        engagement_id="e-1",
        platform="AWS",
        aws_role_arn=_CLIENT_ROLE,
        aws_external_id=_APPLIANCE_EXTERNAL_ID,
        aws_auth_mode=mode,
        aws_access_key_id="AKIAEXAMPLE" if keyed else None,
        aws_secret_access_key=_FAKE_KEY_MATERIAL if keyed else None,
    )
    api_main._run_aws_discovery(request)

    assert len(captured) == 1
    assert captured[0].credential_source is AwsCredentialSource(mode)


def test_run_aws_discovery_reports_skipped_accounts_in_the_progress_log(api_main, monkeypatch):
    """Review R1: an account discovery did not enter is named in the job's progress log."""
    from cna.ai_engine import analysis_engine
    from cna.core.topology_schema import AWSSkippedAccount, AWSTopology
    from cna.modules.network.discovery import aws_discovery

    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    job_updates = _record_job_writes(api_main, monkeypatch)
    topology = AWSTopology(
        engagement_id="e-1",
        skipped_accounts=[
            AWSSkippedAccount(
                account_id=_APPLIANCE_ACCOUNT, reason=aws_discovery.OWN_ACCOUNT_REFUSED
            ),
            AWSSkippedAccount(account_id="222222222222", reason=aws_discovery.ASSUME_ROLE_DENIED),
        ],
    )

    class _Discovery:
        assumed_member_roles = {
            "333333333333": "arn:aws:iam::333333333333:role/CNA-ReadOnly",
            "444444444444": "arn:aws:iam::444444444444:role/scanners/CNA-ReadOnly",
        }

        def __init__(self, _store, _options, progress_callback=None):
            pass

        def run(self):
            return topology

    class _Stop(Exception):
        pass

    def _stop(*_args, **_kwargs):
        raise _Stop  # the progress log is complete by the time analysis starts

    monkeypatch.setattr(aws_discovery, "AWSDiscovery", _Discovery)
    monkeypatch.setattr(analysis_engine, "AnalysisEngine", _stop)
    request = api_main.DiscoveryStartRequest(
        job_id="j-1",
        engagement_id="e-1",
        platform="AWS",
        aws_role_arn=_CLIENT_ROLE,
        aws_external_id=_APPLIANCE_EXTERNAL_ID,
        aws_auth_mode="APPLIANCE_IDENTITY",
    )
    api_main._run_aws_discovery(request)

    log = "\n".join(json.loads(job_updates[-1]["progressLog"]))
    assert f"Skipped AWS account {_APPLIANCE_ACCOUNT} (own_account_refused)." in log
    assert "Skipped AWS account 222222222222 (assume_role_denied)." in log
    assert api_main.AWS_OWN_ACCOUNT_NOT_ASSESSED_NOTE in log
    # Review F4: the member role ARN actually assumed, root path or fallback path.
    assert "AWS account 333333333333: assumed arn:aws:iam::333333333333:role/CNA-ReadOnly." in log
    assert (
        "AWS account 444444444444: assumed arn:aws:iam::444444444444:role/scanners/CNA-ReadOnly."
        in log
    )


@pytest.mark.parametrize(
    ("category", "remediation"),
    [
        ("external_id_not_enforced", "Require sts:ExternalId with StringEquals."),
        ("list_accounts_denied", "Grant organizations:ListAccounts to the scanner role."),
        ("assume_role_denied", "Check the role's trust policy names this identity."),
    ],
)
def test_run_aws_discovery_keeps_a_refusals_category_and_remediation(
    api_main, monkeypatch, category, remediation
):
    """PR #307 review: a management-role refusal is actionable, not a generic failure.

    The fixed message and remediation are kept; AWS's own error text (on the
    chained cause) never reaches the job.
    """
    import botocore.exceptions

    from cna.modules.network.discovery import aws_discovery

    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    job_updates = _record_job_writes(api_main, monkeypatch)
    raw = "User: arn:aws:sts::999999999999:assumed-role/task/i-0abc is not authorized"

    class _Discovery:
        def __init__(self, _store, _options, progress_callback=None):
            pass

        def run(self):
            try:
                raise botocore.exceptions.ClientError(
                    {"Error": {"Code": "AccessDenied", "Message": raw}}, "AssumeRole"
                )
            except botocore.exceptions.ClientError as e:
                raise aws_discovery.AwsAssumeRoleError(
                    f"{_CLIENT_ROLE} was refused.", category=category, remediation=remediation
                ) from e

    monkeypatch.setattr(aws_discovery, "AWSDiscovery", _Discovery)
    request = api_main.DiscoveryStartRequest(
        job_id="j-1",
        engagement_id="e-1",
        platform="AWS",
        aws_role_arn=_CLIENT_ROLE,
        aws_external_id=_APPLIANCE_EXTERNAL_ID,
        aws_auth_mode="APPLIANCE_IDENTITY",
    )
    api_main._run_aws_discovery(request)

    final = job_updates[-1]
    assert final["status"] == "FAILED"
    message = final["errorMessage"]
    assert f"({category})" in message
    assert f"{_CLIENT_ROLE} was refused." in message
    assert remediation in message
    assert message in json.loads(final["progressLog"])
    for leaked in (raw, "999999999999", "i-0abc"):
        assert leaked not in json.dumps(final, default=str)


def test_run_aws_discovery_still_sanitizes_other_auth_errors(api_main, monkeypatch):
    """Only the categorised AWS refusal is shown as-is; other errors stay generic."""
    from cna.core.exceptions import CNAAuthError
    from cna.modules.network.discovery import aws_discovery

    monkeypatch.setattr(api_main, "DATABASE_URL", "", raising=False)
    job_updates = _record_job_writes(api_main, monkeypatch)

    class _Discovery:
        def __init__(self, _store, _options, progress_callback=None):
            pass

        def run(self):
            raise CNAAuthError("raw-provider-detail-xyz")

    monkeypatch.setattr(aws_discovery, "AWSDiscovery", _Discovery)
    request = api_main.DiscoveryStartRequest(
        job_id="j-1",
        engagement_id="e-1",
        platform="AWS",
        aws_role_arn=_CLIENT_ROLE,
        aws_external_id=_APPLIANCE_EXTERNAL_ID,
        aws_auth_mode="APPLIANCE_IDENTITY",
    )
    api_main._run_aws_discovery(request)

    assert job_updates[-1]["status"] == "FAILED"
    assert "raw-provider-detail-xyz" not in json.dumps(job_updates[-1], default=str)


def test_sanitized_error_body_has_no_traceback(client, monkeypatch):
    """2.3: the client body carries no traceback/exception-repr leakage."""
    _install_fake_azure_sdk(monkeypatch, _RAW_DETAIL)
    resp = client.post(
        "/discovery/test-connection",
        json={
            "tenant_id": "t",
            "sp_client_id": "c",
            "sp_client_secret": "s",
        },
    )
    text = resp.text
    for leak in ("Traceback", 'File "', "line ", "Error:", _RAW_DETAIL):
        assert leak not in text
