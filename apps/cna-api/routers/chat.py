"""Chat router — grounded copilot Q&A per engagement (Phase G).

Stateless: each POST loads the engagement's persisted Finding rows,
MetricRecord summary and latest discovery topology from Postgres, builds a
GroundingContext, and asks cna.ai_engine.chat_agent.GroundedChatAgent for an
answer over that context only. No conversation state is stored server-side —
the client resends the full message list each turn.

The active AI engine follows the same AppSetting 'ai.activeEngine' switch
the web tier uses (apps/cna-web/lib/ai-engine.ts). In bring-your-own mode
(CNA_AI_MODE=byo-api) the admin-entered Anthropic/OpenAI keys are read from
the same table (ai.byo.<provider>.apiKey, AES-256-GCM blobs written by
lib/crypto.ts) and decrypted here with cna.core.credential_crypto. Keys never
leave this process and are never logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

# Ensure the repo root is on the path so `cna` package is importable.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from cna.ai_engine.chat_agent import (
    MODE_BYO_API,
    ChatConfigError,
    GroundedChatAgent,
    build_grounding_context,
    configured_byo_ai_providers,
    resolve_ai_mode,
    validate_byo_ai_providers,
)
from cna.api_errors import sanitize_downstream_error
from cna.api_status import Outcome, status_for
from cna.core.credential_crypto import CredentialCryptoError, decrypt

logger = logging.getLogger("cna-api.chat")

import db  # noqa: E402, I001 — apps/cna-api is on sys.path (see main.py)

DATABASE_URL = os.environ.get("DATABASE_URL", "")

# Keep in sync with apps/cna-web/lib/ai-engine.ts AI_ENGINE_SETTING_KEY and
# lib/ai-byo-credentials.ts byoSettingKey()
AI_ENGINE_SETTING_KEY = "ai.activeEngine"

# Keep in sync with apps/cna-web/lib/ai-byo-credentials.ts
# BYO_DATA_EGRESS_ACK_KEY (CORE #179, F-01). In byo-api mode no completion runs
# until an admin has recorded that the customer accepts sending assessment data
# to the third-party provider.
BYO_DATA_EGRESS_ACK_KEY = "ai.byo.dataEgressAck"
BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE = (
    "Bring-your-own AI is blocked until an admin acknowledges on the AI Engine page that "
    "assessment data (customer organisation and engagement names, tenant and subscription ids, "
    "network ranges, public IPs, firewall rules, findings, and document excerpts) will be sent "
    "to the selected third-party provider. "
    "Saving or clearing a key, or changing the enabled providers, requires a new acknowledgement."
)

# Log line for configuration refusals: the exception class name only (CORE #179, F-13).
CHAT_NOT_CONFIGURED_LOG = "chat refused: AI engine not configured (%s)"
# Marks a 503 as an engine configuration refusal (CORE #179, PR #305 review),
# so the web tier can tell it apart from a retryable 503 such as a busy
# database pool (which carries Retry-After). Must match CHAT_REFUSAL_HEADER /
# CHAT_CONFIG_REFUSAL in apps/cna-web/app/api/engagements/[id]/chat/route.ts.
CHAT_REFUSAL_HEADER = "X-CNA-Refusal"
CHAT_CONFIG_REFUSAL = "engine-configuration"


def _byo_setting_key(provider: str, field: str) -> str:
    return f"ai.byo.{provider}.{field}"


MAX_MESSAGES = 30
MAX_MESSAGE_CHARS = 4000

router = APIRouter(prefix="/chat", tags=["chat"])


def _config_refusal(reason: Exception | str) -> HTTPException:
    """503 for an operator configuration problem, explicitly marked as one."""
    return HTTPException(
        status_code=status_for(Outcome.NOT_CONFIGURED),
        detail=str(reason),
        headers={CHAT_REFUSAL_HEADER: CHAT_CONFIG_REFUSAL},
    )


def _get_db():
    # Pooled connection with ``with conn:`` transaction semantics (T-704).
    return db.connection(DATABASE_URL)


class ChatMessage(BaseModel):
    role: str  # "user" | "assistant" | "system" (system turns are ignored)
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(default_factory=list)


def _load_findings(engagement_id: str) -> list[dict]:
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, title, severity, category, description,
                          "trafficDirection", region, "resourceType",
                          "estCostImpact", "credentialId"
                   FROM "Finding" WHERE "engagementId" = %s""",
                (engagement_id,),
            )
            rows = cur.fetchall()
    return [dict(row) for row in rows]


