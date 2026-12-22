"""BYO chat settings are fetched and decrypted only for explicitly allowed providers."""

import asyncio
import hashlib
import json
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


def _ack(providers: list[str], credential_version: str | None) -> str:
    ack: dict = {
        "actorId": "admin-1",
        "actorEmail": None,
        "acknowledgedAt": "2026-01-02T03:04:05.000Z",
        "providers": providers,
    }
    if credential_version is not None:
        ack["credentialVersion"] = credential_version
    return json.dumps(ack)


ACK_VALUE = _ack(["anthropic"], hashlib.sha256(VERSION_INPUT_ANTHROPIC).hexdigest())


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
        },
        ("anthropic",),
    )

    assert decrypted == ["anthropic-ciphertext"]
    assert keys == {"anthropic": "cleartext-key"}
    assert models == {"anthropic": "claude-test"}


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
    settings = {"ai.byo.anthropic.apiKey": ciphertext}
    if ack is not None:
        settings[chat_router.BYO_DATA_EGRESS_ACK_KEY] = ack

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        chat_router._load_byo_credentials(settings, ("anthropic",))


def test_ack_for_the_same_provider_set_in_any_order_is_accepted(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["openai","anthropic"]')
    monkeypatch.setattr(chat_router, "decrypt", lambda _blob: "plain")
    version = hashlib.sha256(b"anthropic:\nopenai:").hexdigest()
    settings = {chat_router.BYO_DATA_EGRESS_ACK_KEY: _ack(["openai", "anthropic"], version)}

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
            {chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE}, ("anthropic", "openai")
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
        lambda _providers: {"ai.byo.anthropic.apiKey": ciphertext},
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


class _AppSettingStore:
    """In-memory AppSetting table honouring the SQL the chat router issues."""

    def __init__(self, rows: dict[str, str]):
        self.rows = {key: {"value": value, "updatedAt": 1} for key, value in rows.items()}
        self.deletes: list[tuple] = []
        self.timeouts: list[tuple] = []
        self.audit_timeouts: list[tuple] = []
        self.audits: list[tuple] = []
        self.fail_audit: Exception | None = None
        # (connection number, event): each statement, then commit or rollback,
        # as db.connection()'s `with conn:` ends the transaction.
        self.events: list[tuple[int, str]] = []
        self.connections = 0

    def install(self, monkeypatch):
        store = self

        class Cursor:
            rowcount = 0

            def __init__(self, conn_id: int = 0):
                self.conn_id = conn_id

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, params):
                self._result = []
                store.events.append((self.conn_id, query.split(" ", 2)[0]))
                if query.startswith('SELECT key, value FROM "AppSetting" WHERE key = ANY'):
                    self._result = [
                        {"key": key, "value": store.rows[key]["value"]}
                        for key in params[0]
                        if key in store.rows
                    ]
                elif query.startswith("SELECT set_config('lock_timeout'"):
                    store.timeouts.append(params)
                elif query.startswith("SELECT set_config('statement_timeout'"):
                    store.audit_timeouts.append(params)
                elif query.startswith('INSERT INTO "AuditEvent"'):
                    if store.fail_audit is not None:
                        raise store.fail_audit
                    store.audits.append((query, params))
                elif query.startswith('SELECT value, "updatedAt"'):
                    row = store.rows.get(params[0])
                    self._result = [dict(row)] if row else []
                elif query.startswith('DELETE FROM "AppSetting"'):
                    store.deletes.append(params)
                    key, value, updated_at = params
                    row = store.rows.get(key)
                    self.rowcount = 0
                    if row and row["value"] == value and row["updatedAt"] == updated_at:
                        del store.rows[key]
                        self.rowcount = 1
                else:
                    pytest.fail(f"unexpected SQL: {query}")

            def fetchall(self):
                return self._result

            def fetchone(self):
                return self._result[0] if self._result else None

        class Connection:
            def __init__(self):
                store.connections += 1
                self.conn_id = store.connections

            def __enter__(self):
                return self

            def __exit__(self, exc_type, *_args):
                store.events.append((self.conn_id, "ROLLBACK" if exc_type else "COMMIT"))
                return False

            def cursor(self):
                return Cursor(self.conn_id)

        monkeypatch.setattr(chat_router, "DATABASE_URL", "postgresql://test")
        monkeypatch.setattr(chat_router.db, "connection", lambda _url: Connection())


