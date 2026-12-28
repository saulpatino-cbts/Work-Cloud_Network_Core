"""BYO chat settings are fetched and decrypted only for explicitly allowed providers."""

import asyncio
import base64
import gc
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
API_ROOT = REPO_ROOT / "apps" / "cna-api"
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(API_ROOT))

from routers import chat as chat_router  # noqa: E402

from cna.core import credential_crypto  # noqa: E402

# Shared credential-version vector (CORE #179): the web tier's
# lib/ai-byo-credentials.test.ts pins the same canonical input.
STORED_CIPHERTEXT = "anthropic-ciphertext"
REPLACEMENT_CIPHERTEXT = "replacement-ciphertext"
VERSION_INPUT_ANTHROPIC = f"anthropic:{STORED_CIPHERTEXT}".encode()
# Canonical inputs pinned verbatim in BOTH tiers (the same strings are in
# lib/ai-byo-credentials.test.ts): unique sorted providers, blob stripped,
# missing key = empty value, newline-joined.
CANONICAL_VECTORS = [
    pytest.param(
        ("anthropic",),
        {"ai.byo.anthropic.apiKey": STORED_CIPHERTEXT},
        "anthropic:anthropic-ciphertext",
        id="one provider with a stored key",
    ),
    pytest.param(
        ("openai", "anthropic"),
        {},
        "anthropic:\nopenai:",
        id="two providers, unsorted, no keys stored",
    ),
    pytest.param(
        ("openai", "anthropic", "openai"),
        {"ai.byo.openai.apiKey": "  openai-ciphertext\n"},
        "anthropic:\nopenai:openai-ciphertext",
        id="duplicate providers, padded blob, one key missing",
    ),
]


# The epoch token every test ack is confirmed under (CORE #318).
EPOCH = "e1"


def _ack(
    providers: list[str], credential_version: str | None, config_epoch: str | None = EPOCH
) -> str:
    ack: dict = {
        "actorId": "admin-1",
        "actorEmail": None,
        "acknowledgedAt": "2026-01-02T03:04:05.000Z",
        "providers": providers,
    }
    if credential_version is not None:
        ack["credentialVersion"] = credential_version
    if config_epoch is not None:
        ack["configEpoch"] = config_epoch
    return json.dumps(ack)


def _epoch_row(providers: list[str], deploy_epoch: str | None = None, epoch: str = EPOCH) -> str:
    """The ai.byo.configEpoch row value, as both tiers write it."""
    return json.dumps(
        {"epoch": epoch, "providers": sorted(set(providers)), "deployEpoch": deploy_epoch},
        separators=(",", ":"),
    )


ACK_VALUE = _ack(["anthropic"], hashlib.sha256(VERSION_INPUT_ANTHROPIC).hexdigest())
EPOCH_ROW_ANTHROPIC = _epoch_row(["anthropic"])


@pytest.fixture(autouse=True)
def _no_deploy_epoch(monkeypatch):
    """CNA_AI_CONFIG_EPOCH is unset unless a test sets it, and the
    once-per-process invalid-configuration log starts unlogged."""
    monkeypatch.delenv("CNA_AI_CONFIG_EPOCH", raising=False)
    monkeypatch.setattr(chat_router, "_invalid_config_logged", threading.Event(), raising=False)


def test_chat_settings_fetch_only_allowlisted_provider_keys(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic"]')
    executed: list[tuple[str, list[str]]] = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, params):
            executed.append((query, params[0]))

        def fetchall(self):
            return []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

    monkeypatch.setattr(chat_router, "DATABASE_URL", "postgresql://test")
    monkeypatch.setattr(chat_router.db, "connection", lambda _url: Connection())

    assert chat_router._load_ai_settings(("anthropic",)) == {}
    assert executed[0][1] == [
        "ai.activeEngine",
        "ai.byo.anthropic.apiKey",
        "ai.byo.anthropic.model",
        "ai.byo.dataEgressAck",
        "ai.byo.configEpoch",
    ]


