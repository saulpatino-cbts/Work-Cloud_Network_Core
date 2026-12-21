"""BYO chat settings are fetched and decrypted only for explicitly allowed providers."""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
API_ROOT = REPO_ROOT / "apps" / "cna-api"
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(API_ROOT))

from routers import chat as chat_router  # noqa: E402

ACK_VALUE = (
    '{"actorId":"admin-1","actorEmail":null,'
    '"acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":["anthropic"]}'
)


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
    settings = {
        chat_router.BYO_DATA_EGRESS_ACK_KEY: (
            '{"actorId":"admin-1","acknowledgedAt":"2026-01-02T03:04:05.000Z",'
            '"providers":["openai","anthropic"]}'
        ),
    }

    keys, _models = chat_router._load_byo_credentials(settings, ("openai", "anthropic"))

    assert keys == {"openai": None, "anthropic": None}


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
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "ChatConfigError" in logged
    assert "admin acknowledges" not in logged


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
