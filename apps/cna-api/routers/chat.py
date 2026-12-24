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
import re
import sys
import threading
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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

# BYO configuration epoch (CORE #318 item 1). Keep in sync with
# BYO_CONFIG_EPOCH_KEY / ACK_WITHDRAWN_BY_CONFIG_EPOCH and the
# CNA_AI_CONFIG_EPOCH parsing in apps/cna-web/lib/ai-byo-credentials.ts; both
# test suites load tests/fixtures/byo_config_epoch_vectors.json.
#
# The AppSetting row holds {"epoch", "providers", "deployEpoch"}: the BYO
# configuration last observed (providers in byo-api mode, [] otherwise, and the
# optional deploy-supplied epoch) and a random token minted whenever an
# observation finds a different configuration. An ack carries the token it was
# confirmed under (configEpoch) and is valid only while that token is stored and
# the stored configuration is the current one.
BYO_CONFIG_EPOCH_KEY = "ai.byo.configEpoch"
# Optional deploy-supplied epoch: a value the appliance changes on every change
# of the AI configuration, including a revert or a rollback, and holds outside
# the database. Must be identical on web and api, like CNA_AI_MODE.
AI_CONFIG_EPOCH_ENV = "CNA_AI_CONFIG_EPOCH"
_DEPLOY_CONFIG_EPOCH_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
_DEPLOY_CONFIG_EPOCH_ERROR = (
    f"{AI_CONFIG_EPOCH_ENV} must be 1-128 characters from A-Z, a-z, 0-9, '.', '_', ':' and '-'."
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
        # The epoch row is read in the same query as the ack and the key
        # blobs (CORE #318), so an ack is only ever validated against the
        # configuration epoch it was read with.
        setting_keys.extend((BYO_DATA_EGRESS_ACK_KEY, BYO_CONFIG_EPOCH_KEY))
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


# Bounds on the configuration observation (PR #305 review, CORE #318): a held
# row lock or a slow statement fails the observation instead of blocking a chat
# request or startup. Same values as BYO_ACK_LOCK_TIMEOUT_MS /
# BYO_ACK_STATEMENT_TIMEOUT_MS in apps/cna-web/lib/ai-byo-credentials.ts.
BYO_ACK_LOCK_TIMEOUT_MS = 5_000
BYO_ACK_STATEMENT_TIMEOUT_MS = 5_000
# How long startup waits for the first observation attempt; the attempt itself
# is never cancelled by this bound (see ByoConfigObserver).
BYO_ACK_STARTUP_TIMEOUT_SECONDS = 10.0
# Retry of a failed observation (CORE #318, R6): 5 s doubling, capped at 300 s.
# After each committed observation the observer re-observes every
# BYO_CONFIG_REOBSERVE_INTERVAL_SECONDS for the life of the process (PR #332
# review F3). Pinned by the fixture's observerSchedule in both tiers.
BYO_CONFIG_OBSERVE_RETRY_INITIAL_SECONDS = 5.0
BYO_CONFIG_OBSERVE_RETRY_MAX_SECONDS = 300.0
BYO_CONFIG_REOBSERVE_INTERVAL_SECONDS = 60.0
# How long shutdown waits for an observation attempt already running in its
# worker thread before the lifespan closes the connection pool (it is never
# cancelled; its lock/statement timeouts bound it).
BYO_CONFIG_OBSERVE_STOP_TIMEOUT_SECONDS = 5.0


def _consume_attempt_outcome(future: asyncio.Future[object]) -> None:
    """Retrieve an attempt's exception so an attempt abandoned at shutdown never
    logs "exception was never retrieved"; the observer logs its own outcome."""
    if not future.cancelled():
        future.exception()


# Audit row for an api-tier withdrawal (CORE #318): the same row the web tier's
# withdrawAckRowIfProvidersChanged() records, so a withdrawal is audited
# whichever tier deletes the ack first. Keep in sync with
# ACK_WITHDRAWN_BY_PROVIDER_CHANGE / ACK_WITHDRAWN_BY_BYO_DISABLED /
# SYSTEM_AUDIT_ROLE in apps/cna-web/lib/ai-byo-credentials.ts and the
# "ai.byo-egress-ack.clear" action in apps/cna-web/lib/audit.ts.
ACK_WITHDRAWN_BY_PROVIDER_CHANGE = "provider-change"
ACK_WITHDRAWN_BY_BYO_DISABLED = "byo-disabled"
# The ack was retired for any other reason (CORE #318, R3): a deploy-epoch
# change with the same providers, a legacy ack without configEpoch, or an ack
# confirmed under an earlier epoch.
BYO_ACK_WITHDRAWN_BY_CONFIG_EPOCH = "config-epoch-change"
# The runtime AI configuration is invalid (a malformed CNA_AI_CONFIG_EPOCH, or
# an invalid CNA_BYO_AI_PROVIDERS in byo-api): the observation withdraws the
# ack and records nothing (PR #332 review F2).
BYO_ACK_WITHDRAWN_BY_CONFIG_INVALID = "config-invalid"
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
    a new connection and the COMMIT are not bounded by either. On startup it
    runs inside the observation attempt, which startup waits for at most
    BYO_ACK_STARTUP_TIMEOUT_SECONDS; on a chat request nothing else bounds it."""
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


# What JavaScript's String.prototype.trim() removes (ECMAScript WhiteSpace and
# LineTerminator), so CNA_AI_CONFIG_EPOCH is stripped exactly as the web tier
# strips it. str.strip() with no argument differs (it removes U+001C-U+001F and
# U+0085 and keeps U+FEFF).
_JS_TRIM_CHARS = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)

# (sorted unique BYO providers, deploy epoch or None): the configuration an
# epoch token stands for.
ByoConfig = tuple[tuple[str, ...], str | None]


def _parse_deploy_config_epoch(raw: str | None) -> str | None:
    """The CNA_AI_CONFIG_EPOCH value: trimmed; unset or blank is None;
    otherwise it must be 1-128 ASCII characters from [A-Za-z0-9._:-], else
    ChatConfigError (the value is never echoed). Mirrors the web tier's parser;
    both suites pin the fixture's deployEpoch vectors."""
    if raw is None:
        return None
    value = raw.strip(_JS_TRIM_CHARS)
    if not value:
        return None
    if _DEPLOY_CONFIG_EPOCH_PATTERN.fullmatch(value) is None:
        raise ChatConfigError(_DEPLOY_CONFIG_EPOCH_ERROR)
    return value


def deploy_ai_config_epoch() -> str | None:
    """The deploy-supplied configuration epoch from CNA_AI_CONFIG_EPOCH (see
    _parse_deploy_config_epoch). Read in every mode: it is part of the observed
    configuration in saas too."""
    return _parse_deploy_config_epoch(os.environ.get(AI_CONFIG_EPOCH_ENV))


def _current_byo_config() -> ByoConfig:
    """The configuration this process runs: (sorted unique BYO providers in
    byo-api mode, else (); deploy epoch). Raises ChatConfigError for an invalid
    CNA_BYO_AI_PROVIDERS (byo-api only) or CNA_AI_CONFIG_EPOCH (any mode); a
    caller then records no configuration (R7; observe_byo_config() only
    withdraws the ack, F2)."""
    deploy_epoch = deploy_ai_config_epoch()
    providers = configured_byo_ai_providers() if resolve_ai_mode() == MODE_BYO_API else ()
    return tuple(sorted(set(providers))), deploy_epoch


def _parse_byo_config_epoch(
    stored_value: str | None,
) -> tuple[str, tuple[str, ...], str | None] | None:
    """(epoch, providers, deployEpoch) of a stored epoch row, or None when the
    row is absent or malformed: not a JSON object, an empty or non-string
    epoch, a provider list that is not all strings, or a deployEpoch that is
    neither a string nor null. A missing deployEpoch key is null."""
    if not isinstance(stored_value, str) or not stored_value.strip():
        return None
    try:
        parsed = json.loads(stored_value)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    epoch = parsed.get("epoch")
    providers = parsed.get("providers")
    deploy_epoch = parsed.get("deployEpoch")
    if not isinstance(epoch, str) or not epoch:
        return None
    if not isinstance(providers, list) or not all(isinstance(item, str) for item in providers):
        return None
    if deploy_epoch is not None and not isinstance(deploy_epoch, str):
        return None
    return epoch, tuple(providers), deploy_epoch


def _byo_config_matches(
    stored_value: str | None, current: tuple[Sequence[str], str | None]
) -> bool:
    """True when the stored epoch row is well formed and records exactly the
    current configuration: its provider list, sorted with duplicates kept,
    equals the current providers sorted and unique, and its deployEpoch equals
    the current one. A stored list with a duplicate therefore never matches
    and is rewritten. Matches byoConfigMatches() in the web tier; both suites
    load the fixture's configMatch vectors."""
    parsed = _parse_byo_config_epoch(stored_value)
    if parsed is None:
        return False
    _epoch, stored_providers, stored_deploy_epoch = parsed
    providers, deploy_epoch = current
    return (
        sorted(stored_providers) == sorted(set(providers)) and stored_deploy_epoch == deploy_epoch
    )


def _stored_byo_config_epoch(stored_value: str | None) -> str | None:
    parsed = _parse_byo_config_epoch(stored_value)
    return parsed[0] if parsed else None


def _ack_bound_to_epoch(ack_config_epoch: object, stored_epoch: object) -> bool:
    """True only when the ack's configEpoch is a non-empty string equal to the
    stored epoch token. A legacy ack (no configEpoch) is never bound. Pinned by
    the fixture's ackEpochBinding vectors in both tiers."""
    return (
        isinstance(ack_config_epoch, str)
        and isinstance(stored_epoch, str)
        and bool(stored_epoch)
        and ack_config_epoch == stored_epoch
    )


def _ack_config_epoch(raw: str | None) -> object:
    """The configEpoch field of a stored ack; None when the ack is not a JSON
    object (a malformed ack is then retired as unbound)."""
    if not raw:
        return None
    try:
        ack = json.loads(raw)
    except ValueError:
        return None
    return ack.get("configEpoch") if isinstance(ack, dict) else None


def _byo_config_epoch_value(epoch: str, config: ByoConfig) -> str:
    providers, deploy_epoch = config
    return json.dumps(
        {"epoch": epoch, "providers": list(providers), "deployEpoch": deploy_epoch},
        separators=(",", ":"),
    )


def _byo_ack_withdrawal_reason(withdrawn_value: str, providers: tuple[str, ...]) -> str:
    """Audit reason of an observation's ack retirement (R3): byo-disabled when
    no BYO provider is configured now, provider-change when the deleted ack
    names another provider set, config-epoch-change otherwise (a deploy-epoch
    change, a legacy or stale-epoch ack, or a malformed provider list)."""
    if not providers:
        return ACK_WITHDRAWN_BY_BYO_DISABLED
    if _byo_ack_provider_set_changed(withdrawn_value, providers):
        return ACK_WITHDRAWN_BY_PROVIDER_CHANGE
    return BYO_ACK_WITHDRAWN_BY_CONFIG_EPOCH


@dataclass(frozen=True)
class ByoConfigObservation:
    """A committed observation: the stored epoch token after it (None when an
    invalid configuration found no valid epoch row), whether this observation
    minted it for a changed configuration (always False under an invalid
    configuration, which records no configuration), the ack value it deleted
    (None when it deleted none), and whether the runtime configuration was
    invalid (F2: the ack was withdrawn, and a valid stored row re-minted for
    its stored configuration only when an ack was deleted)."""

    epoch: str | None
    changed: bool
    deleted_ack: str | None
    config_invalid: bool = False


# An invalid runtime configuration is fixed for the process: logged once.
_invalid_config_logged = threading.Event()


def _log_invalid_byo_config(exc: ChatConfigError) -> None:
    if not _invalid_config_logged.is_set():
        _invalid_config_logged.set()
        logger.warning(
            "BYO configuration invalid (%s); every observation withdraws the"
            " acknowledgement and records nothing until it is fixed",
            type(exc).__name__,
        )


class ByoConfigObservationError(RuntimeError):
    """The epoch row was not readable after the insert (deleted concurrently).
    Nothing is decided; the caller refuses and the observation is retried."""


BYO_CONFIG_EPOCH_INSERT_SQL = (
    'INSERT INTO "AppSetting" (key, value, "createdAt", "updatedAt")'
    " VALUES (%s, %s, NOW(), NOW()) ON CONFLICT (key) DO NOTHING"
)
BYO_CONFIG_LOCK_NAMESPACE = "cna.app-setting"
BYO_CONFIG_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))"
BYO_SETTING_SELECT_FOR_UPDATE_SQL = 'SELECT value FROM "AppSetting" WHERE key = %s FOR UPDATE'
BYO_CONFIG_EPOCH_UPDATE_SQL = (
    'UPDATE "AppSetting" SET value = %s, "updatedAt" = NOW() WHERE key = %s'
)
BYO_ACK_DELETE_RETURNING_SQL = 'DELETE FROM "AppSetting" WHERE key = %s RETURNING value'