def _chat_credentials(monkeypatch, providers: list[str]):
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", json.dumps(providers))
    configured = chat_router.configured_byo_ai_providers()
    settings = chat_router._load_ai_settings(configured)
    return chat_router._load_byo_credentials(settings, configured)


def test_provider_change_round_trip_does_not_restore_the_ack(monkeypatch):
    """A -> A+B -> A: reverting the provider set must not revive the A ack."""
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setattr(chat_router, "decrypt", lambda _blob: "plain")
    store = _AppSettingStore(
        {
            "ai.byo.anthropic.apiKey": STORED_CIPHERTEXT,
            chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE,
        }
    )
    store.install(monkeypatch)

    keys, _models = _chat_credentials(monkeypatch, ["anthropic"])
    assert keys == {"anthropic": "plain"}

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        _chat_credentials(monkeypatch, ["anthropic", "openai"])
    assert chat_router.BYO_DATA_EGRESS_ACK_KEY not in store.rows

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        _chat_credentials(monkeypatch, ["anthropic"])


def test_withdrawal_is_guarded_by_the_value_and_updated_at_read(monkeypatch):
    """An ack re-recorded between the read and the delete is not deleted."""
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)
    original_fetchone_rows = dict(store.rows[chat_router.BYO_DATA_EGRESS_ACK_KEY])
    # Simulate a concurrent re-record: the row changes after the SELECT.
    real_connection = chat_router.db.connection

    def racing_connection(url):
        conn = real_connection(url)
        real_cursor = conn.cursor

        def cursor():
            cur = real_cursor()
            real_fetchone = cur.fetchone

            def fetchone():
                row = real_fetchone()
                store.rows[chat_router.BYO_DATA_EGRESS_ACK_KEY] = {
                    "value": _ack(["anthropic", "openai"], "v2"),
                    "updatedAt": 2,
                }
                return row

            cur.fetchone = fetchone
            return cur

        conn.cursor = cursor
        return conn

    monkeypatch.setattr(chat_router.db, "connection", racing_connection)

    assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic", "openai")) is False
    assert store.deletes == [
        (chat_router.BYO_DATA_EGRESS_ACK_KEY, original_fetchone_rows["value"], 1)
    ]
    assert chat_router.BYO_DATA_EGRESS_ACK_KEY in store.rows


def test_startup_withdraws_an_ack_for_another_provider_set(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic","openai"]')
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    assert chat_router.withdraw_byo_ack_on_startup() is True
    assert chat_router.BYO_DATA_EGRESS_ACK_KEY not in store.rows


def test_startup_keeps_an_ack_for_the_current_provider_set(monkeypatch):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic"]')
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    assert chat_router.withdraw_byo_ack_on_startup() is False
    assert store.deletes == []


def test_startup_with_invalid_provider_config_withdraws_nothing(monkeypatch, caplog):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["not-a-provider"]')
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    assert chat_router.withdraw_byo_ack_on_startup() is False
    assert chat_router.BYO_DATA_EGRESS_ACK_KEY in store.rows
    assert "not-a-provider" not in caplog.text


@pytest.mark.parametrize(
    ("mode", "providers", "cause"),
    [
        pytest.param("byo-api", '["anthropic","openai"]', "provider-change", id="provider change"),
        pytest.param("saas", '["anthropic"]', "byo-disabled", id="byo disabled"),
    ],
)
def test_withdrawal_log_names_the_cause(monkeypatch, caplog, mode, providers, cause):
    monkeypatch.setenv("CNA_AI_MODE", mode)
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", providers)
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        assert chat_router.withdraw_byo_ack_on_startup() is True
    assert f"BYO data-egress acknowledgement withdrawn ({cause})" in caplog.text


def test_failed_withdrawal_still_refuses_the_chat(monkeypatch, caplog):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic","openai"]')
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run for a stale ack")
    )

    def failing_withdrawal(_providers):
        raise ConnectionError("database unreachable at db.internal")

    monkeypatch.setattr(chat_router, "withdraw_byo_ack_for_changed_providers", failing_withdrawal)

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        chat_router._load_byo_credentials(
            {chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE}, ("anthropic", "openai")
        )
    assert "BYO ack withdrawal failed (ConnectionError)" in caplog.text
    assert "db.internal" not in caplog.text