def _load_stat_summary(engagement_id: str) -> dict:
    """Compact rollups from MetricRecord rows (Phase C) for the prompt."""
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT "trafficDirection", severity,
                          SUM("findingCount") AS findings,
                          SUM("estMonthlyCostImpact") AS cost
                   FROM "MetricRecord" WHERE "engagementId" = %s
                   GROUP BY "trafficDirection", severity""",
                (engagement_id,),
            )
            rows = cur.fetchall()

    by_direction: dict[str, int] = {}
    by_severity: dict[str, int] = {}
    total_cost = 0.0
    for row in rows:
        direction = row["trafficDirection"] or "unclassified"
        severity = row["severity"] or "UNKNOWN"
        count = int(row["findings"] or 0)
        by_direction[direction] = by_direction.get(direction, 0) + count
        by_severity[severity] = by_severity.get(severity, 0) + count
        total_cost += float(row["cost"] or 0.0)

    if not rows:
        return {}
    return {
        "findings_by_traffic_direction": by_direction,
        "findings_by_severity": by_severity,
        "total_est_monthly_cost_impact_usd [VERIFY]": round(total_cost, 2),
    }


def _load_topology_classification(engagement_id: str) -> tuple[str | None, str | None]:
    """Classify the latest discovery topology. Best effort — (None, None)
    when no checkpoint exists or parsing fails."""
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT "topologyJson" FROM "DiscoveryJob"
                   WHERE "engagementId" = %s AND "topologyJson" IS NOT NULL
                   ORDER BY "updatedAt" DESC LIMIT 1""",
                (engagement_id,),
            )
            row = cur.fetchone()
    if not row or not row["topologyJson"]:
        return None, None
    try:
        from cna.core.topology_schema import AzureTopology
        from cna.modules.network.analysis.topology_classifier import classify_topology

        classification = classify_topology(AzureTopology.model_validate_json(row["topologyJson"]))
        return classification.pattern, classification.rationale
    except Exception as exc:  # noqa: BLE001 — grounding metadata only, never fatal
        logger.warning("topology classify failed for %s: %s", engagement_id, exc)
        return None, None


def _load_ai_settings(byo_providers: tuple[str, ...] = ()) -> dict[str, str]:
    """Read the engine switch and BYO provider settings in one round trip.

    Only allowlisted BYO rows are retrieved. Empty on DB failure — the agent
    then reports missing configuration; invalid provider env is checked first.
    """
    allowed_providers: tuple[str, ...] = ()
    if resolve_ai_mode() == MODE_BYO_API:
        allowed_providers = configured_byo_ai_providers()
        requested_providers = validate_byo_ai_providers(byo_providers)
        if requested_providers != allowed_providers:
            raise ChatConfigError("BYO provider configuration must match CNA_BYO_AI_PROVIDERS.")
    setting_keys = [AI_ENGINE_SETTING_KEY]
    for provider in allowed_providers:
        setting_keys.extend(
            (_byo_setting_key(provider, "apiKey"), _byo_setting_key(provider, "model"))
        )
    if allowed_providers:
        setting_keys.append(BYO_DATA_EGRESS_ACK_KEY)
    try:
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT key, value FROM "AppSetting" WHERE key = ANY(%s)',
                    (setting_keys,),
                )
                rows = cur.fetchall()
        return {row["key"]: row["value"] for row in rows if row.get("value")}
    except Exception:  # noqa: BLE001 — setting read must never block chat
        logger.warning("AppSetting read failed; resolving AI engine from env only")
        return {}


def _byo_credential_version_input(settings: dict[str, str], providers: tuple[str, ...]) -> str:
    """Canonical input of the credential version: ``<provider>:<encrypted blob>``
    lines, joined by newlines, for the unique sorted providers (blob stripped,
    missing key = empty blob). Must produce the same string as
    apps/cna-web/lib/ai-byo-credentials.ts byoCredentialVersionInput(); both
    test suites pin the same canonical strings."""
    return "\n".join(
        f"{provider}:{(settings.get(_byo_setting_key(provider, 'apiKey')) or '').strip()}"
        for provider in sorted(set(providers))
    )