def observe_byo_config() -> ByoConfigObservation | None:
    """Record the configuration this process runs and retire every ack it does
    not cover (CORE #318 item 1). Same semantics as the web tier's
    observeByoConfig(); the api never confirms or clears an ack (R1/R2 are
    web-only). One transaction under SET LOCAL lock and statement timeouts:

    1. Take the shared epoch advisory lock, then INSERT the epoch row for the
       current configuration with a fresh token,
       ON CONFLICT (key) DO NOTHING. A row inserted here (first run after the
       upgrade, or a concurrent first run that lost the insert) is not a
       configuration change.
    2. SELECT the epoch row FOR UPDATE (lock order epoch row -> ack row, R4).
    3. If it does not record the current configuration, or is malformed,
       UPDATE it to a fresh random token and the current configuration.
    4. SELECT the ack FOR UPDATE and DELETE ... RETURNING it when its
       configEpoch is not the stored token (R3): a bump, a legacy ack without
       configEpoch and a malformed ack are all retired.

    An invalid runtime configuration (a malformed CNA_AI_CONFIG_EPOCH, or an
    invalid CNA_BYO_AI_PROVIDERS in byo-api; PR #332 review F2) still
    withdraws consent durably, in the same lock order: the epoch row is
    locked FOR UPDATE if it exists but never inserted, and the ack is deleted
    unconditionally. The current (invalid) configuration is never recorded
    (R7); only when an ack was deleted is a valid stored row re-minted for its
    own stored configuration, so R2 stays strict (_observe_invalid_byo_config).
    That
    committed transaction is a successful observation (config_invalid=True).
    The invalid configuration is logged once per process, class name only.

    After the commit a deleted ack is audited once, best effort, as the
    ai.byo-egress-ack.clear row with the system actor
    (_record_byo_ack_withdrawal_audit) and the reason config-invalid,
    byo-disabled, provider-change or config-epoch-change; a lost audit row
    never undoes the withdrawal. Returns the observation, or None when no
    DATABASE_URL is configured (nothing was observed; the observer retries).
    Raises the database error when the transaction fails; callers log the
    class name only.

    Limits, stated rather than hidden:
    - Rolling deploys and a web/api configuration mismatch (R5): replicas
      running different configurations each re-record their own and delete
      the ack. This fails closed (BYO refused, consent deleted), costing
      availability only. Finish the rollout, then acknowledge again; this is
      not rolling-safe for consent continuity.
    - A configuration observed only while the database was unreachable, by
      processes that all exited before it recovered, left no trace the core
      can read and is undetectable, unless the deployment supplies
      CNA_AI_CONFIG_EPOCH and changes it on every AI-configuration change,
      including a revert or a rollback (R8).
    """
    try:
        current: ByoConfig | None = _current_byo_config()
    except ChatConfigError as exc:
        _log_invalid_byo_config(exc)
        current = None
    if not DATABASE_URL:
        return None
    if current is None:
        return _observe_invalid_byo_config()
    providers = current[0]
    deleted_ack: str | None = None
    with _get_db() as conn:
        with conn.cursor() as cur:
            _begin_byo_observation(cur)
            cur.execute(
                BYO_CONFIG_EPOCH_INSERT_SQL,
                (BYO_CONFIG_EPOCH_KEY, _byo_config_epoch_value(str(uuid.uuid4()), current)),
            )
            cur.execute(BYO_SETTING_SELECT_FOR_UPDATE_SQL, (BYO_CONFIG_EPOCH_KEY,))
            row = cur.fetchone()
            if row is None:
                raise ByoConfigObservationError("configuration epoch row not found after insert")
            parsed_epoch = _stored_byo_config_epoch(row["value"])
            changed = parsed_epoch is None or not _byo_config_matches(row["value"], current)
            if parsed_epoch is not None and not changed:
                stored_epoch = parsed_epoch
            else:
                stored_epoch = str(uuid.uuid4())
                cur.execute(
                    BYO_CONFIG_EPOCH_UPDATE_SQL,
                    (_byo_config_epoch_value(stored_epoch, current), BYO_CONFIG_EPOCH_KEY),
                )
            cur.execute(BYO_SETTING_SELECT_FOR_UPDATE_SQL, (BYO_DATA_EGRESS_ACK_KEY,))
            ack_row = cur.fetchone()
            if ack_row is not None and not _ack_bound_to_epoch(
                _ack_config_epoch(ack_row["value"]), stored_epoch
            ):
                deleted_ack = _delete_byo_ack(cur)
    if deleted_ack is not None:
        _audit_byo_ack_withdrawal(
            _byo_ack_withdrawal_reason(deleted_ack, providers), deleted_ack, providers
        )
    return ByoConfigObservation(epoch=stored_epoch, changed=changed, deleted_ack=deleted_ack)