def test_startup_swallows_a_database_error(monkeypatch, caplog):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setenv("CNA_BYO_AI_PROVIDERS", '["anthropic"]')
    monkeypatch.setattr(chat_router, "DATABASE_URL", "postgresql://test")

    def unreachable(_url):
        raise ConnectionError("database unreachable at db.internal")

    monkeypatch.setattr(chat_router.db, "connection", unreachable)

    assert chat_router.withdraw_byo_ack_on_startup() is False
    assert "BYO ack startup provider check skipped (ConnectionError)" in caplog.text
    assert "db.internal" not in caplog.text


def _rebinding_connection(monkeypatch, store, rebinds: int):
    """Rebind the ack (new value and updatedAt, same providers) after each of
    the first ``rebinds`` reads, as the re-encrypt job does between the
    withdrawal's SELECT and its guarded DELETE."""
    real_connection = chat_router.db.connection
    reads = {"n": 0}

    def racing_connection(url):
        conn = real_connection(url)
        real_cursor = conn.cursor

        def cursor():
            cur = real_cursor()
            real_fetchone = cur.fetchone

            def fetchone():
                row = real_fetchone()
                if row and reads["n"] < rebinds:
                    reads["n"] += 1
                    store.rows[chat_router.BYO_DATA_EGRESS_ACK_KEY] = {
                        "value": _ack(["anthropic"], f"rebound-{reads['n']}"),
                        "updatedAt": 1 + reads["n"],
                    }
                return row

            cur.fetchone = fetchone
            return cur

        conn.cursor = cursor
        return conn

    monkeypatch.setattr(chat_router.db, "connection", racing_connection)


def test_withdrawal_retries_after_a_concurrent_rebind(monkeypatch, caplog):
    """A rebind between the read and the delete must not let a changed-provider
    ack survive: the zero-row delete re-reads and retries (PR #305 review)."""
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)
    _rebinding_connection(monkeypatch, store, rebinds=1)

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic", "openai")) is True
    assert chat_router.BYO_DATA_EGRESS_ACK_KEY not in store.rows
    assert len(store.deletes) == 2
    assert "withdrawn (provider-change)" in caplog.text


def test_withdrawal_retries_are_bounded(monkeypatch, caplog):
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)
    _rebinding_connection(monkeypatch, store, rebinds=chat_router.BYO_ACK_WITHDRAW_ATTEMPTS)

    assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic", "openai")) is False
    assert len(store.deletes) == chat_router.BYO_ACK_WITHDRAW_ATTEMPTS == 3
    assert "gave up after 3 attempts" in caplog.text


def test_withdrawal_sets_local_lock_and_statement_timeouts(monkeypatch):
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic", "openai")) is True
    assert store.timeouts == [("5000ms", "5000ms")]
    assert chat_router.BYO_ACK_LOCK_TIMEOUT_MS == chat_router.BYO_ACK_STATEMENT_TIMEOUT_MS == 5_000


def test_withdrawal_lock_timeout_still_refuses_the_chat(monkeypatch, caplog):
    """A lock_timeout error from the DELETE fails the withdrawal, not the request."""
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)
    real_connection = chat_router.db.connection

    class LockNotAvailable(Exception):
        pass

    def locked_connection(url):
        conn = real_connection(url)
        real_cursor = conn.cursor

        def cursor():
            cur = real_cursor()
            real_execute = cur.execute

            def execute(query, params):
                if query.startswith('DELETE FROM "AppSetting"'):
                    raise LockNotAvailable("canceling statement due to lock timeout")
                return real_execute(query, params)

            cur.execute = execute
            return cur

        conn.cursor = cursor
        return conn

    monkeypatch.setattr(chat_router.db, "connection", locked_connection)

    with pytest.raises(chat_router.ChatConfigError, match="admin acknowledges"):
        _chat_credentials(monkeypatch, ["anthropic", "openai"])
    assert "BYO ack withdrawal failed (LockNotAvailable)" in caplog.text


def test_bounded_startup_check_times_out_without_blocking(monkeypatch, caplog):
    release = threading.Event()

    def blocked():
        release.wait(5)
        return True

    monkeypatch.setattr(chat_router, "withdraw_byo_ack_on_startup", blocked)

    async def startup():
        started = time.monotonic()
        try:
            result = await chat_router.withdraw_byo_ack_on_startup_bounded(timeout=0.05)
            # Measured before the blocked worker thread is released.
            return result, time.monotonic() - started
        finally:
            release.set()

    result, elapsed = asyncio.run(startup())
    assert result is False
    assert elapsed < 2
    assert "BYO ack startup provider check timed out after 0.05s" in caplog.text