def _byo_credential_version(settings: dict[str, str], providers: tuple[str, ...]) -> str:
    """Fingerprint of the stored key blobs an ack covers: SHA-256 hex of
    _byo_credential_version_input()."""
    return hashlib.sha256(
        _byo_credential_version_input(settings, providers).encode("utf-8")
    ).hexdigest()


def _byo_acked_provider_list(raw: str | None) -> list[str] | None:
    """The ack's provider list, sorted (duplicates kept); None when the ack or
    its list is malformed. Mirrors ackedProviderList() in
    apps/cna-web/lib/ai-byo-credentials.ts."""
    if not raw or not raw.strip():
        return None
    try:
        ack = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(ack, dict):
        return None
    acked = ack.get("providers")
    if not isinstance(acked, list) or not all(isinstance(item, str) for item in acked):
        return None
    return sorted(acked)


def _byo_ack_provider_set_changed(raw: str | None, providers: tuple[str, ...]) -> bool:
    """True when ``raw`` is an ack with a well-formed provider list that is not
    the current set (compared as _byo_data_egress_acknowledged() does). An
    unparsable ack is not "changed": it never validates anyway. Must agree with
    apps/cna-web/lib/ai-byo-credentials.ts byoAckProviderSetChanged(); both test
    suites pin the same vectors."""
    acked = _byo_acked_provider_list(raw)
    return acked is not None and acked != sorted(set(providers))


# Bounds on the ack withdrawal (PR #305 review): a held row lock or a slow
# statement fails the withdrawal instead of blocking a chat request or startup.
# Same values as BYO_ACK_LOCK_TIMEOUT_MS / BYO_ACK_STATEMENT_TIMEOUT_MS in
# apps/cna-web/lib/ai-byo-credentials.ts.
BYO_ACK_LOCK_TIMEOUT_MS = 5_000
BYO_ACK_STATEMENT_TIMEOUT_MS = 5_000
# Guarded-delete attempts while the ack keeps changing under the withdrawal
# (for example a re-encrypt rebind) but still names another provider set.
# Same as BYO_ACK_WITHDRAW_ATTEMPTS on the web tier.
BYO_ACK_WITHDRAW_ATTEMPTS = 3
# Overall bound on the startup check, so startup always proceeds.
BYO_ACK_STARTUP_TIMEOUT_SECONDS = 10.0

# Audit row for an api-tier withdrawal (CORE #318): the same row the web tier's
# withdrawAckRowIfProvidersChanged() records, so a withdrawal is audited
# whichever tier deletes the ack first. Keep in sync with
# ACK_WITHDRAWN_BY_PROVIDER_CHANGE / ACK_WITHDRAWN_BY_BYO_DISABLED /
# SYSTEM_AUDIT_ROLE in apps/cna-web/lib/ai-byo-credentials.ts and the
# "ai.byo-egress-ack.clear" action in apps/cna-web/lib/audit.ts.
ACK_WITHDRAWN_BY_PROVIDER_CHANGE = "provider-change"
ACK_WITHDRAWN_BY_BYO_DISABLED = "byo-disabled"
SYSTEM_AUDIT_ROLE = "system"
BYO_ACK_CLEAR_AUDIT_ACTION = "ai.byo-egress-ack.clear"
AUDIT_OUTCOME_SUCCESS = "success"
BYO_ACK_AUDIT_TARGET_TYPE = "AppSetting"
BYO_ACK_AUDIT_INSERT_SQL = (
    'INSERT INTO "AuditEvent"'
    ' (id, "actorId", "actorEmail", "actorRole", action, outcome,'
    ' "targetType", "targetId", metadata)'
    " VALUES (%s, NULL, NULL, %s, %s, %s, %s, %s, %s::jsonb)"
)
# Metadata value bounds, as boundString() applies them in
# apps/cna-web/lib/audit.ts: control characters become a space and a value is
# capped at MAX_METADATA_VALUE_LENGTH code points plus TRUNCATION_MARKER. The
# previous provider list comes from the stored ack, so it is not trusted.
MAX_METADATA_VALUE_LENGTH = 512
TRUNCATION_MARKER = "…[truncated]"
_AUDIT_CONTROL_CHARS = dict.fromkeys((*range(0x20), 0x7F), " ")