def _begin_byo_observation(cur: Any) -> None:
    # set_config(..., true) is SET LOCAL: it ends with this transaction.
    cur.execute(
        "SELECT set_config('lock_timeout', %s, true), set_config('statement_timeout', %s, true)",
        (f"{BYO_ACK_LOCK_TIMEOUT_MS}ms", f"{BYO_ACK_STATEMENT_TIMEOUT_MS}ms"),
    )
    # Match the web tier, including when the epoch row does not exist yet.
    cur.execute(BYO_CONFIG_LOCK_SQL, (BYO_CONFIG_LOCK_NAMESPACE, BYO_CONFIG_EPOCH_KEY))


def _delete_byo_ack(cur: Any) -> str | None:
    cur.execute(BYO_ACK_DELETE_RETURNING_SQL, (BYO_DATA_EGRESS_ACK_KEY,))
    deleted = cur.fetchone()
    return deleted["value"] if deleted is not None else None


def _audit_byo_ack_withdrawal(reason: str, deleted_ack: str, providers: tuple[str, ...]) -> None:
    # The delete has committed. The audit row is the same
    # ai.byo-egress-ack.clear row the web tier writes; best effort.
    logger.warning("BYO data-egress acknowledgement withdrawn (%s)", reason)
    _record_byo_ack_withdrawal_audit(reason, deleted_ack, providers)