def test_chat_decrypts_only_allowlisted_provider_keys(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic"]')
    decrypted: list[str] = []
    anthropic_ciphertext = "anthropic-ciphertext"
    openai_ciphertext = "openai-ciphertext"

    def fake_decrypt(blob: str) -> str:
        decrypted.append(blob)
        return "cleartext-key"

    monkeypatch.setattr(chat_router, "decrypt", fake_decrypt)
    keys, models = chat_router._load_byo_credentials(
        {
            "ai.byo.anthropic.apiKey": anthropic_ciphertext,
            "ai.byo.anthropic.model": "claude-test",
            "ai.byo.openai.apiKey": openai_ciphertext,
            "ai.byo.openai.model": "gpt-test",
            "ai.byo.dataEgressAck": ACK_VALUE,
            "ai.byo.configEpoch": EPOCH_ROW_ANTHROPIC,
        },
        ("anthropic",),
    )

    assert decrypted == ["anthropic-ciphertext"]
    assert keys == {"anthropic": "cleartext-key"}
    assert models == {"anthropic": "claude-test"}


def test_chat_decrypts_byo_key_without_consulting_cloud_keyring(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic"]')
    cloud_key, previous_byo, current_byo = (os.urandom(32) for _ in range(3))
    monkeypatch.setenv(credential_crypto.KEY_ENV, base64.b64encode(cloud_key).decode())
    monkeypatch.setenv(credential_crypto.BYO_KEY_ENV, base64.b64encode(current_byo).decode())
    monkeypatch.setenv(
        credential_crypto.BYO_PREVIOUS_KEYS_ENV, base64.b64encode(previous_byo).decode()
    )

    def settings_for(key: bytes) -> dict[str, str]:
        blob = credential_crypto._seal(key, os.urandom(12), "test-provider-key", "legacy")
        version = hashlib.sha256(f"anthropic:{blob}".encode()).hexdigest()
        return {
            "ai.byo.anthropic.apiKey": blob,
            "ai.byo.dataEgressAck": _ack(["anthropic"], version),
            "ai.byo.configEpoch": EPOCH_ROW_ANTHROPIC,
        }

    with pytest.raises(credential_crypto.CredentialCryptoError, match="tampered"):
        chat_router._load_byo_credentials(settings_for(cloud_key), ("anthropic",))
    monkeypatch.delenv(credential_crypto.KEY_ENV)
    for key in (previous_byo, current_byo):
        keys, _ = chat_router._load_byo_credentials(settings_for(key), ("anthropic",))
        assert keys == {"anthropic": "test-provider-key"}


def test_saas_does_not_decrypt_or_require_byo_provider_config(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "saas")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", "not-json")

    def fail_if_called(_blob: str) -> str:
        pytest.fail("SaaS mode must not decrypt BYO credentials")

    monkeypatch.setattr(chat_router, "decrypt", fail_if_called)
    ciphertext = "stored-ciphertext"
    assert chat_router._load_byo_credentials(
        {"ai.byo.anthropic.apiKey": ciphertext},
        (),
    ) == ({}, {})


def test_invalid_provider_config_fails_before_settings_database_access(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.delenv("CNA_BYO_AI_PROVIDERS", raising=False)

    def fail_if_called(_url):
        pytest.fail("invalid provider config must fail before reading settings")

    monkeypatch.setattr(chat_router, "DATABASE_URL", "postgresql://test")
    monkeypatch.setattr(chat_router.db, "connection", fail_if_called)

    with pytest.raises(chat_router.ChatConfigError, match="CNA_BYO_AI_PROVIDERS"):
        chat_router._load_ai_settings(())


@pytest.mark.parametrize("config", [None, "", " ", "not-json", "{}", "[]"])
def test_invalid_provider_config_fails_before_decrypt(monkeypatch, config):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    if config is None:
        monkeypatch.delenv("CNA_BYO_AI_PROVIDERS", raising=False)
    else:
        monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", config)

    def fail_if_called(_blob: str) -> str:
        pytest.fail("invalid provider config must fail before decrypt")

    monkeypatch.setattr(chat_router, "decrypt", fail_if_called)
    ciphertext = "stored-ciphertext"
    with pytest.raises(chat_router.ChatConfigError, match="CNA_BYO_AI_PROVIDERS"):
        chat_router._load_byo_credentials({"ai.byo.anthropic.apiKey": ciphertext}, ())


# ── CORE #179: data-egress acknowledgement and configuration-error handling ──


def _fake_settings_db(monkeypatch, executed: list[list[str]], rows: list[dict] | None = None):
    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _query, params):
            executed.append(params[0])

        def fetchall(self):
            return rows or []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

    monkeypatch.setattr(chat_router, "DATABASE_URL", "postgresql://test")
    monkeypatch.setattr(chat_router.db, "connection", lambda _url: Connection())


def test_ack_key_matches_web_tier():
    web = (REPO_ROOT / "apps" / "cna-web" / "lib" / "ai-byo-credentials.ts").read_text(
        encoding="utf-8"
    )
    assert f'BYO_DATA_EGRESS_ACK_KEY = "{chat_router.BYO_DATA_EGRESS_ACK_KEY}"' in web


@pytest.mark.parametrize(
    "ack",
    [
        None,
        "",
        "yes",
        "[]",
        '{"actorId":"","acknowledgedAt":"2026-01-02T03:04:05.000Z"}',
        '{"actorId":"admin-1"}',
        # CORE #179 (M-2): the ack is bound to the provider set it approved.
        '{"actorId":"admin-1","acknowledgedAt":"2026-01-02T03:04:05.000Z"}',
        '{"actorId":"admin-1","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":"anthropic"}',
        '{"actorId":"admin-1","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":["openai"]}',
        '{"actorId":"admin-1","acknowledgedAt":"2026-01-02T03:04:05.000Z",'
        '"providers":["anthropic","openai"]}',
        '{"actorId":"admin-1","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":[1]}',
    ],
)
def test_byo_refuses_before_decrypt_without_ack(monkeypatch, ack):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic"]')

    def fail_if_called(_blob: str) -> str:
        pytest.fail("no key may be decrypted before the data-egress acknowledgement")

    monkeypatch.setattr(chat_router, "decrypt", fail_if_called)
    ciphertext = "stored-ciphertext"
    # The epoch row records the current configuration, so the ack itself is
    # what is refused (and no observation runs).
    settings = {
        "ai.byo.anthropic.apiKey": ciphertext,
        chat_router.BYO_CONFIG_EPOCH_KEY: EPOCH_ROW_ANTHROPIC,
    }
    if ack is not None:
        settings[chat_router.BYO_DATA_EGRESS_ACK_KEY] = ack

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        chat_router._load_byo_credentials(settings, ("anthropic",))


def test_ack_for_the_same_provider_set_in_any_order_is_accepted(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["openai","anthropic"]')
    monkeypatch.setattr(chat_router, "decrypt", lambda _blob: "plain")
    version = hashlib.sha256(b"anthropic:\nopenai:").hexdigest()
    settings = {
        chat_router.BYO_DATA_EGRESS_ACK_KEY: _ack(["openai", "anthropic"], version),
        chat_router.BYO_CONFIG_EPOCH_KEY: _epoch_row(["anthropic", "openai"]),
    }

    keys, _models = chat_router._load_byo_credentials(settings, ("openai", "anthropic"))

    assert keys == {"openai": None, "anthropic": None}


def test_credential_version_matches_the_shared_vector():
    settings = {"ai.byo.anthropic.apiKey": STORED_CIPHERTEXT}
    assert (
        chat_router._byo_credential_version(settings, ("anthropic",))
        == hashlib.sha256(VERSION_INPUT_ANTHROPIC).hexdigest()
    )


@pytest.mark.parametrize(("providers", "settings", "canonical"), CANONICAL_VECTORS)
def test_credential_version_pins_the_cross_tier_canonical_input(providers, settings, canonical):
    assert chat_router._byo_credential_version_input(settings, providers) == canonical
    assert (
        chat_router._byo_credential_version(settings, providers)
        == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    )


@pytest.mark.parametrize("credential_version", [None, "", "stale-version"])
def test_ack_not_bound_to_the_stored_key_is_refused(monkeypatch, credential_version):
    """CORE #179: an ack recorded before a key was saved (or without a
    credentialVersion) must not authorise sending data with the new key."""
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic"]')
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run for a stale ack")
    )
    settings = {
        "ai.byo.anthropic.apiKey": STORED_CIPHERTEXT,
        chat_router.BYO_DATA_EGRESS_ACK_KEY: _ack(["anthropic"], credential_version),
        chat_router.BYO_CONFIG_EPOCH_KEY: EPOCH_ROW_ANTHROPIC,
    }

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        chat_router._load_byo_credentials(settings, ("anthropic",))


def test_ack_is_void_once_the_key_blob_changes(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic"]')
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run for a stale ack")
    )
    settings = {
        "ai.byo.anthropic.apiKey": REPLACEMENT_CIPHERTEXT,
        chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE,
        chat_router.BYO_CONFIG_EPOCH_KEY: EPOCH_ROW_ANTHROPIC,
    }

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        chat_router._load_byo_credentials(settings, ("anthropic",))


def test_ack_recorded_for_fewer_providers_is_refused(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic","openai"]')
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run for a stale ack")
    )

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        chat_router._load_byo_credentials(
            {
                chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE,
                chat_router.BYO_CONFIG_EPOCH_KEY: _epoch_row(["anthropic", "openai"]),
            },
            ("anthropic", "openai"),
        )


def test_saas_settings_read_never_asks_for_ack(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "saas")
    executed: list[list[str]] = []
    _fake_settings_db(monkeypatch, executed)

    assert chat_router._load_ai_settings(()) == {}
    assert executed == [["ai.activeEngine"]]
    # saas resolves with no BYO credentials and no ack requirement at all.
    assert chat_router._load_byo_credentials({}, ()) == ({}, {})


def _patch_grounding(monkeypatch):
    monkeypatch.setattr(chat_router, "DATABASE_URL", "postgresql://test")
    monkeypatch.setattr(chat_router, "_load_findings", lambda _id: [])
    monkeypatch.setattr(chat_router, "_load_stat_summary", lambda _id: {})
    monkeypatch.setattr(chat_router, "_load_topology_classification", lambda _id: (None, None))


def test_chat_without_ack_is_503_and_logs_only_the_error_class(monkeypatch, caplog):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic"]')
    _patch_grounding(monkeypatch)
    ciphertext = "stored-ciphertext"
    monkeypatch.setattr(
        chat_router,
        "_load_ai_settings",
        lambda _providers: {
            "ai.byo.anthropic.apiKey": ciphertext,
            chat_router.BYO_CONFIG_EPOCH_KEY: EPOCH_ROW_ANTHROPIC,
        },
    )
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run without ack")
    )
    request = chat_router.ChatRequest(messages=[chat_router.ChatMessage(role="user", content="?")])

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        with pytest.raises(chat_router.HTTPException) as excinfo:
            chat_router.chat("eng-1", request)

    assert excinfo.value.status_code == 503
    assert excinfo.value.detail == chat_router.BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE
    # Explicitly marked, so the web tier does not mistake it for a retryable 503.
    assert excinfo.value.headers == {"X-CNA-Refusal": "engine-configuration"}
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "ChatConfigError" in logged
    assert "admin acknowledges" not in logged


def test_ack_required_message_lists_the_names_and_matches_the_web_tier():
    """PR #305 review: the prompts carry the customer organisation and
    engagement names, so the refusal lists them, in the same words on both tiers."""
    message = chat_router.BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE
    assert "customer organisation and engagement names" in message
    web_source = (REPO_ROOT / "apps" / "cna-web" / "lib" / "ai-engine.ts").read_text(
        encoding="utf-8"
    )
    assert f'export const BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE =\n  "{message}";' in web_source


def test_chat_without_database_url_is_a_marked_config_refusal(monkeypatch):
    # PR #305 review: the env var name is operator detail, so this 503 carries
    # the refusal marker like every other configuration refusal.
    monkeypatch.setattr(chat_router, "DATABASE_URL", "")
    request = chat_router.ChatRequest(messages=[chat_router.ChatMessage(role="user", content="?")])

    with pytest.raises(chat_router.HTTPException) as excinfo:
        chat_router.chat("eng-1", request)

    assert excinfo.value.status_code == 503
    assert excinfo.value.headers == {"X-CNA-Refusal": "engine-configuration"}


def test_saas_chat_is_not_gated_by_ack(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "saas")
    monkeypatch.setenv("CNA_APPLIANCE_CLOUD", "azure")
    _patch_grounding(monkeypatch)
    monkeypatch.setattr(chat_router, "_load_ai_settings", lambda _providers: {})
    captured: dict = {}

    class FakeResult:
        text = "ok"
        citations: list = []
        engine = "azure-openai"

    class FakeAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def answer(self, _messages, _context):
            return FakeResult()

    monkeypatch.setattr(chat_router, "GroundedChatAgent", FakeAgent)
    request = chat_router.ChatRequest(messages=[chat_router.ChatMessage(role="user", content="?")])

    response = chat_router.chat("eng-1", request)

    assert response["answer"] == "ok"
    assert captured["byo_keys"] == {}


# Provider-change withdrawal vectors (PR #305 review), pinned verbatim in
# lib/ai-byo-credentials.test.ts: (ack value, current providers, changed?).
PROVIDER_CHANGE_VECTORS = [
    pytest.param('{"providers":["anthropic"]}', ("anthropic",), False, id="same set"),
    pytest.param(
        '{"providers":["openai","anthropic"]}',
        ("anthropic", "openai"),
        False,
        id="same set any order",
    ),
    pytest.param('{"providers":["anthropic"]}', ("anthropic", "openai"), True, id="provider added"),
    pytest.param(
        '{"providers":["anthropic","openai"]}', ("anthropic",), True, id="provider removed"
    ),
    pytest.param('{"providers":["anthropic"]}', (), True, id="byo disabled"),
    pytest.param("not json", ("anthropic",), False, id="unparsable"),
    pytest.param('{"providers":"anthropic"}', ("anthropic",), False, id="malformed providers"),
    pytest.param("", ("anthropic",), False, id="no ack"),
]


@pytest.mark.parametrize(("ack", "providers", "changed"), PROVIDER_CHANGE_VECTORS)
def test_provider_change_vectors_match_the_web_tier(ack, providers, changed):
    assert chat_router._byo_ack_provider_set_changed(ack, providers) is changed


# ── CORE #318 item 1: BYO configuration epoch ─────────────────────────────────

FIXTURE = json.loads(
    (REPO_ROOT / "tests" / "fixtures" / "byo_config_epoch_vectors.json").read_text(encoding="utf-8")
)
WEB_BYO_CREDENTIALS_TS = REPO_ROOT / "apps" / "cna-web" / "lib" / "ai-byo-credentials.ts"
ACK_KEY = chat_router.BYO_DATA_EGRESS_ACK_KEY
EPOCH_KEY = chat_router.BYO_CONFIG_EPOCH_KEY


class _AppSettingStore:
    """In-memory AppSetting table honouring the SQL the chat router issues.

    Each ``with conn:`` is one transaction, as db.connection() makes it:
    committed on a clean exit, rolled back (rows restored) when the block
    raises. ``events`` records (connection number, statement label) and the
    COMMIT / ROLLBACK that ends each connection."""

    def __init__(self, rows: dict[str, str]):
        self.rows: dict[str, str] = dict(rows)
        self.timeouts: list[tuple] = []
        self.audit_timeouts: list[tuple] = []
        self.audits: list[tuple] = []
        self.fail_audit: Exception | None = None
        # Statement label -> exception raised when that statement runs.
        self.fail_on: dict[str, Exception] = {}
        # Runs once, just before the epoch INSERT: a concurrent first run that
        # committed its own row first.
        self.before_insert = None
        self.events: list[tuple[int, str]] = []
        self.connections = 0
        self.queries: dict[str, str] = {}

    def labels(self, conn_id: int) -> list[str]:
        return [label for conn, label in self.events if conn == conn_id]

    def _label(self, query: str, params) -> str:
        if query.startswith('SELECT key, value FROM "AppSetting" WHERE key = ANY'):
            return "READ"
        if query.startswith("SELECT set_config('lock_timeout'"):
            return "TIMEOUTS"
        if query == "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))":
            assert params == ("cna.app-setting", EPOCH_KEY)
            return "LOCK_EPOCH_ADVISORY"
        if query.startswith("SELECT set_config('statement_timeout'"):
            return "AUDIT_TIMEOUT"
        if query.startswith('INSERT INTO "AuditEvent"'):
            return "AUDIT"
        if query.startswith('INSERT INTO "AppSetting"'):
            return "EPOCH_INSERT"
        if query.startswith('SELECT value FROM "AppSetting" WHERE key = %s FOR UPDATE'):
            return {EPOCH_KEY: "LOCK_EPOCH", ACK_KEY: "LOCK_ACK"}[params[0]]
        if query.startswith('UPDATE "AppSetting"'):
            return "EPOCH_UPDATE"
        if query.startswith('DELETE FROM "AppSetting"'):
            return "ACK_DELETE"
        pytest.fail(f"unexpected SQL: {query}")

    def install(self, monkeypatch):
        store = self

        class Cursor:
            rowcount = 0

            def __init__(self, conn_id: int):
                self.conn_id = conn_id
                self._result: list[dict] = []

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, params):
                self._result = []
                label = store._label(query, params)
                store.events.append((self.conn_id, label))
                store.queries[label] = query
                if label in store.fail_on:
                    raise store.fail_on[label]
                if label == "READ":
                    self._result = [
                        {"key": key, "value": store.rows[key]}
                        for key in params[0]
                        if key in store.rows
                    ]
                elif label == "TIMEOUTS":
                    store.timeouts.append(params)
                elif label == "AUDIT_TIMEOUT":
                    store.audit_timeouts.append(params)
                elif label == "AUDIT":
                    if store.fail_audit is not None:
                        raise store.fail_audit
                    store.audits.append((query, params))
                elif label == "EPOCH_INSERT":
                    if store.before_insert is not None:
                        hook, store.before_insert = store.before_insert, None
                        hook(store)
                    key, value = params
                    self.rowcount = 0
                    if key not in store.rows:
                        store.rows[key] = value
                        self.rowcount = 1
                elif label in ("LOCK_EPOCH", "LOCK_ACK"):
                    key = params[0]
                    self._result = [{"value": store.rows[key]}] if key in store.rows else []
                elif label == "EPOCH_UPDATE":
                    value, key = params
                    store.rows[key] = value
                elif label == "ACK_DELETE":
                    value = store.rows.pop(params[0], None)
                    self._result = [{"value": value}] if value is not None else []

            def fetchall(self):
                return self._result

            def fetchone(self):
                return self._result[0] if self._result else None

        class Connection:
            def __init__(self):
                store.connections += 1
                self.conn_id = store.connections

            def __enter__(self):
                self.snapshot = dict(store.rows)
                return self

            def __exit__(self, exc_type, *_args):
                if exc_type:
                    store.rows.clear()
                    store.rows.update(self.snapshot)
                store.events.append((self.conn_id, "ROLLBACK" if exc_type else "COMMIT"))
                return False

            def cursor(self):
                return Cursor(self.conn_id)

        monkeypatch.setattr(chat_router, "DATABASE_URL", "postgresql://test")
        monkeypatch.setattr(chat_router.db, "connection", lambda _url: Connection())