def test_bounded_startup_check_returns_the_result(monkeypatch):
    monkeypatch.setattr(chat_router, "withdraw_byo_ack_on_startup", lambda: True)
    assert asyncio.run(chat_router.withdraw_byo_ack_on_startup_bounded()) is True


# --- Api-tier withdrawal audit row (CORE #318) ---------------------------------

WEB_BYO_CREDENTIALS_TS = REPO_ROOT / "apps" / "cna-web" / "lib" / "ai-byo-credentials.ts"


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


@pytest.mark.parametrize(
    ("ack_providers", "current", "reason", "previous", "current_csv"),
    [
        pytest.param(
            ["openai", "anthropic"],
            ("anthropic",),
            "provider-change",
            "anthropic,openai",
            "anthropic",
            id="provider change",
        ),
        pytest.param(["anthropic"], (), "byo-disabled", "anthropic", "", id="byo disabled"),
        pytest.param(
            ["anthropic"],
            ("openai", "anthropic", "openai"),
            "provider-change",
            "anthropic",
            "anthropic,openai",
            id="current providers unique and sorted",
        ),
    ],
)
def test_withdrawal_records_one_audit_row(
    monkeypatch, caplog, ack_providers, current, reason, previous, current_csv
):
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: _ack(ack_providers, "v1")})
    store.install(monkeypatch)

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        assert chat_router.withdraw_byo_ack_for_changed_providers(current) is True

    assert chat_router.BYO_DATA_EGRESS_ACK_KEY not in store.rows
    assert len(store.audits) == 1
    row = _audit_row(*store.audits[0])
    assert uuid.UUID(row.pop("id"))
    assert json.loads(row.pop("metadata")) == {
        "reason": reason,
        "previousProviders": previous,
        "currentProviders": current_csv,
    }
    assert row == {
        "actorId": None,
        "actorEmail": None,
        "actorRole": "system",
        "action": "ai.byo-egress-ack.clear",
        "outcome": "success",
        "targetType": "AppSetting",
        "targetId": chat_router.BYO_DATA_EGRESS_ACK_KEY,
    }
    # Its own transaction, bounded like the withdrawal; the log line stays.
    assert store.audit_timeouts == [("5000ms",)]
    assert f"BYO data-egress acknowledgement withdrawn ({reason})" in caplog.text


def test_withdrawal_that_deletes_nothing_records_no_audit_row(monkeypatch):
    recorded: list[tuple] = []
    monkeypatch.setattr(
        chat_router, "_record_byo_ack_withdrawal_audit", lambda *args: recorded.append(args)
    )
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    # Same provider set: nothing to withdraw.
    assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic",)) is False
    # No ack row at all.
    del store.rows[chat_router.BYO_DATA_EGRESS_ACK_KEY]
    assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic", "openai")) is False
    # Every guarded delete lost the race.
    store.rows[chat_router.BYO_DATA_EGRESS_ACK_KEY] = {"value": ACK_VALUE, "updatedAt": 1}
    _rebinding_connection(monkeypatch, store, rebinds=chat_router.BYO_ACK_WITHDRAW_ATTEMPTS)
    assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic", "openai")) is False

    assert recorded == []
    assert store.audits == []


def test_failed_audit_insert_does_not_undo_the_withdrawal(monkeypatch, caplog):
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    class UndefinedTable(Exception):
        pass

    store.fail_audit = UndefinedTable('relation "AuditEvent" at db.internal does not exist')

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic", "openai")) is True

    assert chat_router.BYO_DATA_EGRESS_ACK_KEY not in store.rows
    assert store.audits == []
    assert "BYO ack withdrawal audit row not recorded (UndefinedTable)" in caplog.text
    assert "db.internal" not in caplog.text
    assert "withdrawn (provider-change)" in caplog.text


def test_failed_audit_connection_does_not_undo_the_withdrawal(monkeypatch, caplog):
    """The audit opens its own connection after the delete committed; a pool
    failure there is swallowed too."""
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)
    real_connection = chat_router.db.connection
    opened = {"n": 0}

    def second_connection_fails(url):
        opened["n"] += 1
        if opened["n"] > 1:
            raise ConnectionError("pool exhausted at db.internal")
        return real_connection(url)

    monkeypatch.setattr(chat_router.db, "connection", second_connection_fails)

    assert chat_router.withdraw_byo_ack_for_changed_providers(()) is True
    assert opened["n"] == 2
    assert chat_router.BYO_DATA_EGRESS_ACK_KEY not in store.rows
    assert "BYO ack withdrawal audit row not recorded (ConnectionError)" in caplog.text
    assert "db.internal" not in caplog.text