def _observe_invalid_byo_config() -> ByoConfigObservation:
    """The F2 observation under an invalid configuration: lock the epoch row
    if it exists (same lock order as a valid observation; never inserted),
    delete the ack RETURNING it, commit, then audit the committed delete with
    reason config-invalid. currentProviders is empty: an invalid
    configuration names no provider set.

    R2 stays strict: when an ack row was actually deleted and the locked
    epoch row parses as a stored configuration, the same transaction rewrites
    that row for the stored configuration (providers and deployEpoch exactly
    as stored) with a fresh token, as the web tier's
    writeConfigEpochRow(tx, stored) does, so a form loaded before the
    withdrawal can no longer confirm. With no ack, or an absent or malformed
    epoch row, nothing is written, so the token does not churn on every
    re-observation. The observation's epoch is the token stored after the
    transaction (fresh when rewritten; None without a valid row)."""
    deleted_ack: str | None = None
    with _get_db() as conn:
        with conn.cursor() as cur:
            _begin_byo_observation(cur)
            cur.execute(BYO_SETTING_SELECT_FOR_UPDATE_SQL, (BYO_CONFIG_EPOCH_KEY,))
            row = cur.fetchone()
            stored = _parse_byo_config_epoch(row["value"]) if row is not None else None
            stored_epoch = stored[0] if stored is not None else None
            deleted_ack = _delete_byo_ack(cur)
            if deleted_ack is not None and stored is not None:
                _epoch, stored_providers, stored_deploy_epoch = stored
                stored_epoch = str(uuid.uuid4())
                cur.execute(
                    BYO_CONFIG_EPOCH_UPDATE_SQL,
                    (
                        _byo_config_epoch_value(
                            stored_epoch, (stored_providers, stored_deploy_epoch)
                        ),
                        BYO_CONFIG_EPOCH_KEY,
                    ),
                )
    if deleted_ack is not None:
        _audit_byo_ack_withdrawal(BYO_ACK_WITHDRAWN_BY_CONFIG_INVALID, deleted_ack, ())
    return ByoConfigObservation(
        epoch=stored_epoch, changed=False, deleted_ack=deleted_ack, config_invalid=True
    )


