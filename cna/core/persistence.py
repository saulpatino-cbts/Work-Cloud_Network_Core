"""Engagement persistence layer.

Closes TODO_PhaseA: No Persistence Layer + No Engagement ID Strategy + No Rollback/Idempotency.

Storage hierarchy:
  Local (default):   ./engagements/<engagement_id>/
  Azure Blob:        engagements/<engagement_id>/  (if AZURE_STORAGE_ACCOUNT_NAME set)

Engagement ID format: <client_slug>-<YYYYMMDD>-<4-char-hex>
Example: acme-20260305-a3f2
  - Deterministic prefix for human readability
  - Hex suffix prevents same-client-same-day collision
  - Used as: local dir name, blob prefix, S3 prefix, report filename stem
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from cna.core.engagement import EngagementConfig
from cna.core.findings_schema import FindingsReport
from cna.core.topology_schema import (
    TOPOLOGY_SCHEMA_VERSION,
    AWSRegionTopology,
    AWSSkippedAccount,
    AWSTopology,
    AzureSubscriptionTopology,
    AzureTopology,
)

logger = logging.getLogger("cna.core.persistence")


class _AWSSkippedAccountsSidecar(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    schema_version: str
    skipped_accounts: list[AWSSkippedAccount]


def generate_engagement_id(client_slug: str) -> str:
    """Generate a deterministic, collision-resistant engagement ID.

    Format: <client_slug>-<YYYYMMDD>-<4-char-hex>
    The 4-char hex suffix is derived from a UUID4 — collision probability
    across 65,536 same-client-same-day IDs is negligible for this use case.
    """
    date_str = datetime.now(UTC).strftime("%Y%m%d")
    suffix = uuid.uuid4().hex[:4]
    slug = client_slug.lower().replace(" ", "-")[:20]
    return f"{slug}-{date_str}-{suffix}"


class EngagementStore:
    """Manages engagement state on local disk.

    All state is written to:
      <data_dir>/<engagement_id>/engagement.json

    Every write is atomic: write to .tmp, then rename — no partial state.
    Every write is idempotent: same engagement_id, same path, safe to retry.

    Locking: a .lock file is written on open() and removed on close().
    A second process seeing the .lock file will raise EngagementLockError.
    This is a filesystem-level advisory lock — sufficient for CLI use cases.
    For multi-operator Azure Blob deployments, Phase D will add Azure Blob leases.
    """

    ENGAGEMENT_FILE = "engagement.json"
    LOCK_FILE = ".lock"
    DISCOVERY_DIR = "discovery"
    DIAGRAMS_DIR = "diagrams"
    REPORTS_DIR = "reports"
    AUDIT_LOG_FILE = "audit.jsonl"
    FINDINGS_REPORT_FILE = "findings_report.json"
    DELIVERABLE_MANIFEST_FILE = "deliverable_manifest.json"
    ACCESS_RECORD_FILE = "access_record.json"
    AWS_SKIPPED_ACCOUNTS_FILE = "aws-skipped-accounts.json"

    def __init__(self, data_dir: Path | None = None, engagement_id: str | None = None):
        env_dir = os.environ.get("CNA_DATA_DIR", "./engagements")
        self.data_dir = data_dir or Path(env_dir)
        self.engagement_id = (
            engagement_id  # optional; set by callers that own a specific engagement
        )

    def engagement_dir(self, engagement_id: str) -> Path:
        return self.data_dir / engagement_id

    def init(self, config: EngagementConfig) -> Path:
        """Create engagement directory structure and write initial state.

        Idempotent: safe to call again on an existing engagement (will not overwrite).

        Returns:
            Path to engagement directory.
        """
        eng_dir = self.engagement_dir(config.engagement_id)
        eng_dir.mkdir(parents=True, exist_ok=True)
        (eng_dir / self.DISCOVERY_DIR).mkdir(exist_ok=True)
        (eng_dir / self.DIAGRAMS_DIR).mkdir(exist_ok=True)
        (eng_dir / self.REPORTS_DIR).mkdir(exist_ok=True)

        state_path = eng_dir / self.ENGAGEMENT_FILE
        if not state_path.exists():
            self._atomic_write(state_path, config.model_dump(mode="json"))
            logger.info("Initialized engagement: %s", config.engagement_id)
        else:
            logger.info("Engagement already exists, skipping init: %s", config.engagement_id)

        return eng_dir

    def load(self, engagement_id: str) -> EngagementConfig:
        """Load engagement state from disk.

        Raises:
            EngagementNotFoundError: If engagement directory or file does not exist.
        """
        state_path = self.engagement_dir(engagement_id) / self.ENGAGEMENT_FILE
        if not state_path.exists():
            raise EngagementNotFoundError(
                f"Engagement '{engagement_id}' not found in {self.data_dir}. "
                "Run `cna init --client <name>` first."
            )
        with open(state_path, encoding="utf-8") as f:
            data = json.load(f)
        return EngagementConfig(**data)

    def save(self, config: EngagementConfig) -> None:
        """Persist updated engagement state atomically."""
        state_path = self.engagement_dir(config.engagement_id) / self.ENGAGEMENT_FILE
        self._atomic_write(state_path, config.model_dump(mode="json"))

    def acquire_lock(self, engagement_id: str, operator: str) -> None:
        """Write advisory lock file. Raises EngagementLockError if already locked."""
        lock_path = self.engagement_dir(engagement_id) / self.LOCK_FILE
        if lock_path.exists():
            lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
            raise EngagementLockError(
                f"Engagement '{engagement_id}' is locked by '{lock_data.get('operator')}' "
                f"since {lock_data.get('locked_at')}. "
                "If the previous process crashed, delete the .lock file manually."
            )
        lock_data = {
            "operator": operator,
            "locked_at": datetime.now(UTC).isoformat(),
            "engagement_id": engagement_id,
        }
        lock_path.write_text(json.dumps(lock_data), encoding="utf-8")

    def release_lock(self, engagement_id: str) -> None:
        """Remove advisory lock file."""
        lock_path = self.engagement_dir(engagement_id) / self.LOCK_FILE
        lock_path.unlink(missing_ok=True)

    def write_discovery_checkpoint(
        self, engagement_id: str, platform: str, account_or_sub_id: str, data: dict
    ) -> Path:
        """Write a discovery checkpoint for one account/subscription.

        Closes TODO_PhaseA: No Rollback or Idempotency Design.

        Checkpoint file: discovery/<platform>_<account_id>.json
        --resume reads existing checkpoints and skips completed accounts.
        """
        disc_dir = self.engagement_dir(engagement_id) / self.DISCOVERY_DIR
        disc_dir.mkdir(parents=True, exist_ok=True)
        safe_id = account_or_sub_id.replace("/", "_").replace("-", "_")
        checkpoint_path = disc_dir / f"{platform}_{safe_id}.json"
        self._atomic_write(checkpoint_path, data)
        logger.debug("Checkpoint written: %s", checkpoint_path)
        return checkpoint_path

    def list_completed_checkpoints(self, engagement_id: str, platform: str) -> list[str]:
        """Return account/sub IDs that have completed discovery checkpoints."""
        disc_dir = self.engagement_dir(engagement_id) / self.DISCOVERY_DIR
        if not disc_dir.exists():
            return []
        prefix = f"{platform}_"
        return [
            f.stem.replace(prefix, "", 1).replace("_", "-")
            for f in disc_dir.glob(f"{prefix}*.json")
        ]

    def write_audit_event(self, engagement_id: str, event: dict) -> None:
        """Append an audit event to the engagement audit log (JSONL).

        Closes TODO_PhaseA: No Logging Infrastructure (audit trail for review gate).
        Every human review action is logged here with operator, timestamp, and action.
        """
        audit_path = self.engagement_dir(engagement_id) / self.AUDIT_LOG_FILE
        event["timestamp"] = datetime.now(UTC).isoformat()
        with open(audit_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")

    def write_findings_report(self, engagement_id: str, report: dict) -> Path:
        """Write the FindingsReport produced by AnalysisEngine.run() (TODO.md T-412).

        Report file: reports/findings_report.json

        `AnalysisEngine` hands over `FindingsReport.model_dump()`, so the payload
        may still hold enums and datetimes; `_atomic_write` serialises those via
        `default=str`.
        """
        reports_dir = self.engagement_dir(engagement_id) / self.REPORTS_DIR
        reports_dir.mkdir(parents=True, exist_ok=True)
        report_path = reports_dir / self.FINDINGS_REPORT_FILE
        self._atomic_write(report_path, report)
        logger.debug("FindingsReport written: %s", report_path)
        return report_path

    def write_deliverable_manifest(self, engagement_id: str, manifest: dict) -> Path:
        """Write the deliverable manifest produced by RenderPipeline.run() (TODO.md T-412).

        Manifest file: reports/deliverable_manifest.json

        Phase F's portal reads this to learn which deliverables exist, their
        formats, and where they live on disk.
        """
        reports_dir = self.engagement_dir(engagement_id) / self.REPORTS_DIR
        reports_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = reports_dir / self.DELIVERABLE_MANIFEST_FILE
        self._atomic_write(manifest_path, manifest)
        logger.debug("Deliverable manifest written: %s", manifest_path)
        return manifest_path

    def write_aws_skipped_accounts(
        self, engagement_id: str, skipped: list[AWSSkippedAccount]
    ) -> Path:
        """Persist the accounts the current AWS discovery run did not enter (CORE #311).

        File: discovery/aws-skipped-accounts.json, overwritten on every write so
        it always describes the latest run. The hyphen keeps it outside the
        `aws_*.json` checkpoint glob, so it is never read as a region checkpoint
        and never counted by `--resume`. It holds account IDs and fixed reason
        categories only, never AWS's error text.
        """
        disc_dir = self.engagement_dir(engagement_id) / self.DISCOVERY_DIR
        disc_dir.mkdir(parents=True, exist_ok=True)
        path = disc_dir / self.AWS_SKIPPED_ACCOUNTS_FILE
        sidecar = _AWSSkippedAccountsSidecar(
            schema_version=TOPOLOGY_SCHEMA_VERSION, skipped_accounts=skipped
        )
        self._atomic_write(path, sidecar.model_dump(mode="json"))
        return path

    def load_aws_skipped_accounts(self, engagement_id: str) -> list[AWSSkippedAccount]:
        """Return recorded skips, or an empty list if the sidecar is absent.

        A present but malformed sidecar is a validation error.
        """
        path = (
            self.engagement_dir(engagement_id) / self.DISCOVERY_DIR / self.AWS_SKIPPED_ACCOUNTS_FILE
        )
        try:
            payload = path.read_bytes()
        except FileNotFoundError:
            return []
        return _AWSSkippedAccountsSidecar.model_validate_json(payload).skipped_accounts

    def load_aws_topology(self, engagement_id: str) -> AWSTopology:
        """Reassemble an AWSTopology from per-region discovery checkpoints (TODO.md T-412).

        `AWSDiscovery` writes one checkpoint per account/region
        (`discovery/aws_*.json`, each an `AWSRegionTopology` dump); the full
        `AWSTopology` is never persisted, so it is rebuilt here. Account and
        organization metadata is not carried by the checkpoints and stays at
        the model defaults. The accounts the latest run skipped come from
        `discovery/aws-skipped-accounts.json` (CORE #311) and can be loaded even
        if no region checkpoint was written. Malformed skip metadata is logged
        without its contents and does not prevent loading region checkpoints.

        Raises:
            FileNotFoundError: If there are neither AWS checkpoints nor recorded skips.
        """
        try:
            skipped_accounts = self.load_aws_skipped_accounts(engagement_id)
        except ValidationError:
            logger.warning(
                "[%s] Invalid %s; ignoring skipped-account metadata.",
                engagement_id,
                self.AWS_SKIPPED_ACCOUNTS_FILE,
            )
            skipped_accounts = []
        regions = [
            AWSRegionTopology(**data)
            for data in self._load_checkpoints(
                engagement_id, "aws", allow_empty=bool(skipped_accounts)
            )
        ]
        return AWSTopology(
            engagement_id=engagement_id,
            regions=regions,
            skipped_accounts=skipped_accounts,
        )

    def load_azure_topology(self, engagement_id: str) -> AzureTopology:
        """Reassemble an AzureTopology from per-subscription checkpoints (TODO.md T-412).

        `AzureDiscovery` writes one checkpoint per subscription
        (`discovery/azure_*.json`, each an `AzureSubscriptionTopology` dump).
        The tenant ID is recovered from the first subscription checkpoint —
        every subscription in one discovery run shares the tenant.

        Raises:
            FileNotFoundError: If no Azure checkpoints exist for the engagement.
        """
        subscriptions = [
            AzureSubscriptionTopology(**data)
            for data in self._load_checkpoints(engagement_id, "azure")
        ]
        return AzureTopology(
            engagement_id=engagement_id,
            tenant_id=subscriptions[0].tenant_id,
            subscriptions=subscriptions,
        )

    def _load_checkpoints(
        self, engagement_id: str, platform: str, *, allow_empty: bool = False
    ) -> list[dict]:
        """Read every discovery checkpoint for one platform, oldest filename first."""
        disc_dir = self.engagement_dir(engagement_id) / self.DISCOVERY_DIR
        paths = sorted(disc_dir.glob(f"{platform}_*.json")) if disc_dir.exists() else []
        if not paths and not allow_empty:
            raise FileNotFoundError(
                f"No {platform} discovery checkpoints found for engagement "
                f"'{engagement_id}' in {disc_dir}. Run `cna discover {platform}` first."
            )
        return [json.loads(p.read_text(encoding="utf-8")) for p in paths]

    def load_findings_report(self, engagement_id: str) -> FindingsReport:
        """Load the FindingsReport written by `write_findings_report` (TODO.md T-412).

        Raises:
            FileNotFoundError: If no report has been written. Run `cna analyze` first.
        """
        return FindingsReport(**json.loads(self.load_findings_report_json(engagement_id)))

    def load_findings_report_json(self, engagement_id: str) -> str:
        """Return the raw FindingsReport JSON text (TODO.md T-412).

        `cna publish` checksums this exact byte content for deliverable
        staleness detection (DD-013), so it must be the file verbatim — not a
        re-serialisation.

        Raises:
            FileNotFoundError: If no report has been written. Run `cna analyze` first.
        """
        report_path = (
            self.engagement_dir(engagement_id) / self.REPORTS_DIR / self.FINDINGS_REPORT_FILE
        )
        if not report_path.exists():
            raise FileNotFoundError(
                f"No FindingsReport found for engagement '{engagement_id}' at "
                f"{report_path}. Run `cna analyze` first."
            )
        return report_path.read_text(encoding="utf-8")

    def load_deliverable_manifest(self, engagement_id: str) -> dict:
        """Load the manifest written by `write_deliverable_manifest` (TODO.md T-412).

        Returns the `DeliverableManifest.to_dict()` shape:
        `{engagement_id, created_at, total_deliverables, records: [...]}`.

        Raises:
            FileNotFoundError: If no manifest exists. Run `cna report generate` first.
        """
        manifest_path = (
            self.engagement_dir(engagement_id) / self.REPORTS_DIR / self.DELIVERABLE_MANIFEST_FILE
        )
        if not manifest_path.exists():
            raise FileNotFoundError(
                f"No deliverable manifest found for engagement '{engagement_id}' at "
                f"{manifest_path}. Run `cna report generate` first."
            )
        return json.loads(manifest_path.read_text(encoding="utf-8"))

    def write_access_record(self, engagement_id: str, record: dict) -> Path:
        """Persist the access-link metadata record from `cna publish` (TODO.md T-412).

        Record file: access_record.json (engagement root — engagement-level
        metadata, not a deliverable). Only metadata is stored; the signed URL
        itself is never written (see AccessManager).
        """
        eng_dir = self.engagement_dir(engagement_id)
        eng_dir.mkdir(parents=True, exist_ok=True)
        record_path = eng_dir / self.ACCESS_RECORD_FILE
        self._atomic_write(record_path, record)
        logger.debug("Access record written: %s", record_path)
        return record_path

    def load_access_record(self, engagement_id: str) -> dict:
        """Load the access record written by `write_access_record` (TODO.md T-412).

        Raises:
            FileNotFoundError: If nothing has been published. Run `cna publish run` first.
        """
        record_path = self.engagement_dir(engagement_id) / self.ACCESS_RECORD_FILE
        if not record_path.exists():
            raise FileNotFoundError(
                f"No access record found for engagement '{engagement_id}' at "
                f"{record_path}. Run `cna publish run` first."
            )
        return json.loads(record_path.read_text(encoding="utf-8"))

    def get_delivery_date(self, engagement_id: str) -> str | None:
        """Return the earliest recorded delivery date for this engagement (DD-019).

        Prefers the ``first_delivered_at`` copied from the write-once storage
        marker (board CORE #350), else the record's ``issued_at``. ``cna publish
        run`` uses it only as evidence that the engagement was delivered before;
        the authoritative anchor is the marker in the publish storage. Returns
        None when nothing has been published from this data directory.
        """
        try:
            record = self.load_access_record(engagement_id)
        except FileNotFoundError:
            return None
        return record.get("first_delivered_at") or record.get("issued_at")

    @staticmethod
    def _atomic_write(path: Path, data: dict) -> None:
        """Write JSON atomically: write to .tmp then rename."""
        tmp_path = path.with_suffix(".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
        tmp_path.replace(path)

    @property
    def output_paths(self):
        """Returns the standard output path structure spec.

        Closes TODO_PhaseA: output/ directory has no structure defined.
        """
        return {
            "discovery": "{data_dir}/{engagement_id}/discovery/{platform}_{account_id}.json",
            "diagrams": "{data_dir}/{engagement_id}/diagrams/{type}/{name}.{ext}",
            "reports": "{data_dir}/{engagement_id}/reports/{type}/{name}.{ext}",
            "audit_log": "{data_dir}/{engagement_id}/audit.jsonl",
            "engagement": "{data_dir}/{engagement_id}/engagement.json",
        }


# Exceptions (see also cna/core/exceptions.py)
class EngagementNotFoundError(Exception):
    pass


class EngagementLockError(Exception):
    pass