def _bound_audit_value(value: str) -> str:
    """Mirror of boundString(value, MAX_METADATA_VALUE_LENGTH) in
    apps/cna-web/lib/audit.ts. A Python str is indexed by code point, as
    Array.from() splits it there."""
    safe = value.translate(_AUDIT_CONTROL_CHARS)
    if len(safe) <= MAX_METADATA_VALUE_LENGTH:
        return safe
    return safe[:MAX_METADATA_VALUE_LENGTH] + TRUNCATION_MARKER


def _byo_ack_withdrawal_audit_metadata(
    reason: str, withdrawn_value: str, providers: tuple[str, ...]
) -> dict[str, str]:
    """Metadata of the withdrawal audit row, computed as the web tier does:
    previousProviders is ackedProviderList() (sorted, duplicates kept) and
    currentProviders is ackProviders() (unique, sorted), both comma-joined,
    and every value bounded by _bound_audit_value(). Provider ids are not
    secret."""
    metadata = {
        "reason": reason,
        "previousProviders": ",".join(_byo_acked_provider_list(withdrawn_value) or []),
        "currentProviders": ",".join(sorted(set(providers))),
    }
    return {key: _bound_audit_value(value) for key, value in metadata.items()}


def _record_byo_ack_withdrawal_audit(
    reason: str, withdrawn_value: str, providers: tuple[str, ...]
) -> bool:
    """Best effort, like the web tier's recordAuditEvent(): runs after the
    withdrawal committed, synchronously (so the row is not lost to a shutdown
    racing a background task), in its own transaction, and never raises — a
    lost audit row must not undo or fail the withdrawal. Logs only the
    exception class name. Returns whether the row was written.

    Time bound: the INSERT runs under SET LOCAL statement_timeout
    (BYO_ACK_STATEMENT_TIMEOUT_MS). Waiting for a pooled connection is bounded
    separately by CNA_DB_POOL_TIMEOUT_SECONDS (db.POOL_TIMEOUT_SECONDS); opening
    a new connection and the COMMIT are not bounded by either. On startup the
    whole check is abandoned after BYO_ACK_STARTUP_TIMEOUT_SECONDS; on a chat
    request nothing else bounds it."""
    try:
        metadata = _byo_ack_withdrawal_audit_metadata(reason, withdrawn_value, providers)
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (f"{BYO_ACK_STATEMENT_TIMEOUT_MS}ms",),
                )
                cur.execute(
                    BYO_ACK_AUDIT_INSERT_SQL,
                    (
                        str(uuid.uuid4()),
                        SYSTEM_AUDIT_ROLE,
                        BYO_ACK_CLEAR_AUDIT_ACTION,
                        AUDIT_OUTCOME_SUCCESS,
                        BYO_ACK_AUDIT_TARGET_TYPE,
                        BYO_DATA_EGRESS_ACK_KEY,
                        json.dumps(metadata),
                    ),
                )
        return True
    except Exception as exc:  # noqa: BLE001 — the audit row never fails the withdrawal
        logger.warning("BYO ack withdrawal audit row not recorded (%s)", type(exc).__name__)
        return False