class ByoConfigObserver:
    """The per-process observation loop (CORE #318, R6; PR #332 review F3),
    owned by the api lifespan (main.py). Runs in every mode, saas included, so
    a process that started while the database was down still records its
    configuration (and retires the ack) once the database is back (S2), and a
    saas replica keeps re-fencing an ack recorded by an overlapping BYO
    replica.

    - One asyncio task per observer, and one observer per process. It runs
      observe_byo_config() via asyncio.to_thread and awaits each attempt to
      completion; the database timeouts bound an attempt. A caller that stops
      waiting never starts a second attempt.
    - After each committed observation it waits
      BYO_CONFIG_REOBSERVE_INTERVAL_SECONDS (60 s) and observes again, for the
      life of the process. An invalid configuration re-runs the F2 path
      (withdraw the ack, record nothing), which also counts as committed.
    - A failed attempt (a database error, or no DATABASE_URL: F4) waits 5 s,
      doubling up to 300 s; the next commit returns to the interval.
    - Logs: one line per failure (class name only, bounded by the backoff),
      the invalid configuration once per process, nothing per success.
    - ``observed`` means at least one observation committed.
    - Startup awaits the first attempt for at most
      BYO_ACK_STARTUP_TIMEOUT_SECONDS through asyncio.shield, so the timeout
      neither cancels nor duplicates it.
    - stop() cancels the task at shutdown (also during an interval or backoff
      sleep), then waits up to BYO_CONFIG_OBSERVE_STOP_TIMEOUT_SECONDS for an
      attempt already inside its worker thread to commit or roll back, so the
      lifespan closes the pool after it. The thread is never interrupted; past
      the bound it ends on its own database timeouts (one transaction:
      committed or rolled back whole).
    """

    def __init__(
        self,
        *,
        initial_delay: float | None = None,
        max_delay: float | None = None,
        reobserve_interval: float | None = None,
        sleep: Callable[[float], Awaitable[object]] | None = None,
    ) -> None:
        self._initial_delay = (
            BYO_CONFIG_OBSERVE_RETRY_INITIAL_SECONDS if initial_delay is None else initial_delay
        )
        self._max_delay = BYO_CONFIG_OBSERVE_RETRY_MAX_SECONDS if max_delay is None else max_delay
        self._reobserve_interval = (
            BYO_CONFIG_REOBSERVE_INTERVAL_SECONDS
            if reobserve_interval is None
            else reobserve_interval
        )
        self._sleep = asyncio.sleep if sleep is None else sleep
        self._task: asyncio.Task[None] | None = None
        self._first_attempt: asyncio.Future[bool] | None = None
        self._in_flight: asyncio.Future[object] | None = None
        self.attempts = 0
        self.observed = False

    @property
    def task(self) -> asyncio.Task[None] | None:
        return self._task

    def start(self) -> None:
        """Start the task; a second call is a no-op (one task per observer)."""
        if self._task is not None:
            return
        loop = asyncio.get_running_loop()
        self._first_attempt = loop.create_future()
        self._task = loop.create_task(self._run(), name="byo-config-observer")

    async def _attempt(self) -> str | None:
        """None when the observation committed, else the failure's class name
        (the attempt is retried with backoff)."""
        self.attempts += 1
        # The attempt runs as its own future, awaited through shield: cancelling
        # the task at shutdown abandons the wait, not the attempt, and stop()
        # can still wait for it. The module global is resolved per attempt.
        in_flight = asyncio.ensure_future(asyncio.to_thread(observe_byo_config))
        in_flight.add_done_callback(_consume_attempt_outcome)
        self._in_flight = in_flight
        try:
            result = await asyncio.shield(in_flight)
        except Exception as exc:  # noqa: BLE001 — retried; never fails the process
            return type(exc).__name__
        if result is None:
            # No DATABASE_URL: nothing was observed (F4; the web tier's Prisma
            # throws here), so this is a failure and the backoff continues.
            return "DATABASE_URL not configured"
        return None

    async def _run(self) -> None:
        delay = self._initial_delay
        while True:
            failure = await self._attempt()
            if self._first_attempt is not None and not self._first_attempt.done():
                self._first_attempt.set_result(failure is None)
            if failure is None:
                self.observed = True
                delay = self._initial_delay
                await self._sleep(self._reobserve_interval)
                continue
            logger.warning(
                "BYO configuration observation failed (%s); retry in %gs", failure, delay
            )
            await self._sleep(delay)
            delay = min(delay * 2, self._max_delay)

    async def wait_first_attempt(self, timeout: float | None = None) -> bool:
        """Wait for the first attempt, at most ``timeout`` seconds (default
        BYO_ACK_STARTUP_TIMEOUT_SECONDS, read at call time). Returns whether it
        committed; False on timeout, when the attempt keeps running."""
        if self._first_attempt is None:
            return False
        if timeout is None:
            timeout = BYO_ACK_STARTUP_TIMEOUT_SECONDS
        try:
            return await asyncio.wait_for(asyncio.shield(self._first_attempt), timeout)
        except TimeoutError:
            logger.warning(
                "BYO configuration observation still running after %gs; continuing in the background",
                timeout,
            )
            return False

    async def stop(self, timeout: float | None = None) -> bool:
        """Cancel the task (shutdown), then wait up to ``timeout`` seconds
        (default BYO_CONFIG_OBSERVE_STOP_TIMEOUT_SECONDS, read at call time)
        for an attempt already running in its worker thread. The attempt is
        never cancelled: it commits or rolls back on its own, so the caller can
        close the connection pool afterwards. Returns False when the attempt
        was still running at the bound; never raises."""
        if self._first_attempt is not None and not self._first_attempt.done():
            self._first_attempt.cancel()
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task})
        in_flight = self._in_flight
        if in_flight is None or in_flight.done():
            return True
        if timeout is None:
            timeout = BYO_CONFIG_OBSERVE_STOP_TIMEOUT_SECONDS
        done, _pending = await asyncio.wait({in_flight}, timeout=timeout)
        if not done:
            logger.warning(
                "shutdown: BYO configuration observation still running after %gs", timeout
            )
            return False
        return True