def _byo_env(monkeypatch, providers: list[str] | None, deploy_epoch: str | None = None):
    """byo-api with ``providers``, or saas when None; CNA_AI_CONFIG_EPOCH set or unset."""
    if providers is None:
        monkeypatch.setenv("CNA_AI_MODE", "saas")
    else:
        monkeypatch.setenv("CNA_AI_MODE", "byo-api")
        monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", json.dumps(providers))
    if deploy_epoch is None:
        monkeypatch.delenv("CNA_AI_CONFIG_EPOCH", raising=False)
    else:
        monkeypatch.setenv("CNA_AI_CONFIG_EPOCH", deploy_epoch)


def _chat_credentials(monkeypatch, providers: list[str], deploy_epoch: str | None = None):
    """One chat request's settings read and credential check."""
    _byo_env(monkeypatch, providers, deploy_epoch)
    configured = chat_router.configured_byo_ai_providers()
    settings = chat_router._load_ai_settings(configured)
    return chat_router._load_byo_credentials(settings, configured)


def _stored_config(store: _AppSettingStore) -> dict:
    return json.loads(store.rows[EPOCH_KEY])


def _audit_row(query: str, params: tuple) -> dict:
    """Map the AuditEvent INSERT's column list onto its values (NULL literals
    and %s placeholders), so the test checks columns, not parameter order."""
    columns = [c.strip().strip('"') for c in query.split("(", 1)[1].split(")", 1)[0].split(",")]
    placeholders = [v.strip() for v in query.rsplit("VALUES (", 1)[1].rsplit(")", 1)[0].split(",")]
    assert len(columns) == len(placeholders)
    values = iter(params)
    row = {}
    for column, placeholder in zip(columns, placeholders, strict=True):
        row[column] = None if placeholder == "NULL" else next(values)
    assert next(values, None) is None
    return row


def _audit_metadata(store: _AppSettingStore) -> list[dict]:
    return [json.loads(_audit_row(*audit)["metadata"]) for audit in store.audits]


def _acked_store(providers: list[str] | None = None, deploy_epoch: str | None = None):
    """An appliance at rest: the epoch row records ``providers`` (anthropic by
    default) and the ack was confirmed under its token."""
    providers = ["anthropic"] if providers is None else providers
    return _AppSettingStore(
        {
            "ai.byo.anthropic.apiKey": STORED_CIPHERTEXT,
            EPOCH_KEY: _epoch_row(providers, deploy_epoch),
            ACK_KEY: ACK_VALUE,
        }
    )


# --- The shared contract fixture ----------------------------------------------


def test_fixture_names_match_the_api_constants():
    assert FIXTURE["settingKey"] == chat_router.BYO_CONFIG_EPOCH_KEY == "ai.byo.configEpoch"
    assert FIXTURE["deployEpochEnv"] == chat_router.AI_CONFIG_EPOCH_ENV == "CNA_AI_CONFIG_EPOCH"
    assert FIXTURE["withdrawalReasons"] == {
        "byoDisabled": chat_router.ACK_WITHDRAWN_BY_BYO_DISABLED,
        "providerChange": chat_router.ACK_WITHDRAWN_BY_PROVIDER_CHANGE,
        "configEpochChange": chat_router.BYO_ACK_WITHDRAWN_BY_CONFIG_EPOCH,
        "configInvalid": chat_router.BYO_ACK_WITHDRAWN_BY_CONFIG_INVALID,
    }


def test_observer_schedule_matches_the_shared_fixture():
    schedule = FIXTURE["observerSchedule"]
    assert schedule == {"initialRetryMs": 5000, "maxRetryMs": 300000, "reobserveIntervalMs": 60000}
    assert chat_router.BYO_CONFIG_OBSERVE_RETRY_INITIAL_SECONDS * 1000 == schedule["initialRetryMs"]
    assert chat_router.BYO_CONFIG_OBSERVE_RETRY_MAX_SECONDS * 1000 == schedule["maxRetryMs"]
    assert (
        chat_router.BYO_CONFIG_REOBSERVE_INTERVAL_SECONDS * 1000 == schedule["reobserveIntervalMs"]
    )


@pytest.mark.parametrize("raw", FIXTURE["deployEpoch"]["unset"])
def test_deploy_epoch_unset_vectors(monkeypatch, raw):
    assert chat_router._parse_deploy_config_epoch(raw) is None
    if raw is None:
        monkeypatch.delenv("CNA_AI_CONFIG_EPOCH", raising=False)
    else:
        monkeypatch.setenv("CNA_AI_CONFIG_EPOCH", raw)
    assert chat_router.deploy_ai_config_epoch() is None


@pytest.mark.parametrize("vector", FIXTURE["deployEpoch"]["valid"], ids=lambda v: v["raw"][:24])
def test_deploy_epoch_valid_vectors(monkeypatch, vector):
    assert chat_router._parse_deploy_config_epoch(vector["raw"]) == vector["value"]
    monkeypatch.setenv("CNA_AI_CONFIG_EPOCH", vector["raw"])
    assert chat_router.deploy_ai_config_epoch() == vector["value"]


@pytest.mark.parametrize("raw", FIXTURE["deployEpoch"]["invalid"], ids=lambda raw: raw[:24])
def test_deploy_epoch_invalid_vectors_are_a_configuration_error(raw):
    with pytest.raises(chat_router.ChatConfigError, match="CNA_AI_CONFIG_EPOCH") as error:
        chat_router._parse_deploy_config_epoch(raw)
    assert raw not in str(error.value)


@pytest.mark.parametrize("vector", FIXTURE["configMatch"], ids=lambda v: v["name"])
def test_config_match_vectors(vector):
    current = (tuple(vector["current"]["providers"]), vector["current"]["deployEpoch"])
    assert chat_router._byo_config_matches(vector["stored"], current) is vector["matches"]


@pytest.mark.parametrize("vector", FIXTURE["ackEpochBinding"], ids=lambda v: v["name"])
def test_ack_epoch_binding_vectors(vector):
    assert (
        chat_router._ack_bound_to_epoch(vector["ackConfigEpoch"], vector["storedEpoch"])
        is vector["bound"]
    )


def _ts_string_const(source: str, name: str) -> str:
    match = re.search(rf'export const {name} = "([^"]*)";', source)
    assert match, f"{name} not found in the expected web source"
    return match.group(1)


def test_config_epoch_names_match_the_web_tier():
    source = WEB_BYO_CREDENTIALS_TS.read_text(encoding="utf-8")
    lock_source = WEB_BYO_CREDENTIALS_TS.with_name("credential-reencrypt.ts").read_text(
        encoding="utf-8"
    )
    assert _ts_string_const(lock_source, "BYO_CONFIG_EPOCH_KEY") == chat_router.BYO_CONFIG_EPOCH_KEY
    assert (
        _ts_string_const(lock_source, "BYO_CONFIG_LOCK_NAMESPACE")
        == chat_router.BYO_CONFIG_LOCK_NAMESPACE
    )
    assert (
        _ts_string_const(source, "ACK_WITHDRAWN_BY_CONFIG_EPOCH")
        == chat_router.BYO_ACK_WITHDRAWN_BY_CONFIG_EPOCH
    )
    assert _ts_string_const(source, "AI_CONFIG_EPOCH_ENV") == chat_router.AI_CONFIG_EPOCH_ENV


# --- observe_byo_config(): one transaction --------------------------------------


def test_observation_sql_shape():
    insert = chat_router.BYO_CONFIG_EPOCH_INSERT_SQL
    assert insert.startswith('INSERT INTO "AppSetting" (key, value, "createdAt", "updatedAt")')
    assert "VALUES (%s, %s, NOW(), NOW()) ON CONFLICT (key) DO NOTHING" in insert
    assert chat_router.BYO_SETTING_SELECT_FOR_UPDATE_SQL.endswith("WHERE key = %s FOR UPDATE")
    assert '"updatedAt" = NOW()' in chat_router.BYO_CONFIG_EPOCH_UPDATE_SQL
    assert chat_router.BYO_ACK_DELETE_RETURNING_SQL.endswith("WHERE key = %s RETURNING value")