def withdraw_byo_ack_for_changed_providers(providers: tuple[str, ...]) -> bool:
    """Delete the ack row when its provider list is not ``providers`` (CORE #179,
    PR #305 review), so a provider change is a durable withdrawal: A -> A+B -> A
    does not bring the A ack back. Guarded by the value and updatedAt just read,
    so an ack recorded or rebound in between is never deleted blindly. A guarded
    delete that matched nothing re-reads the ack and retries, up to
    BYO_ACK_WITHDRAW_ATTEMPTS, while it still names another provider set (a
    re-encrypt rebind changes the value but not the providers). The transaction
    is bounded by local lock and statement timeouts. Returns whether a row was
    deleted; a deletion is then audited (best effort, CORE #318). Mirrors the
    web tier's withdrawAckRowIfProvidersChanged()."""
    if not DATABASE_URL:
        return False
    deleted = False
    withdrawn_value = ""
    with _get_db() as conn:
        with conn.cursor() as cur:
            # set_config(..., true) is SET LOCAL: it ends with this transaction.
            cur.execute(
                "SELECT set_config('lock_timeout', %s, true),"
                " set_config('statement_timeout', %s, true)",
                (f"{BYO_ACK_LOCK_TIMEOUT_MS}ms", f"{BYO_ACK_STATEMENT_TIMEOUT_MS}ms"),
            )
            for _attempt in range(BYO_ACK_WITHDRAW_ATTEMPTS):
                cur.execute(
                    'SELECT value, "updatedAt" FROM "AppSetting" WHERE key = %s',
                    (BYO_DATA_EGRESS_ACK_KEY,),
                )
                row = cur.fetchone()
                if not row or not _byo_ack_provider_set_changed(row["value"], providers):
                    return False
                cur.execute(
                    'DELETE FROM "AppSetting" WHERE key = %s AND value = %s AND "updatedAt" = %s',
                    (BYO_DATA_EGRESS_ACK_KEY, row["value"], row["updatedAt"]),
                )
                if cur.rowcount > 0:
                    deleted = True
                    withdrawn_value = row["value"]
                    break
            else:
                logger.warning(
                    "BYO ack withdrawal gave up after %d attempts: the ack kept changing",
                    BYO_ACK_WITHDRAW_ATTEMPTS,
                )
    if deleted:
        reason = ACK_WITHDRAWN_BY_PROVIDER_CHANGE if providers else ACK_WITHDRAWN_BY_BYO_DISABLED
        # The delete has committed. The log line stays; the audit row is the
        # same ai.byo-egress-ack.clear row the web tier writes (CORE #318), so
        # the trail is complete when the api tier withdraws first. Best effort.
        logger.warning("BYO data-egress acknowledgement withdrawn (%s)", reason)
        _record_byo_ack_withdrawal_audit(reason, withdrawn_value, providers)
    return deleted


def withdraw_byo_ack_on_startup() -> bool:
    """Startup check (main.py lifespan): withdraw an ack recorded for another
    provider set, so a provider change withdraws it even if no chat reads it
    before a revert. saas mode has no BYO providers. Best effort: an invalid
    CNA_BYO_AI_PROVIDERS or a database error withdraws nothing and is logged
    by class name only."""
    try:
        providers = configured_byo_ai_providers() if resolve_ai_mode() == MODE_BYO_API else ()
        return withdraw_byo_ack_for_changed_providers(providers)
    except Exception as exc:  # noqa: BLE001 — never blocks startup
        logger.warning("BYO ack startup provider check skipped (%s)", type(exc).__name__)
        return False


async def withdraw_byo_ack_on_startup_bounded(timeout: float | None = None) -> bool:
    """withdraw_byo_ack_on_startup() off the event loop and bounded by
    ``timeout`` (PR #305 review), so startup always proceeds. A timed-out check
    is abandoned, not cancelled: its own lock and statement timeouts end it, and
    the next ack read withdraws a stale ack anyway."""
    if timeout is None:
        timeout = BYO_ACK_STARTUP_TIMEOUT_SECONDS
    try:
        return await asyncio.wait_for(asyncio.to_thread(withdraw_byo_ack_on_startup), timeout)
    except TimeoutError:
        logger.warning("BYO ack startup provider check timed out after %gs", timeout)
        return False


def _byo_data_egress_acknowledged(settings: dict[str, str], providers: tuple[str, ...]) -> bool:
    """True when the ack row holds what the web tier writes: a JSON object
    with a non-empty actorId and acknowledgedAt, a provider list equal to
    the configured CNA_BYO_AI_PROVIDERS (CORE #179, M-2) — an ack recorded for
    another provider set does not cover this one — and a credentialVersion
    equal to the key blobs read in the same query, so an ack never covers a
    key saved after it. Anything else fails closed."""
    raw = settings.get(BYO_DATA_EGRESS_ACK_KEY)
    if not raw:
        return False
    try:
        ack = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(ack, dict):
        return False
    if not all(
        isinstance(ack.get(field), str) and ack[field] for field in ("actorId", "acknowledgedAt")
    ):
        return False
    acked = ack.get("providers")
    if not isinstance(acked, list) or not all(isinstance(item, str) for item in acked):
        return False
    if sorted(acked) != sorted(set(providers)):
        return False
    return ack.get("credentialVersion") == _byo_credential_version(settings, providers)