def _byo_data_egress_acknowledged(settings: dict[str, str], current: ByoConfig) -> bool:
    """True when the ack row holds what the web tier writes: a JSON object
    with a non-empty actorId and acknowledgedAt, a provider list equal to
    the configured CNA_BYO_AI_PROVIDERS (CORE #179, M-2) — an ack recorded for
    another provider set does not cover this one — a credentialVersion equal
    to the key blobs read in the same query, so an ack never covers a key
    saved after it, and (CORE #318) a configEpoch equal to the epoch token of
    an epoch row, read in the same query, that records the current
    configuration ``current``. Anything else fails closed."""
    providers, _deploy_epoch = current
    stored_config = settings.get(BYO_CONFIG_EPOCH_KEY)
    if not _byo_config_matches(stored_config, current):
        return False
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
    if ack.get("credentialVersion") != _byo_credential_version(settings, providers):
        return False
    return _ack_bound_to_epoch(ack.get("configEpoch"), _stored_byo_config_epoch(stored_config))


def _load_byo_credentials(
    settings: dict[str, str],
    byo_providers: tuple[str, ...],
) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """Decrypt the admin-entered BYO keys — only in byo-api mode, so a saas
    appliance never needs CREDENTIAL_ENCRYPTION_KEY in the API container.
    Refuses before any decrypt until the data-egress acknowledgement exists
    and is bound to the stored configuration epoch (CORE #318).

    A read whose epoch row is absent or does not record the current
    configuration was never validated against it: it runs
    observe_byo_config() (recording the configuration and retiring the ack;
    a failure is logged by class name only) and refuses this read either way.
    An invalid CNA_AI_CONFIG_EPOCH is a configuration error: the read refuses
    with it and writes nothing; the observer withdraws the ack (F2)."""
    if resolve_ai_mode() != MODE_BYO_API:
        return {}, {}
    configured_providers = configured_byo_ai_providers()
    requested_providers = validate_byo_ai_providers(byo_providers)
    if requested_providers != configured_providers:
        raise ChatConfigError("BYO provider configuration must match CNA_BYO_AI_PROVIDERS.")
    current = _current_byo_config()
    if not _byo_config_matches(settings.get(BYO_CONFIG_EPOCH_KEY), current):
        try:
            observe_byo_config()
        except Exception as exc:  # noqa: BLE001 — the refusal below stands either way
            logger.warning("BYO configuration observation failed (%s)", type(exc).__name__)
        raise ChatConfigError(BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE)
    if not _byo_data_egress_acknowledged(settings, current):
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