def test_unchanged_configuration_writes_nothing_and_keeps_the_bound_ack(monkeypatch):
    _byo_env(monkeypatch, ["anthropic"])
    store = _acked_store()
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation == chat_router.ByoConfigObservation(
        epoch=EPOCH, changed=False, deleted_ack=None
    )
    assert store.rows[ACK_KEY] == ACK_VALUE
    assert store.rows[EPOCH_KEY] == EPOCH_ROW_ANTHROPIC
    assert store.labels(1) == [
        "TIMEOUTS",
        "LOCK_EPOCH_ADVISORY",
        "EPOCH_INSERT",
        "LOCK_EPOCH",
        "LOCK_ACK",
        "COMMIT",
    ]
    assert store.audits == []


def test_changed_configuration_is_one_transaction_in_lock_order_then_audited(monkeypatch):
    _byo_env(monkeypatch, ["anthropic", "openai"])
    store = _acked_store()
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.changed is True
    assert observation.deleted_ack == ACK_VALUE
    stored = _stored_config(store)
    assert stored == {
        "epoch": observation.epoch,
        "providers": ["anthropic", "openai"],
        "deployEpoch": None,
    }
    assert uuid.UUID(observation.epoch).version == 4
    assert ACK_KEY not in store.rows
    # Epoch row before ack row (R4), all in one committed transaction under
    # SET LOCAL timeouts; the audit follows on its own connection.
    assert store.labels(1) == [
        "TIMEOUTS",
        "LOCK_EPOCH_ADVISORY",
        "EPOCH_INSERT",
        "LOCK_EPOCH",
        "EPOCH_UPDATE",
        "LOCK_ACK",
        "ACK_DELETE",
        "COMMIT",
    ]
    assert store.labels(2) == ["AUDIT_TIMEOUT", "AUDIT", "COMMIT"]
    assert store.events.index((1, "COMMIT")) < store.events.index((2, "AUDIT"))
    assert store.timeouts == [("5000ms", "5000ms")]
    assert store.audit_timeouts == [("5000ms",)]