def _load_byo_credentials(
    settings: dict[str, str],
    byo_providers: tuple[str, ...],
) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """Decrypt the admin-entered BYO keys — only in byo-api mode, so a saas
    appliance never needs CREDENTIAL_ENCRYPTION_KEY in the API container.
    Refuses before any decrypt until the data-egress acknowledgement exists."""
    if resolve_ai_mode() != MODE_BYO_API:
        return {}, {}
    configured_providers = configured_byo_ai_providers()
    requested_providers = validate_byo_ai_providers(byo_providers)
    if requested_providers != configured_providers:
        raise ChatConfigError("BYO provider configuration must match CNA_BYO_AI_PROVIDERS.")
    if not _byo_data_egress_acknowledged(settings, configured_providers):
        # Observed a provider change: withdraw durably, not just for this request.
        if _byo_ack_provider_set_changed(
            settings.get(BYO_DATA_EGRESS_ACK_KEY), configured_providers
        ):
            try:
                withdraw_byo_ack_for_changed_providers(configured_providers)
            except Exception as exc:  # noqa: BLE001 — the refusal below stands either way
                logger.warning("BYO ack withdrawal failed (%s)", type(exc).__name__)
        raise ChatConfigError(BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE)
    keys = {
        provider: (
            decrypt(blob) if (blob := settings.get(_byo_setting_key(provider, "apiKey"))) else None
        )
        for provider in configured_providers
    }
    models = {
        provider: settings.get(_byo_setting_key(provider, "model"))
        for provider in configured_providers
    }
    return keys, models


@router.post("/{engagement_id}")
def chat(engagement_id: str, request: ChatRequest) -> dict:
    """Grounded Q&A over the engagement's findings + metrics + topology."""
    if not DATABASE_URL:
        raise _config_refusal("DATABASE_URL not configured")
    if not request.messages:
        raise HTTPException(
            status_code=status_for(Outcome.INVALID_REQUEST),
            detail="messages must not be empty",
        )

    messages = [
        {"role": m.role, "content": m.content[:MAX_MESSAGE_CHARS]}
        for m in request.messages[-MAX_MESSAGES:]
    ]

    try:
        byo_providers = configured_byo_ai_providers() if resolve_ai_mode() == MODE_BYO_API else ()
    except ChatConfigError as exc:
        raise _config_refusal(exc) from exc

    findings = _load_findings(engagement_id)
    stat_summary = _load_stat_summary(engagement_id)
    pattern, rationale = _load_topology_classification(engagement_id)

    context = build_grounding_context(
        engagement_id=engagement_id,
        findings=findings,
        stat_summary=stat_summary,
        topology_pattern=pattern,
        topology_rationale=rationale,
    )

    try:
        settings = _load_ai_settings(byo_providers)
        byo_keys, byo_models = _load_byo_credentials(settings, byo_providers)
        agent = GroundedChatAgent(
            engine=settings.get(AI_ENGINE_SETTING_KEY),
            byo_keys=byo_keys,
            byo_models=byo_models,
            byo_providers=byo_providers if resolve_ai_mode() == MODE_BYO_API else None,
        )
        result = agent.answer(messages, context)
    except (ChatConfigError, CredentialCryptoError) as exc:
        # Both are operator configuration problems (no engine / no key / bad
        # encryption key), not caller errors and not upstream failures. Only
        # the class name is logged; the web tier shows the detail to admins
        # and a generic message to everyone else (CORE #179, F-13).
        logger.warning(CHAT_NOT_CONFIGURED_LOG, type(exc).__name__)
        raise _config_refusal(exc) from exc
    except Exception as exc:  # noqa: BLE001 — surface upstream failures as 502
        # Raw AI-engine/SDK detail is logged server-side; the caller gets a
        # sanitized, category-level message with no raw text (Requirement 2.3).
        sanitized = sanitize_downstream_error(
            exc, logger=logger, context=f"chat completion for {engagement_id}"
        )
        raise HTTPException(
            status_code=status_for(sanitized.outcome),
            detail=sanitized.client_message,
        ) from exc

    return {
        "answer": result.text,
        "citations": [c.model_dump() for c in result.citations],
        "engine": result.engine,
        "grounding": {
            "findings_in_context": len(context.findings),
            "total_findings": context.total_finding_count,
            "truncated": context.truncated,
            "topology_pattern": context.topology_pattern,
        },
    }


__all__ = ["router"]