def _ts_string_const(source: str, name: str) -> str:
    match = re.search(rf'export const {name} = "([^"]*)";', source)
    assert match, f"{name} not found in {WEB_BYO_CREDENTIALS_TS.name}"
    return match.group(1)


def test_withdrawal_audit_row_matches_the_web_tier():
    source = WEB_BYO_CREDENTIALS_TS.read_text(encoding="utf-8")
    assert chat_router.ACK_WITHDRAWN_BY_PROVIDER_CHANGE == _ts_string_const(
        source, "ACK_WITHDRAWN_BY_PROVIDER_CHANGE"
    )
    assert chat_router.ACK_WITHDRAWN_BY_BYO_DISABLED == _ts_string_const(
        source, "ACK_WITHDRAWN_BY_BYO_DISABLED"
    )
    assert chat_router.SYSTEM_AUDIT_ROLE == _ts_string_const(source, "SYSTEM_AUDIT_ROLE")

    body = source.split("async function withdrawAckRowIfProvidersChanged(", 1)[1]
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
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: raw_ack})
    store.install(monkeypatch)

    assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic",)) is True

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


def test_audit_never_raises_even_if_building_its_metadata_fails(monkeypatch, caplog):
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    def broken_metadata(*_args):
        raise ValueError("value from db.internal")

    monkeypatch.setattr(chat_router, "_byo_ack_withdrawal_audit_metadata", broken_metadata)

    assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic", "openai")) is True
    assert chat_router.BYO_DATA_EGRESS_ACK_KEY not in store.rows
    assert store.audits == []
    assert "BYO ack withdrawal audit row not recorded (ValueError)" in caplog.text
    assert "db.internal" not in caplog.text


def test_delete_commits_before_the_audit_insert_on_another_connection(monkeypatch):
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)

    assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic", "openai")) is True

    delete_conn = next(conn for conn, event in store.events if event == "DELETE")
    insert_conn = next(conn for conn, event in store.events if event == "INSERT")
    assert delete_conn != insert_conn
    delete_commit = store.events.index((delete_conn, "COMMIT"))
    insert_at = store.events.index((insert_conn, "INSERT"))
    assert delete_commit < insert_at
    assert store.events[-1] == (insert_conn, "COMMIT")
    assert all(event != "ROLLBACK" for _conn, event in store.events)


def test_failed_audit_rolls_back_only_its_own_connection(monkeypatch):
    store = _AppSettingStore({chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE})
    store.install(monkeypatch)
    store.fail_audit = RuntimeError("audit table unavailable")

    assert chat_router.withdraw_byo_ack_for_changed_providers(("anthropic", "openai")) is True

    delete_conn = next(conn for conn, event in store.events if event == "DELETE")
    insert_conn = next(conn for conn, event in store.events if event == "INSERT")
    assert (delete_conn, "COMMIT") in store.events
    assert store.events[-1] == (insert_conn, "ROLLBACK")
    assert store.events.index((delete_conn, "COMMIT")) < store.events.index((insert_conn, "INSERT"))


def test_request_path_refuses_and_withdraws_when_the_audit_insert_fails(monkeypatch, caplog):
    monkeypatch.setenv("CNA_AI_MODE", "byo-api")
    monkeypatch.setattr(
        chat_router, "decrypt", lambda _blob: pytest.fail("decrypt must not run for a stale ack")
    )
    store = _AppSettingStore(
        {
            "ai.byo.anthropic.apiKey": STORED_CIPHERTEXT,
            chat_router.BYO_DATA_EGRESS_ACK_KEY: ACK_VALUE,
        }
    )
    store.install(monkeypatch)
    store.fail_audit = RuntimeError("audit table unavailable at db.internal")

    with caplog.at_level("WARNING", logger="cna-api.chat"):
        with pytest.raises(chat_router.ChatConfigError) as refused:
            _chat_credentials(monkeypatch, ["anthropic", "openai"])

    assert str(refused.value) == chat_router.BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE
    assert chat_router.BYO_DATA_EGRESS_ACK_KEY not in store.rows
    assert "BYO ack withdrawal failed" not in caplog.text
    assert "BYO ack withdrawal audit row not recorded (RuntimeError)" in caplog.text
    assert "db.internal" not in caplog.text