def test_a_malformed_epoch_row_is_re_minted(monkeypatch):
    _byo_env(monkeypatch, ["anthropic"])
    store = _AppSettingStore({EPOCH_KEY: "{not json", ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.changed is True
    assert _stored_config(store)["providers"] == ["anthropic"]
    assert ACK_KEY not in store.rows


@pytest.mark.parametrize(
    ("stored_providers", "matches"),
    [
        (["openai", "anthropic"], True),
        (["anthropic", "openai", "anthropic"], False),
        (["anthropic", "anthropic"], False),
    ],
    ids=["unsorted, unique", "duplicate kept", "duplicate only"],
)
def test_stored_providers_are_sorted_with_duplicates_kept(stored_providers, matches):
    """As byoConfigMatches() in the web tier: the stored list is sorted with
    duplicates kept, the current list sorted and unique."""
    stored = json.dumps({"epoch": "e1", "providers": stored_providers, "deployEpoch": None})
    current_providers = sorted(set(stored_providers))
    assert chat_router._byo_config_matches(stored, (current_providers, None)) is matches


def test_a_stored_row_with_duplicate_providers_is_rewritten(monkeypatch):
    _byo_env(monkeypatch, ["anthropic"])
    stored = json.dumps({"epoch": EPOCH, "providers": ["anthropic", "anthropic"]})
    store = _AppSettingStore({EPOCH_KEY: stored, ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.changed is True
    assert observation.epoch != EPOCH
    assert _stored_config(store)["providers"] == ["anthropic"]
    assert ACK_KEY not in store.rows
    assert [m["reason"] for m in _audit_metadata(store)] == ["config-epoch-change"]


def test_every_re_mint_is_a_fresh_random_token(monkeypatch):
    store = _acked_store()
    store.install(monkeypatch)
    epochs = []
    for providers in (["anthropic", "openai"], ["anthropic"], ["anthropic", "openai"]):
        _byo_env(monkeypatch, providers)
        observation = chat_router.observe_byo_config()
        assert observation is not None and observation.changed is True
        epochs.append(observation.epoch)
    assert len({EPOCH, *epochs}) == 4


def test_first_run_inserts_the_row_without_a_change(monkeypatch):
    _byo_env(monkeypatch, ["openai", "anthropic"], "d1")
    store = _AppSettingStore({})
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation is not None
    assert observation.changed is False and observation.deleted_ack is None
    assert _stored_config(store) == {
        "epoch": observation.epoch,
        "providers": ["anthropic", "openai"],
        "deployEpoch": "d1",
    }
    assert "EPOCH_UPDATE" not in store.labels(1)
    assert store.audits == []


def test_first_run_insert_race_adopts_the_concurrent_row(monkeypatch):
    """ON CONFLICT DO NOTHING: another process inserted the row for the same
    configuration first; this observation adopts its token and writes nothing."""
    _byo_env(monkeypatch, ["anthropic"])
    store = _AppSettingStore({ACK_KEY: _ack(["anthropic"], "v1", config_epoch="theirs")})
    theirs = _epoch_row(["anthropic"], epoch="theirs")
    store.before_insert = lambda st: st.rows.__setitem__(EPOCH_KEY, theirs)
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation == chat_router.ByoConfigObservation(
        epoch="theirs", changed=False, deleted_ack=None
    )
    assert store.rows[EPOCH_KEY] == theirs
    assert ACK_KEY in store.rows
    assert "EPOCH_UPDATE" not in store.labels(1)


def test_first_run_insert_race_with_another_configuration_re_mints(monkeypatch):
    """The concurrent first run recorded another configuration (a replica of
    the other side of a rolling deploy): this one records its own (R5)."""
    _byo_env(monkeypatch, ["anthropic"])
    store = _AppSettingStore({})
    store.before_insert = lambda st: st.rows.__setitem__(
        EPOCH_KEY, _epoch_row(["anthropic", "openai"], epoch="theirs")
    )
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.changed is True
    assert observation.epoch != "theirs"
    assert _stored_config(store)["providers"] == ["anthropic"]
    assert "EPOCH_UPDATE" in store.labels(1)


def test_observation_without_a_database_url_does_nothing(monkeypatch):
    monkeypatch.setattr(chat_router, "DATABASE_URL", "")
    monkeypatch.setattr(
        chat_router.db, "connection", lambda _url: pytest.fail("no database configured")
    )
    assert chat_router.observe_byo_config() is None


def test_a_vanished_epoch_row_fails_the_observation_and_rolls_back(monkeypatch):
    _byo_env(monkeypatch, ["anthropic"])
    store = _AppSettingStore({EPOCH_KEY: EPOCH_ROW_ANTHROPIC, ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)
    real_label = store._label

    def vanish(query, params):
        label = real_label(query, params)
        if label == "LOCK_EPOCH":
            store.rows.pop(EPOCH_KEY, None)
        return label

    monkeypatch.setattr(store, "_label", vanish)

    with pytest.raises(chat_router.ByoConfigObservationError):
        chat_router.observe_byo_config()
    assert store.labels(1)[-1] == "ROLLBACK"
    assert store.rows[ACK_KEY] == ACK_VALUE


# --- R7 / F2: an invalid runtime configuration records nothing but withdraws ---


INVALID_CONFIGS = [
    pytest.param(["anthropic"], "bad epoch", id="byo-api, invalid epoch"),
    pytest.param(None, "bad epoch", id="saas, invalid epoch"),
    pytest.param(["not-a-provider"], None, id="invalid providers"),
]


def _assert_re_minted_for_the_stored_config(store: _AppSettingStore, before_row: str) -> str:
    """R2 strict: the epoch row got a fresh token, providers and deployEpoch
    exactly as stored. Returns the new token."""
    before, after = json.loads(before_row), _stored_config(store)
    assert after["epoch"] != before["epoch"]
    uuid.UUID(after["epoch"])
    assert after["providers"] == before["providers"]
    assert after["deployEpoch"] == before["deployEpoch"]
    return after["epoch"]


@pytest.mark.parametrize("mode_providers", [["anthropic"], None], ids=["byo-api", "saas"])
@pytest.mark.parametrize("raw", FIXTURE["deployEpoch"]["invalid"], ids=lambda raw: raw[:24])
def test_invalid_deploy_epoch_withdraws_the_ack_and_records_nothing(
    monkeypatch, raw, mode_providers
):
    _byo_env(monkeypatch, mode_providers, raw)
    store = _acked_store()
    epoch_row = store.rows[EPOCH_KEY]
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.config_invalid
    assert observation.deleted_ack == ACK_VALUE and observation.changed is False
    token = _assert_re_minted_for_the_stored_config(store, epoch_row)
    assert observation.epoch == token
    assert ACK_KEY not in store.rows
    assert store.labels(1) == [
        "TIMEOUTS",
        "LOCK_EPOCH_ADVISORY",
        "LOCK_EPOCH",
        "ACK_DELETE",
        "EPOCH_UPDATE",
        "COMMIT",
    ]
    assert _audit_metadata(store) == [
        {"reason": "config-invalid", "previousProviders": "anthropic", "currentProviders": ""}
    ]


def test_invalid_provider_config_withdraws_the_ack_and_records_nothing(monkeypatch):
    _byo_env(monkeypatch, ["not-a-provider"])
    store = _acked_store()
    epoch_row = store.rows[EPOCH_KEY]
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.config_invalid
    assert observation.epoch == _assert_re_minted_for_the_stored_config(store, epoch_row)
    assert ACK_KEY not in store.rows
    assert [m["reason"] for m in _audit_metadata(store)] == ["config-invalid"]


@pytest.mark.parametrize(("providers", "deploy_epoch"), INVALID_CONFIGS)
def test_invalid_config_re_mint_keeps_the_stored_row_verbatim_but_the_token(
    monkeypatch, providers, deploy_epoch
):
    """The rewrite records the stored configuration, not the current one:
    duplicates, order and deployEpoch are kept as stored."""
    _byo_env(monkeypatch, providers, deploy_epoch)
    stored_row = json.dumps(
        {"epoch": EPOCH, "providers": ["openai", "anthropic", "openai"], "deployEpoch": "rel-7"}
    )
    store = _AppSettingStore({EPOCH_KEY: stored_row, ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    chat_router.observe_byo_config()

    assert _stored_config(store) == {
        "epoch": _assert_re_minted_for_the_stored_config(store, stored_row),
        "providers": ["openai", "anthropic", "openai"],
        "deployEpoch": "rel-7",
    }


@pytest.mark.parametrize(
    "malformed",
    ["not-json", "[]", '{"epoch":"","providers":[]}', '{"epoch":"e1","providers":[1]}'],
)
def test_invalid_config_leaves_a_malformed_epoch_row_byte_identical(monkeypatch, malformed):
    _byo_env(monkeypatch, ["anthropic"], "bad epoch")
    store = _AppSettingStore({EPOCH_KEY: malformed, ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.epoch is None
    assert observation.deleted_ack == ACK_VALUE
    assert store.rows == {EPOCH_KEY: malformed}
    assert "EPOCH_UPDATE" not in store.labels(1)


@pytest.mark.parametrize(("providers", "deploy_epoch"), INVALID_CONFIGS)
def test_invalid_config_without_an_epoch_row_inserts_nothing(monkeypatch, providers, deploy_epoch):
    _byo_env(monkeypatch, providers, deploy_epoch)
    store = _AppSettingStore({ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation == chat_router.ByoConfigObservation(
        epoch=None, changed=False, deleted_ack=ACK_VALUE, config_invalid=True
    )
    assert store.rows == {}
    assert "EPOCH_INSERT" not in store.labels(1)
    assert "EPOCH_UPDATE" not in store.labels(1)
    assert len(store.audits) == 1


@pytest.mark.parametrize(("providers", "deploy_epoch"), INVALID_CONFIGS)
def test_invalid_config_without_an_ack_commits_and_audits_nothing(
    monkeypatch, providers, deploy_epoch
):
    _byo_env(monkeypatch, providers, deploy_epoch)
    store = _AppSettingStore({EPOCH_KEY: _epoch_row(["anthropic"], None)})
    before = dict(store.rows)
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.deleted_ack is None
    assert observation.epoch == EPOCH
    assert store.rows == before  # byte-identical: no token churn every 60 s
    assert "EPOCH_UPDATE" not in store.labels(1)
    assert store.labels(1)[-1] == "COMMIT"
    assert store.audits == []


def test_invalid_config_withdrawal_rolls_back_whole_on_a_database_error(monkeypatch):
    _byo_env(monkeypatch, ["anthropic"], "bad epoch")
    store = _acked_store()
    before = dict(store.rows)
    store.fail_on["ACK_DELETE"] = TimeoutError("lock timeout")
    store.install(monkeypatch)

    with pytest.raises(TimeoutError):
        chat_router.observe_byo_config()

    assert store.rows == before
    assert store.labels(1)[-1] == "ROLLBACK"
    assert store.audits == []


def test_invalid_config_withdrawal_survives_a_failed_audit(monkeypatch):
    _byo_env(monkeypatch, None, "bad epoch")
    store = _acked_store()
    store.fail_audit = RuntimeError("audit down")
    store.install(monkeypatch)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.deleted_ack == ACK_VALUE
    assert ACK_KEY not in store.rows
    assert store.labels(1)[-1] == "COMMIT"


def test_invalid_config_is_logged_once_per_process_by_class_name(monkeypatch, caplog):
    _byo_env(monkeypatch, ["anthropic"], "secret;epoch")
    store = _acked_store()
    store.install(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="cna-api.chat"):
        chat_router.observe_byo_config()
        chat_router.observe_byo_config()
        chat_router.observe_byo_config()

    invalid = [r.getMessage() for r in caplog.records if "configuration invalid" in r.getMessage()]
    assert invalid == [
        "BYO configuration invalid (ChatConfigError); every observation withdraws the"
        " acknowledgement and records nothing until it is fixed"
    ]
    assert "secret" not in caplog.text
    # Only the first observation found an ack to withdraw and audit.
    assert len(store.audits) == 1


def test_returning_to_a_valid_config_after_an_invalid_one_does_not_accept_the_old_ack(
    monkeypatch,
):
    # Acknowledged under the valid configuration; an invalid deploy observes
    # (withdrawing the ack); the operator restores the valid configuration.
    _byo_env(monkeypatch, ["anthropic"])
    store = _acked_store()
    epoch_row = store.rows[EPOCH_KEY]
    store.install(monkeypatch)

    _byo_env(monkeypatch, ["anthropic"], "bad epoch")
    chat_router.observe_byo_config()
    assert ACK_KEY not in store.rows
    token = _assert_re_minted_for_the_stored_config(store, epoch_row)
    # Re-observing under the invalid configuration churns nothing.
    chat_router.observe_byo_config()
    assert _stored_config(store)["epoch"] == token

    _byo_env(monkeypatch, ["anthropic"])
    monkeypatch.setattr(chat_router, "decrypt", lambda _blob: pytest.fail("no decrypt"))
    with pytest.raises(chat_router.ChatConfigError, match="acknowledg"):
        _chat_credentials(monkeypatch, ["anthropic"])
    # R2: a form loaded before the withdrawal confirms under the old token;
    # that ack is not bound to the re-minted token and is refused.
    store.rows[ACK_KEY] = ACK_VALUE
    with pytest.raises(chat_router.ChatConfigError, match="acknowledg"):
        _chat_credentials(monkeypatch, ["anthropic"])
    del store.rows[ACK_KEY]
    # The observation under the restored configuration never recreates it;
    # only a new admin confirmation can.
    assert chat_router.observe_byo_config().deleted_ack is None
    assert ACK_KEY not in store.rows
    assert [m["reason"] for m in _audit_metadata(store)] == ["config-invalid"]


@pytest.mark.parametrize("raw", FIXTURE["deployEpoch"]["invalid"], ids=lambda raw: raw[:24])
def test_invalid_deploy_epoch_refuses_the_read_and_writes_nothing(monkeypatch, raw):
    _byo_env(monkeypatch, ["anthropic"], raw)
    store = _acked_store()
    before = dict(store.rows)
    store.install(monkeypatch)
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("no decrypt with an invalid epoch")
    )

    with pytest.raises(chat_router.ChatConfigError, match="CNA_AI_CONFIG_EPOCH"):
        chat_router._load_byo_credentials(dict(before), ("anthropic",))

    assert store.connections == 0
    assert store.rows == before


# --- R3: retiring an unbound ack, and the audit reason ---------------------------


@pytest.mark.parametrize(
    ("stored", "ack", "env_providers", "deploy_epoch", "reason", "previous", "current"),
    [
        pytest.param(
            EPOCH_ROW_ANTHROPIC, ACK_VALUE, None, None,
            "byo-disabled", "anthropic", "", id="byo disabled",
        ),
        pytest.param(
            EPOCH_ROW_ANTHROPIC, ACK_VALUE, ["anthropic", "openai"], None,
            "provider-change", "anthropic", "anthropic,openai", id="provider added",
        ),
        pytest.param(
            _epoch_row(["anthropic", "openai"]), _ack(["openai", "anthropic"], "v1"),
            ["anthropic"], None,
            "provider-change", "anthropic,openai", "anthropic", id="provider removed",
        ),
        pytest.param(
            _epoch_row(["anthropic"], "d1"), ACK_VALUE, ["anthropic"], "d2",
            "config-epoch-change", "anthropic", "anthropic", id="deploy epoch changed",
        ),
        pytest.param(
            EPOCH_ROW_ANTHROPIC, _ack(["anthropic"], "v1", config_epoch=None), ["anthropic"], None,
            "config-epoch-change", "anthropic", "anthropic", id="legacy ack, same config",
        ),
        pytest.param(
            EPOCH_ROW_ANTHROPIC, _ack(["anthropic"], "v1", config_epoch="e0"), ["anthropic"], None,
            "config-epoch-change", "anthropic", "anthropic", id="ack from an earlier epoch",
        ),
        pytest.param(
            EPOCH_ROW_ANTHROPIC, '{"providers":"anthropic"}', ["anthropic"], None,
            "config-epoch-change", "", "anthropic", id="malformed ack",
        ),
        pytest.param(
            EPOCH_ROW_ANTHROPIC, _ack(["anthropic"], "v1", config_epoch=None), None, None,
            "byo-disabled", "anthropic", "", id="legacy ack in saas",
        ),
    ],
)  # fmt: skip
def test_retired_ack_is_audited_once_with_the_reason(
    monkeypatch, caplog, stored, ack, env_providers, deploy_epoch, reason, previous, current
):
    _byo_env(monkeypatch, env_providers, deploy_epoch)
    store = _AppSettingStore({EPOCH_KEY: stored, ACK_KEY: ack})
    store.install(monkeypatch)

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        observation = chat_router.observe_byo_config()

    assert observation is not None and observation.deleted_ack == ack
    assert ACK_KEY not in store.rows
    assert len(store.audits) == 1
    row = _audit_row(*store.audits[0])
    assert uuid.UUID(row.pop("id"))
    assert json.loads(row.pop("metadata")) == {
        "reason": reason,
        "previousProviders": previous,
        "currentProviders": current,
    }
    assert row == {
        "actorId": None,
        "actorEmail": None,
        "actorRole": "system",
        "action": "ai.byo-egress-ack.clear",
        "outcome": "success",
        "targetType": "AppSetting",
        "targetId": ACK_KEY,
    }
    assert f"BYO data-egress acknowledgement withdrawn ({reason})" in caplog.text


@pytest.mark.parametrize(
    ("withdrawn", "providers", "reason"),
    [
        pytest.param(ACK_VALUE, (), "byo-disabled", id="no providers"),
        pytest.param("not json", (), "byo-disabled", id="no providers, malformed ack"),
        pytest.param(ACK_VALUE, ("anthropic", "openai"), "provider-change", id="providers differ"),
        pytest.param(ACK_VALUE, ("anthropic",), "config-epoch-change", id="same providers"),
        pytest.param("not json", ("anthropic",), "config-epoch-change", id="malformed ack"),
    ],
)
def test_withdrawal_reason_selection(withdrawn, providers, reason):
    assert chat_router._byo_ack_withdrawal_reason(withdrawn, providers) == reason


def test_first_observation_after_upgrade_retires_a_legacy_ack_with_one_audit(monkeypatch):
    """No epoch row yet (first run): the insert is not a configuration change,
    but the legacy ack (no configEpoch) is void and retired, audited once."""
    _byo_env(monkeypatch, ["anthropic"])
    legacy = _ack(["anthropic"], "v1", config_epoch=None)
    store = _AppSettingStore({ACK_KEY: legacy})
    store.install(monkeypatch)

    first = chat_router.observe_byo_config()
    second = chat_router.observe_byo_config()

    assert first is not None and first.changed is False and first.deleted_ack == legacy
    assert second == chat_router.ByoConfigObservation(
        epoch=first.epoch, changed=False, deleted_ack=None
    )
    assert ACK_KEY not in store.rows
    assert [m["reason"] for m in _audit_metadata(store)] == ["config-epoch-change"]


def test_legacy_ack_is_void_on_read_and_the_read_writes_nothing(monkeypatch):
    """A read whose epoch row records the current configuration refuses an
    ack without configEpoch and runs no observation."""
    _byo_env(monkeypatch, ["anthropic"])
    store = _AppSettingStore({})
    store.install(monkeypatch)
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run for a legacy ack")
    )
    settings = {
        "ai.byo.anthropic.apiKey": STORED_CIPHERTEXT,
        EPOCH_KEY: EPOCH_ROW_ANTHROPIC,
        ACK_KEY: _ack(["anthropic"], hashlib.sha256(VERSION_INPUT_ANTHROPIC).hexdigest(), None),
    }

    with pytest.raises(chat_router.ChatConfigError) as refused:
        chat_router._load_byo_credentials(settings, ("anthropic",))
    assert str(refused.value) == chat_router.BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE
    assert store.connections == 0


def test_bound_ack_with_the_current_configuration_is_accepted_without_writing(monkeypatch):
    store = _acked_store()
    store.install(monkeypatch)
    monkeypatch.setattr(chat_router, "decrypt", lambda _blob: "plain")

    keys, _models = _chat_credentials(monkeypatch, ["anthropic"])

    assert keys == {"anthropic": "plain"}
    assert [label for _conn, label in store.events] == ["READ", "COMMIT"]


def test_read_without_an_epoch_row_observes_then_refuses(monkeypatch):
    """R7: a missing epoch row is "not observed": observe, then refuse, even
    for an ack that names the right token."""
    store = _AppSettingStore({"ai.byo.anthropic.apiKey": STORED_CIPHERTEXT, ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run unobserved")
    )

    with pytest.raises(chat_router.ChatConfigError) as refused:
        _chat_credentials(monkeypatch, ["anthropic"])

    assert str(refused.value) == chat_router.BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE
    assert _stored_config(store)["providers"] == ["anthropic"]
    assert ACK_KEY not in store.rows


def test_read_observation_failure_still_refuses_and_logs_the_class_only(monkeypatch, caplog):
    _byo_env(monkeypatch, ["anthropic", "openai"])
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run for a stale ack")
    )

    def failing_observation():
        raise ConnectionError("database unreachable at db.internal")

    monkeypatch.setattr(chat_router, "observe_byo_config", failing_observation)

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        chat_router._load_byo_credentials(
            {ACK_KEY: ACK_VALUE, EPOCH_KEY: EPOCH_ROW_ANTHROPIC}, ("anthropic", "openai")
        )
    assert "BYO configuration observation failed (ConnectionError)" in caplog.text
    assert "db.internal" not in caplog.text


def test_lock_timeout_rolls_the_observation_back_and_still_refuses(monkeypatch, caplog):
    class LockNotAvailable(Exception):
        pass

    store = _acked_store()
    store.fail_on["ACK_DELETE"] = LockNotAvailable("canceling statement due to lock timeout")
    store.install(monkeypatch)
    before = dict(store.rows)

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        _chat_credentials(monkeypatch, ["anthropic", "openai"])

    assert "BYO configuration observation failed (LockNotAvailable)" in caplog.text
    # The epoch update rolled back with the failed delete: nothing half-done.
    assert store.rows == before
    assert store.audits == []


def test_ack_recorded_under_another_epoch_is_refused_on_read(monkeypatch):
    _byo_env(monkeypatch, ["anthropic"])
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run for a stale ack")
    )
    settings = {
        "ai.byo.anthropic.apiKey": STORED_CIPHERTEXT,
        EPOCH_KEY: _epoch_row(["anthropic"], epoch="e2"),
        ACK_KEY: ACK_VALUE,
    }
    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        chat_router._load_byo_credentials(settings, ("anthropic",))


# --- Scenarios S1 and S2 ----------------------------------------------------------


def test_provider_change_round_trip_does_not_restore_the_ack(monkeypatch):
    """A -> A+B -> A: reverting the provider set must not revive the A ack."""
    monkeypatch.setattr(chat_router, "decrypt", lambda _blob: "plain")
    store = _acked_store()
    store.install(monkeypatch)

    keys, _models = _chat_credentials(monkeypatch, ["anthropic"])
    assert keys == {"anthropic": "plain"}

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        _chat_credentials(monkeypatch, ["anthropic", "openai"])
    assert ACK_KEY not in store.rows

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        _chat_credentials(monkeypatch, ["anthropic"])
    assert [m["reason"] for m in _audit_metadata(store)] == ["provider-change"]


def test_s1_with_deploy_epoch_voids_the_ack_after_an_unobserved_change(monkeypatch):
    """A(d1) acked -> A+B(d2) ran only while the database was down, in
    processes that exited -> A(d3): the stored {A, d1} is not the current
    {A, d3}, so the A ack is retired and the read refused."""
    monkeypatch.setattr(chat_router, "decrypt", lambda _blob: "plain")
    store = _acked_store(deploy_epoch="d1")
    store.install(monkeypatch)

    keys, _models = _chat_credentials(monkeypatch, ["anthropic"], "d1")
    assert keys == {"anthropic": "plain"}

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        _chat_credentials(monkeypatch, ["anthropic"], "d3")
    stored = _stored_config(store)
    assert stored["providers"] == ["anthropic"] and stored["deployEpoch"] == "d3"
    assert stored["epoch"] != EPOCH
    assert ACK_KEY not in store.rows
    assert _audit_metadata(store) == [
        {
            "reason": "config-epoch-change",
            "previousProviders": "anthropic",
            "currentProviders": "anthropic",
        }
    ]

    # Still refused until an admin acknowledges again; nothing more to retire.
    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        _chat_credentials(monkeypatch, ["anthropic"], "d3")
    assert len(store.audits) == 1


def test_s1_without_deploy_epoch_is_closed_once_the_changed_config_is_observed(monkeypatch):
    """No deploy epoch, but an A+B process observed its configuration once
    the database recovered (the retry): the revert to A finds the ack gone."""
    monkeypatch.setattr(chat_router, "decrypt", lambda _blob: "plain")
    store = _acked_store()
    store.install(monkeypatch)

    _byo_env(monkeypatch, ["anthropic", "openai"])
    observation = chat_router.observe_byo_config()
    assert observation is not None and observation.deleted_ack == ACK_VALUE

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        _chat_credentials(monkeypatch, ["anthropic"])
    assert _stored_config(store)["providers"] == ["anthropic"]
    assert ACK_KEY not in store.rows


def test_s1_without_deploy_epoch_and_without_any_observation_is_the_stated_limit(monkeypatch):
    """The documented residual gap: a configuration that ran only while the
    database was down, in processes that all exited, left no trace, and without
    CNA_AI_CONFIG_EPOCH the revert is indistinguishable from no change."""
    monkeypatch.setattr(chat_router, "decrypt", lambda _blob: "plain")
    store = _acked_store()
    store.install(monkeypatch)

    keys, _models = _chat_credentials(monkeypatch, ["anthropic"])

    assert keys == {"anthropic": "plain"}
    assert store.rows[ACK_KEY] == ACK_VALUE


def test_s2_saas_observation_records_no_providers_and_retires_the_ack(monkeypatch):
    store = _acked_store()
    store.install(monkeypatch)
    _byo_env(monkeypatch, None)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.changed is True
    assert _stored_config(store) == {
        "epoch": observation.epoch,
        "providers": [],
        "deployEpoch": None,
    }
    assert ACK_KEY not in store.rows
    assert [m["reason"] for m in _audit_metadata(store)] == ["byo-disabled"]

    # Back to the original BYO configuration: the old ack is gone.
    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        _chat_credentials(monkeypatch, ["anthropic"])


# --- The per-process observer: retry (R6), re-observation (F3), F4 ----------------


# What a committed observe_byo_config() returns; None means no DATABASE_URL.
COMMITTED = chat_router.ByoConfigObservation(epoch=EPOCH, changed=False, deleted_ack=None)


def _recording_sleep(sleeps: list[float], block_after: int | None = None):
    async def sleep(delay: float) -> None:
        sleeps.append(delay)
        if block_after is not None and len(sleeps) >= block_after:
            await asyncio.Event().wait()

    return sleep


async def _until(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail("condition not reached")
        await asyncio.sleep(0.005)


def _scripted(outcomes: list[Exception | None], calls: list[int]):
    """observe_byo_config() stand-in: raises each Exception, commits on None;
    commits after the script ends."""

    def observe():
        calls.append(1)
        outcome = outcomes[len(calls) - 1] if len(calls) <= len(outcomes) else None
        if outcome is not None:
            raise outcome
        return COMMITTED

    return observe


def test_observer_retries_with_backoff_then_re_observes_on_the_interval(monkeypatch, caplog):
    calls: list[int] = []
    monkeypatch.setattr(
        chat_router,
        "observe_byo_config",
        _scripted([ConnectionError("db.internal down")] * 9, calls),
    )
    sleeps: list[float] = []

    async def scenario():
        observer = chat_router.ByoConfigObserver(sleep=_recording_sleep(sleeps, block_after=10))
        observer.start()
        first = await observer.wait_first_attempt(timeout=5)
        await _until(lambda: len(sleeps) == 10)
        await observer.stop()
        return observer, first

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        observer, first = asyncio.run(scenario())

    assert first is False
    assert sleeps == [5, 10, 20, 40, 80, 160, 300, 300, 300, 60]
    assert len(calls) == observer.attempts == 10
    assert observer.observed is True
    assert caplog.text.count("BYO configuration observation failed (ConnectionError)") == 9
    assert "db.internal" not in caplog.text


def test_observer_re_observes_for_the_life_of_the_process(monkeypatch, caplog):
    """F3: a commit no longer ends the task; each commit is followed by the
    60 s interval, and successes log nothing."""
    calls: list[int] = []
    monkeypatch.setattr(chat_router, "observe_byo_config", _scripted([], calls))
    sleeps: list[float] = []

    async def scenario():
        observer = chat_router.ByoConfigObserver(sleep=_recording_sleep(sleeps, block_after=3))
        observer.start()
        first = await observer.wait_first_attempt(timeout=5)
        await _until(lambda: len(sleeps) == 3)
        done_before_stop = observer.task.done()
        await observer.stop()
        return observer, first, done_before_stop

    with caplog.at_level("DEBUG", logger="cna-api.chat"):
        observer, first, done_before_stop = asyncio.run(scenario())

    assert first is True and done_before_stop is False
    assert calls == [1, 1, 1] and sleeps == [60, 60, 60]
    assert observer.observed is True and observer.task.cancelled()
    assert caplog.text == ""


def test_observer_interval_resumes_after_a_failure(monkeypatch):
    calls: list[int] = []
    down = ConnectionError("down")
    monkeypatch.setattr(
        chat_router, "observe_byo_config", _scripted([None, down, down, None, down], calls)
    )
    sleeps: list[float] = []

    async def scenario():
        observer = chat_router.ByoConfigObserver(sleep=_recording_sleep(sleeps, block_after=6))
        observer.start()
        await _until(lambda: len(sleeps) == 6)
        await observer.stop()
        return observer

    observer = asyncio.run(scenario())

    # Commit -> 60 s; failures back off from 5 s; the next commit returns to
    # 60 s and resets the backoff.
    assert sleeps == [60, 5, 10, 60, 5, 60]
    assert observer.attempts == 6 and observer.observed is True


def test_observer_without_a_database_url_keeps_retrying(monkeypatch, caplog):
    """F4: no DATABASE_URL observes nothing, so it is a failed attempt and the
    backoff continues (the web tier's Prisma throws here)."""
    monkeypatch.setattr(chat_router, "DATABASE_URL", "")
    sleeps: list[float] = []

    async def scenario():
        observer = chat_router.ByoConfigObserver(sleep=_recording_sleep(sleeps, block_after=4))
        observer.start()
        first = await observer.wait_first_attempt(timeout=5)
        await _until(lambda: len(sleeps) == 4)
        await observer.stop()
        return observer, first

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        observer, first = asyncio.run(scenario())

    assert first is False
    assert sleeps == [5, 10, 20, 40]
    assert observer.attempts == 4 and observer.observed is False
    assert "observation failed (DATABASE_URL not configured); retry in 5s" in caplog.text


def test_observer_re_fences_an_ack_recorded_by_an_overlapping_byo_replica(monkeypatch):
    """F3: this saas replica has observed; an overlapping BYO replica then
    records its configuration and an admin confirms an ack under it. The next
    re-observation after the interval withdraws that ack."""
    _byo_env(monkeypatch, None)
    store = _AppSettingStore({"ai.byo.anthropic.apiKey": STORED_CIPHERTEXT})
    store.install(monkeypatch)
    sleeps: list[float] = []

    async def scenario():
        gate: asyncio.Queue[None] = asyncio.Queue()

        async def gated_sleep(delay: float) -> None:
            sleeps.append(delay)
            await gate.get()

        observer = chat_router.ByoConfigObserver(sleep=gated_sleep)
        observer.start()
        assert await observer.wait_first_attempt(timeout=5) is True
        await _until(lambda: len(sleeps) == 1)
        assert _stored_config(store)["providers"] == []
        # The BYO replica (another process) re-records its configuration and
        # the admin acknowledges under the new token.
        store.rows[EPOCH_KEY] = _epoch_row(["anthropic"], epoch="byo-replica-token")
        store.rows[ACK_KEY] = _ack(
            ["anthropic"],
            hashlib.sha256(VERSION_INPUT_ANTHROPIC).hexdigest(),
            config_epoch="byo-replica-token",
        )
        gate.put_nowait(None)  # the 60 s interval elapses
        await _until(lambda: len(sleeps) == 2)
        await observer.stop()
        return observer

    observer = asyncio.run(scenario())

    assert sleeps == [60, 60] and observer.attempts == 2
    assert ACK_KEY not in store.rows
    assert _stored_config(store)["providers"] == []
    assert [m["reason"] for m in _audit_metadata(store)] == ["byo-disabled"]


def test_observer_keeps_one_attempt_in_flight_under_a_startup_timeout(monkeypatch, caplog):
    release = threading.Event()
    calls: list[int] = []

    def blocked():
        calls.append(1)
        release.wait(5)
        return COMMITTED

    monkeypatch.setattr(chat_router, "observe_byo_config", blocked)
    sleeps: list[float] = []

    async def scenario():
        observer = chat_router.ByoConfigObserver(sleep=_recording_sleep(sleeps, block_after=1))
        observer.start()
        observer.start()  # a second start is a no-op: one task per observer
        started = time.monotonic()
        try:
            first = await observer.wait_first_attempt(timeout=0.05)
            elapsed = time.monotonic() - started
            # A caller that times out again still starts no second attempt.
            again = await observer.wait_first_attempt(timeout=0.05)
            await asyncio.sleep(0.1)
            in_flight = len(calls)
        finally:
            release.set()
        await _until(lambda: observer.observed)
        await observer.stop()
        return observer, first, again, elapsed, in_flight

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        observer, first, again, elapsed, in_flight = asyncio.run(scenario())

    assert first is False and again is False
    assert elapsed < 2
    assert in_flight == 1
    # The timed-out attempt was not cancelled: it ran to completion and counted.
    assert calls == [1] and observer.attempts == 1 and observer.observed is True
    assert sleeps == [60]
    assert "BYO configuration observation still running after 0.05s" in caplog.text


def test_observer_is_cancelled_at_shutdown(monkeypatch):
    calls: list[int] = []

    def failing():
        calls.append(1)
        raise ConnectionError("database unreachable")

    monkeypatch.setattr(chat_router, "observe_byo_config", failing)

    async def scenario():
        observer = chat_router.ByoConfigObserver(initial_delay=3600)
        observer.start()
        assert await observer.wait_first_attempt(timeout=5) is False
        await observer.stop()
        await asyncio.sleep(0.05)
        return observer

    observer = asyncio.run(scenario())

    assert observer.task is not None and observer.task.cancelled()
    assert calls == [1] and observer.observed is False


def test_observer_stop_during_the_interval_sleep_returns_promptly(monkeypatch):
    """F3: the real 60 s interval sleep is cancelled by stop()."""
    monkeypatch.setattr(chat_router, "observe_byo_config", lambda: COMMITTED)

    async def scenario():
        observer = chat_router.ByoConfigObserver()
        observer.start()
        assert await observer.wait_first_attempt(timeout=5) is True
        await asyncio.sleep(0.05)
        started = time.monotonic()
        drained = await observer.stop()
        return observer, drained, time.monotonic() - started

    observer, drained, elapsed = asyncio.run(scenario())

    assert drained is True and elapsed < 1
    assert observer.attempts == 1 and observer.task.cancelled()


def test_observer_stop_waits_for_the_attempt_in_flight_to_finish(monkeypatch):
    """Review Low (PR #332): stop() cancels the task but waits, without
    cancelling it, for an attempt already in its worker thread."""
    release = threading.Event()
    order: list[str] = []

    def blocked():
        release.wait(5)
        order.append("attempt committed")
        return COMMITTED

    monkeypatch.setattr(chat_router, "observe_byo_config", blocked)

    async def scenario():
        observer = chat_router.ByoConfigObserver()
        observer.start()
        await asyncio.sleep(0.05)
        threading.Timer(0.2, release.set).start()
        drained = await observer.stop(timeout=5)
        order.append("stop returned")
        return observer, drained

    observer, drained = asyncio.run(scenario())

    assert drained is True
    assert order == ["attempt committed", "stop returned"]
    assert observer.task is not None and observer.task.cancelled()
    assert observer.attempts == 1


def test_observer_stop_is_bounded_and_never_cancels_the_attempt(monkeypatch, caplog):
    """Past the bound stop() returns False; the abandoned attempt still runs
    to its end (here a rollback) and its exception never escapes unhandled."""
    release = threading.Event()
    order: list[str] = []

    def blocked_then_rolled_back():
        release.wait(5)
        order.append("attempt rolled back")
        raise ConnectionError("server closed the connection at db.internal")

    monkeypatch.setattr(chat_router, "observe_byo_config", blocked_then_rolled_back)
    unhandled: list[dict] = []

    async def scenario():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
        observer = chat_router.ByoConfigObserver()
        observer.start()
        await asyncio.sleep(0.05)
        started = time.monotonic()
        drained = await observer.stop(timeout=0.1)
        elapsed = time.monotonic() - started
        order.append("stop returned")
        release.set()
        in_flight = observer._in_flight
        assert in_flight is not None
        await asyncio.wait({in_flight}, timeout=5)
        del in_flight
        gc.collect()
        await asyncio.sleep(0)
        return observer, drained, elapsed

    with caplog.at_level("WARNING"):
        observer, drained, elapsed = asyncio.run(scenario())
        gc.collect()

    assert drained is False and elapsed < 2
    assert order == ["stop returned", "attempt rolled back"]
    assert observer.task is not None and observer.task.cancelled()
    assert "BYO configuration observation still running after 0.1s" in caplog.text
    assert unhandled == []
    assert "never retrieved" not in caplog.text
    assert "db.internal" not in caplog.text


def test_observer_stop_without_an_attempt_in_flight_returns_at_once(monkeypatch):
    monkeypatch.setattr(chat_router, "observe_byo_config", lambda: COMMITTED)

    async def scenario():
        observer = chat_router.ByoConfigObserver()
        assert await observer.stop() is True  # never started
        observer.start()
        await _until(lambda: observer.observed)
        return await observer.stop(timeout=0)

    assert asyncio.run(scenario()) is True


def test_s2_retry_records_saas_once_the_database_recovers(monkeypatch):
    """BYO -> saas while the database is down: the first attempts fail, the
    retry records () and retires the BYO ack when the database is back."""
    _byo_env(monkeypatch, None)
    store = _acked_store()
    store.install(monkeypatch)
    real_connection = chat_router.db.connection
    opened = {"n": 0}

    def down_twice(url):
        opened["n"] += 1
        if opened["n"] <= 2:
            raise ConnectionError("database unreachable at db.internal")
        return real_connection(url)

    monkeypatch.setattr(chat_router.db, "connection", down_twice)
    sleeps: list[float] = []

    async def scenario():
        observer = chat_router.ByoConfigObserver(sleep=_recording_sleep(sleeps, block_after=3))
        observer.start()
        await _until(lambda: len(sleeps) == 3)
        await observer.stop()
        return observer

    observer = asyncio.run(scenario())

    assert observer.attempts == 3 and observer.observed is True
    assert sleeps == [5, 10, 60]
    assert _stored_config(store)["providers"] == []
    assert ACK_KEY not in store.rows
    assert [m["reason"] for m in _audit_metadata(store)] == ["byo-disabled"]


@pytest.mark.parametrize(("providers", "deploy_epoch"), INVALID_CONFIGS)
def test_observer_withdraws_under_an_invalid_configuration_and_keeps_observing(
    monkeypatch, caplog, providers, deploy_epoch
):
    """F2 + F3: an invalid configuration withdraws the ack (one config-invalid
    audit), records nothing, counts as committed, is logged once and re-runs
    on the interval; a database failure on that path backs off."""
    _byo_env(monkeypatch, providers, deploy_epoch)
    store = _acked_store()
    epoch_row = store.rows[EPOCH_KEY]
    store.install(monkeypatch)
    real_connection = chat_router.db.connection
    opened = {"n": 0}

    def down_once(url):
        opened["n"] += 1
        if opened["n"] == 1:
            raise ConnectionError("database unreachable")
        return real_connection(url)

    monkeypatch.setattr(chat_router.db, "connection", down_once)
    sleeps: list[float] = []

    async def scenario():
        observer = chat_router.ByoConfigObserver(sleep=_recording_sleep(sleeps, block_after=4))
        observer.start()
        first = await observer.wait_first_attempt(timeout=5)
        await _until(lambda: len(sleeps) == 4)
        await observer.stop()
        return observer, first

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        observer, first = asyncio.run(scenario())

    assert first is False
    assert sleeps == [5, 60, 60, 60]
    assert observer.attempts == 4 and observer.observed is True
    assert ACK_KEY not in store.rows
    # Re-minted once, with the withdrawal; later observations churn nothing.
    _assert_re_minted_for_the_stored_config(store, epoch_row)
    assert [label for _conn, label in store.events].count("EPOCH_UPDATE") == 1
    assert [m["reason"] for m in _audit_metadata(store)] == ["config-invalid"]
    assert caplog.text.count("BYO configuration invalid (ChatConfigError)") == 1
    assert caplog.text.count("observation failed (ConnectionError)") == 1
    assert "bad epoch" not in caplog.text and "not-a-provider" not in caplog.text


# --- The api-tier withdrawal audit row (CORE #318, #327) ---------------------------


def test_retiring_nothing_records_no_audit_row(monkeypatch):
    recorded: list[tuple] = []
    monkeypatch.setattr(
        chat_router, "_record_byo_ack_withdrawal_audit", lambda *args: recorded.append(args)
    )
    _byo_env(monkeypatch, ["anthropic"])
    store = _acked_store()
    store.install(monkeypatch)

    # Same configuration, bound ack: nothing to retire.
    assert chat_router.observe_byo_config().deleted_ack is None
    # No ack row at all, configuration changed: the epoch moves, nothing to audit.
    del store.rows[ACK_KEY]
    _byo_env(monkeypatch, ["anthropic", "openai"])
    assert chat_router.observe_byo_config().deleted_ack is None

    assert recorded == []
    assert store.audits == []


def test_failed_audit_insert_does_not_undo_the_withdrawal(monkeypatch, caplog):
    _byo_env(monkeypatch, ["anthropic", "openai"])
    store = _acked_store()
    store.install(monkeypatch)

    class UndefinedTable(Exception):
        pass

    store.fail_audit = UndefinedTable('relation "AuditEvent" at db.internal does not exist')

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        observation = chat_router.observe_byo_config()

    assert observation is not None and observation.deleted_ack == ACK_VALUE
    assert ACK_KEY not in store.rows
    assert _stored_config(store)["epoch"] == observation.epoch
    assert store.audits == []
    assert "BYO ack withdrawal audit row not recorded (UndefinedTable)" in caplog.text
    assert "db.internal" not in caplog.text
    assert "withdrawn (provider-change)" in caplog.text


def test_failed_audit_connection_does_not_undo_the_withdrawal(monkeypatch, caplog):
    """The audit opens its own connection after the observation committed; a
    pool failure there is swallowed too."""
    _byo_env(monkeypatch, None)
    store = _acked_store()
    store.install(monkeypatch)
    real_connection = chat_router.db.connection
    opened = {"n": 0}

    def second_connection_fails(url):
        opened["n"] += 1
        if opened["n"] > 1:
            raise ConnectionError("pool exhausted at db.internal")
        return real_connection(url)

    monkeypatch.setattr(chat_router.db, "connection", second_connection_fails)

    observation = chat_router.observe_byo_config()

    assert observation is not None and observation.deleted_ack == ACK_VALUE
    assert opened["n"] == 2
    assert ACK_KEY not in store.rows
    assert "BYO ack withdrawal audit row not recorded (ConnectionError)" in caplog.text
    assert "db.internal" not in caplog.text


def test_failed_audit_rolls_back_only_its_own_connection(monkeypatch):
    _byo_env(monkeypatch, ["anthropic", "openai"])
    store = _acked_store()
    store.install(monkeypatch)
    store.fail_audit = RuntimeError("audit table unavailable")

    assert chat_router.observe_byo_config().deleted_ack == ACK_VALUE

    assert store.labels(1)[-1] == "COMMIT"
    assert store.labels(2) == ["AUDIT_TIMEOUT", "AUDIT", "ROLLBACK"]
    assert store.events.index((1, "COMMIT")) < store.events.index((2, "AUDIT"))
    assert ACK_KEY not in store.rows


def test_audit_never_raises_even_if_building_its_metadata_fails(monkeypatch, caplog):
    _byo_env(monkeypatch, ["anthropic", "openai"])
    store = _acked_store()
    store.install(monkeypatch)

    def broken_metadata(*_args):
        raise ValueError("value from db.internal")

    monkeypatch.setattr(chat_router, "_byo_ack_withdrawal_audit_metadata", broken_metadata)

    assert chat_router.observe_byo_config().deleted_ack == ACK_VALUE
    assert ACK_KEY not in store.rows
    assert store.audits == []
    assert "BYO ack withdrawal audit row not recorded (ValueError)" in caplog.text
    assert "db.internal" not in caplog.text


def test_request_path_refuses_and_withdraws_when_the_audit_insert_fails(monkeypatch, caplog):
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run for a stale ack")
    )
    store = _acked_store()
    store.install(monkeypatch)
    store.fail_audit = RuntimeError("audit table unavailable at db.internal")

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        with pytest.raises(chat_router.ChatConfigError) as refused:
            _chat_credentials(monkeypatch, ["anthropic", "openai"])

    assert str(refused.value) == chat_router.BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE
    assert ACK_KEY not in store.rows
    assert "BYO configuration observation failed" not in caplog.text
    assert "BYO ack withdrawal audit row not recorded (RuntimeError)" in caplog.text
    assert "db.internal" not in caplog.text


def test_audit_metadata_from_a_hostile_ack_is_cleaned_and_bounded(monkeypatch):
    """The previous provider list comes from the stored ack: control characters
    (including a JSON \\u0000 escape) become spaces and an over-long value is
    cut at MAX_METADATA_VALUE_LENGTH code points plus the marker, as the web's
    boundString() does, and the row is still written."""
    long_name = "\u00e9" * 600  # multi-byte code points: the cap counts points
    raw_ack = (
        '{"providers":["a\\u0000b","c\\u0001d\\u007fe","'
        + long_name
        + '"],"actorId":"admin-1","acknowledgedAt":"x"}'
    )
    _byo_env(monkeypatch, ["anthropic"])
    store = _AppSettingStore({EPOCH_KEY: EPOCH_ROW_ANTHROPIC, ACK_KEY: raw_ack})
    store.install(monkeypatch)

    assert chat_router.observe_byo_config().deleted_ack == raw_ack

    assert len(store.audits) == 1
    raw_metadata = _audit_row(*store.audits[0])["metadata"]
    assert "\\u0000" not in raw_metadata and "\\u0001" not in raw_metadata
    assert "\\u007f" not in raw_metadata
    metadata = json.loads(raw_metadata)
    previous = metadata["previousProviders"]
    assert previous.startswith("a b,c d e,")
    assert len(previous) == 512 + len("…[truncated]")
    assert previous.endswith("\u00e9…[truncated]")
    assert not any(ord(ch) < 0x20 or ord(ch) == 0x7F for value in metadata.values() for ch in value)
    assert metadata["currentProviders"] == "anthropic"
    assert metadata["reason"] == "provider-change"


def test_withdrawal_audit_row_matches_the_web_tier():
    source = WEB_BYO_CREDENTIALS_TS.read_text(encoding="utf-8")
    assert chat_router.ACK_WITHDRAWN_BY_PROVIDER_CHANGE == _ts_string_const(
        source, "ACK_WITHDRAWN_BY_PROVIDER_CHANGE"
    )
    assert chat_router.ACK_WITHDRAWN_BY_BYO_DISABLED == _ts_string_const(
        source, "ACK_WITHDRAWN_BY_BYO_DISABLED"
    )
    assert chat_router.BYO_ACK_WITHDRAWN_BY_CONFIG_INVALID == _ts_string_const(
        source, "ACK_WITHDRAWN_BY_CONFIG_INVALID"
    )
    assert chat_router.SYSTEM_AUDIT_ROLE == _ts_string_const(source, "SYSTEM_AUDIT_ROLE")

    # The web tier's system withdrawal audit lives in auditSystemWithdrawal(),
    # called by observeByoConfig() for every committed delete (CORE #318).
    observe = source.split("async function observeByoConfig(", 1)[1].split("\n}\n", 1)[0]
    assert observe.count("await auditSystemWithdrawal(") == 2
    body = source.split("async function auditSystemWithdrawal(", 1)[1]
    body = body.split("\n}\n", 1)[0]
    audit = body.split("recordAuditEvent({", 1)[1].split("});", 1)[0]
    action = re.search(r'action: "([^"]+)"', audit)
    assert action and action.group(1) == chat_router.BYO_ACK_CLEAR_AUDIT_ACTION
    target_type = re.search(r'targetType: "([^"]+)"', audit)
    assert target_type and target_type.group(1) == chat_router.BYO_ACK_AUDIT_TARGET_TYPE
    assert "actorRole: SYSTEM_AUDIT_ROLE" in audit
    assert "targetId: BYO_DATA_EGRESS_ACK_KEY" in audit
    assert "actorId: null" in audit and "actorEmail: null" in audit
    assert "outcome" not in audit  # recordAuditEvent defaults it to "success"
    assert chat_router.AUDIT_OUTCOME_SUCCESS == "success"
    metadata = audit.split("metadata: {", 1)[1].split("}", 1)[0]
    ts_keys = re.findall(r"^\s*(\w+)\b", metadata, flags=re.MULTILINE)
    py_keys = list(chat_router._byo_ack_withdrawal_audit_metadata("r", "{}", ()))
    assert ts_keys == py_keys == ["reason", "previousProviders", "currentProviders"]

    # The metadata bounds of boundString() in lib/audit.ts.
    audit_ts = (REPO_ROOT / "apps" / "cna-web" / "lib" / "audit.ts").read_text(encoding="utf-8")
    limit = re.search(r"export const MAX_METADATA_VALUE_LENGTH = (\d+);", audit_ts)
    assert limit and int(limit.group(1)) == chat_router.MAX_METADATA_VALUE_LENGTH
    assert chat_router.TRUNCATION_MARKER == _ts_string_const(audit_ts, "TRUNCATION_MARKER")
    assert 'value.replace(/[\\u0000-\\u001f\\u007f]/g, " ")' in audit_ts
    assert 'points.slice(0, limit).join("") + TRUNCATION_MARKER' in audit_ts
    assert sorted(chat_router._AUDIT_CONTROL_CHARS) == [*range(0x20), 0x7F]
