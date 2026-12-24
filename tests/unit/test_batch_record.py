"""Unit tests for cna.core.batch_record (BUILD-03).

Synthetic checkpoints only — no cloud, no network. Covers export/import
round-trip, idempotency, newest-by-timestamp conflict, integrity (tampered /
truncated refused with no partial write), schema compatibility (board CORE
#246: semver-compatible rather than exact-match), no-secrets, and the optional
passphrase encryption round-trip.
"""

from __future__ import annotations

import io
import json
import logging
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from cna.core import batch_record
from cna.core.batch_record import (
    BATCH_RECORD_SCHEMA_VERSION,
    BatchRecordError,
    export_batch_record,
    import_batch_record,
)
from cna.core.persistence import EngagementStore
from cna.core.topology_schema import TOPOLOGY_SCHEMA_VERSION


def _store(tmp_path: Path) -> EngagementStore:
    return EngagementStore(data_dir=tmp_path)


def _write_checkpoint(store, eng, platform, data) -> Path:
    return store.write_discovery_checkpoint(
        eng, platform, data.get("account_id") or data["subscription_id"], data
    )


def _aws_ckpt(account_id="123456789012", region="us-east-1", discovered_at="2026-10-01T00:00:00Z"):
    return {"account_id": account_id, "region": region, "discovered_at": discovered_at}


def _azure_ckpt(sub_id="sub-1", tenant="ten-1", discovered_at="2026-10-01T00:00:00Z"):
    return {
        "subscription_id": sub_id,
        "subscription_name": "s",
        "tenant_id": tenant,
        "discovered_at": discovered_at,
    }


class TestRoundTrip:
    def test_export_then_import_into_fresh_store(self, tmp_path):
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        _write_checkpoint(src, "eng-a", "azure", _azure_ckpt())
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip", label="cust")
        assert rec.is_file()

        dst = _store(tmp_path / "dst")
        result = import_batch_record(dst, "eng-b", rec)
        assert sorted(result.imported) == ["123456789012", "sub-1"]
        # reassembly picks them up as if discovered live
        aws = dst.load_aws_topology("eng-b")
        azure = dst.load_azure_topology("eng-b")
        assert aws.regions[0].account_id == "123456789012"
        assert azure.subscriptions[0].subscription_id == "sub-1"

    def test_export_selected_source_only(self, tmp_path):
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt("111111111111"))
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt("222222222222"))
        rec = export_batch_record(src, "eng-a", ["111111111111"], tmp_path / "rec.zip")
        with zipfile.ZipFile(rec) as zf:
            manifest = json.loads(zf.read("manifest.json"))
        ids = [c["source_id"] for c in manifest["checkpoints"]]
        assert ids == ["111111111111"]

    def test_batch_round_trip_leaves_skipped_accounts_local(self, tmp_path):
        """CORE #311: skip metadata is neither exported nor changed by import."""
        from cna.core.topology_schema import AWSSkippedAccount

        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        src.write_aws_skipped_accounts(
            "eng-a", [AWSSkippedAccount(account_id="222222222222", reason="assume_role_denied")]
        )
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        with zipfile.ZipFile(rec) as zf:
            names = zf.namelist()
            manifest = json.loads(zf.read("manifest.json"))
        assert not any("skipped" in n for n in names)
        assert [c["source_id"] for c in manifest["checkpoints"]] == ["123456789012"]

        dst = _store(tmp_path / "dst")
        local_skips = [AWSSkippedAccount(account_id="333333333333", reason="auth_error")]
        dst.write_aws_skipped_accounts("eng-b", local_skips)

        result = import_batch_record(dst, "eng-b", rec)

        assert result.imported == ["123456789012"]
        assert dst.load_aws_topology("eng-b").skipped_accounts == local_skips


class TestIdempotencyAndConflict:
    def test_reimport_same_record_is_idempotent(self, tmp_path):
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        dst = _store(tmp_path / "dst")
        import_batch_record(dst, "eng-b", rec)
        second = import_batch_record(dst, "eng-b", rec)
        assert second.imported == []
        assert second.skipped == ["123456789012"]
        # exactly one checkpoint on disk
        disc = tmp_path / "dst" / "eng-b" / "discovery"
        assert len(list(disc.glob("aws_*.json"))) == 1

    def test_newer_wins_on_conflict(self, tmp_path):
        dst = _store(tmp_path / "dst")
        _write_checkpoint(dst, "eng-b", "aws", _aws_ckpt(discovered_at="2026-01-01T00:00:00Z"))
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt(discovered_at="2026-10-01T00:00:00Z"))
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        result = import_batch_record(dst, "eng-b", rec, conflict="newest")
        assert result.replaced == ["123456789012"]
        loaded = json.loads(
            (tmp_path / "dst" / "eng-b" / "discovery" / "aws_123456789012.json").read_text()
        )
        assert loaded["discovered_at"] == "2026-10-01T00:00:00Z"

    def test_older_does_not_replace(self, tmp_path):
        dst = _store(tmp_path / "dst")
        _write_checkpoint(dst, "eng-b", "aws", _aws_ckpt(discovered_at="2026-10-01T00:00:00Z"))
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt(discovered_at="2026-01-01T00:00:00Z"))
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        result = import_batch_record(dst, "eng-b", rec, conflict="newest")
        assert result.skipped == ["123456789012"]

    def test_refuse_conflict_aborts(self, tmp_path):
        dst = _store(tmp_path / "dst")
        _write_checkpoint(dst, "eng-b", "aws", _aws_ckpt(discovered_at="2026-01-01T00:00:00Z"))
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt(discovered_at="2026-10-01T00:00:00Z"))
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        with pytest.raises(BatchRecordError):
            import_batch_record(dst, "eng-b", rec, conflict="refuse")


class TestIntegrity:
    def _tamper(self, rec: Path) -> Path:
        with zipfile.ZipFile(rec) as zf:
            members = {n: zf.read(n) for n in zf.namelist()}
        # corrupt a checkpoint body without updating the manifest checksum
        ckpt_name = next(n for n in members if n.startswith("checkpoints/"))
        members[ckpt_name] = members[ckpt_name] + b" "
        out = rec.with_name("tampered.zip")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for n, d in members.items():
                zf.writestr(n, d)
        out.write_bytes(buf.getvalue())
        return out

    def test_tampered_checksum_refused_no_partial_write(self, tmp_path):
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        _write_checkpoint(src, "eng-a", "azure", _azure_ckpt())
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        tampered = self._tamper(rec)
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError):
            import_batch_record(dst, "eng-b", tampered)
        # validate-all-then-write-all: NOTHING written on failure
        disc = tmp_path / "dst" / "eng-b" / "discovery"
        assert not disc.exists() or not list(disc.glob("*.json"))

    def test_truncated_zip_refused(self, tmp_path):
        bad = tmp_path / "bad.zip"
        bad.write_bytes(b"not a zip at all")
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError):
            import_batch_record(dst, "eng-b", bad)


class TestSchemaGuard:
    def test_incompatible_schema_refused(self, tmp_path):
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        # rewrite the manifest with a bad schema version
        with zipfile.ZipFile(rec) as zf:
            members = {n: zf.read(n) for n in zf.namelist()}
        m = json.loads(members["manifest.json"])
        m["schema_version"] = "9.9.9"
        members["manifest.json"] = json.dumps(m).encode()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for n, d in members.items():
                zf.writestr(n, d)
        rec.write_bytes(buf.getvalue())
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError):
            import_batch_record(dst, "eng-b", rec)

    def test_topology_schema_version_recorded(self, tmp_path):
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        with zipfile.ZipFile(rec) as zf:
            m = json.loads(zf.read("manifest.json"))
        assert m["topology_schema_version"] == TOPOLOGY_SCHEMA_VERSION


class TestEncryption:
    def test_encrypt_roundtrip(self, tmp_path):
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        rec = export_batch_record(
            src, "eng-a", None, tmp_path / "rec.enc", encrypt=True, passphrase="pw"
        )
        # encrypted: the magic-prefixed blob is not a valid zip
        with pytest.raises(zipfile.BadZipFile):
            zipfile.ZipFile(rec)
        dst = _store(tmp_path / "dst")
        result = import_batch_record(dst, "eng-b", rec, passphrase="pw")
        assert result.imported == ["123456789012"]

    def test_wrong_passphrase_fails(self, tmp_path):
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        rec = export_batch_record(
            src, "eng-a", None, tmp_path / "rec.enc", encrypt=True, passphrase="right"
        )
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError):
            import_batch_record(dst, "eng-b", rec, passphrase="wrong")

    def test_encrypted_without_passphrase_refused(self, tmp_path):
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        rec = export_batch_record(
            src, "eng-a", None, tmp_path / "rec.enc", encrypt=True, passphrase="pw"
        )
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError):
            import_batch_record(dst, "eng-b", rec)


class TestEmpty:
    def test_export_with_no_checkpoints_errors(self, tmp_path):
        src = _store(tmp_path / "src")
        src.engagement_dir("eng-a").mkdir(parents=True)
        (src.engagement_dir("eng-a") / "discovery").mkdir()
        with pytest.raises(BatchRecordError):
            export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")


class TestSchemaCompatibility:
    """Version gates compare on compatibility, not identity (board CORE #246).

    PR #245 bumped TOPOLOGY_SCHEMA_VERSION 1.3.0 -> 1.4.0 for a purely additive
    change, and the exact-match gate refused every record exported at 1.3.0.
    These pin each branch of the replacement.
    """

    @staticmethod
    def _rewrite_manifest(rec: Path, **version_fields: str) -> Path:
        """Rewrite a real exported record's manifest version fields in place."""
        with zipfile.ZipFile(rec) as zf:
            members = {n: zf.read(n) for n in zf.namelist()}
        manifest = json.loads(members["manifest.json"])
        manifest.update(version_fields)
        members["manifest.json"] = json.dumps(manifest).encode()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, data in members.items():
                zf.writestr(name, data)
        rec.write_bytes(buf.getvalue())
        return rec

    @staticmethod
    def _bump(version: str, *, major: int = 0, minor: int = 0, patch: int = 0) -> str:
        parts = [int(p) for p in version.split(".")]
        return f"{parts[0] + major}.{parts[1] + minor}.{parts[2] + patch}"

    def _record_at(self, tmp_path, **version_fields: str) -> Path:
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        return self._rewrite_manifest(rec, **version_fields)

    # ── accept: the record is older in MINOR than this appliance ──────────

    def test_older_topology_minor_is_accepted(self, tmp_path):
        older = self._bump(TOPOLOGY_SCHEMA_VERSION, minor=-1)
        rec = self._record_at(tmp_path, topology_schema_version=older)
        dst = _store(tmp_path / "dst")
        assert import_batch_record(dst, "eng-b", rec).imported == ["123456789012"]

    def test_older_record_schema_minor_is_accepted(self, tmp_path):
        # Envelope schema gets the same treatment as the topology schema.
        newer_reader = self._bump(BATCH_RECORD_SCHEMA_VERSION, minor=1)
        rec = self._record_at(tmp_path, schema_version=BATCH_RECORD_SCHEMA_VERSION)
        dst = _store(tmp_path / "dst")
        with mock.patch.object(batch_record, "BATCH_RECORD_SCHEMA_VERSION", newer_reader):
            assert import_batch_record(dst, "eng-b", rec).imported == ["123456789012"]

    def test_pr_245_regression_a_1_3_0_record_loads_and_new_counters_default_to_zero(
        self, tmp_path
    ):
        """The exact case PR #245 broke: an additive minor bump must not invalidate.

        The checkpoint carries a v1.3.0-shaped `observability` block with none of
        the five `*_not_checked` counters #245 added. It must import, and those
        counters must read 0.
        """
        v130_observability = {
            "nsg_flow_logs_enabled": 1,
            "nsg_flow_logs_total": 2,
            "gateways_with_diagnostics": 1,
            "gateways_total": 3,
            "bastion_with_diagnostics": 0,
            "bastion_total": 1,
            "firewalls_with_diagnostics": 1,
            "firewalls_total": 1,
            "appgw_with_diagnostics": 0,
            "appgw_total": 2,
            "lb_with_diagnostics": 1,
            "lb_total": 4,
        }
        ckpt = _azure_ckpt()
        ckpt["observability"] = v130_observability

        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "azure", ckpt)
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        self._rewrite_manifest(rec, topology_schema_version="1.3.0")

        dst = _store(tmp_path / "dst")
        assert import_batch_record(dst, "eng-b", rec).imported == ["sub-1"]

        obs = dst.load_azure_topology("eng-b").subscriptions[0].observability
        assert obs is not None
        # pre-existing v1.3.0 values survive the forward read
        assert obs.gateways_total == 3
        assert obs.lb_with_diagnostics == 1
        # every counter added in v1.4.0 defaults to 0
        assert obs.gateways_not_checked == 0
        assert obs.bastion_not_checked == 0
        assert obs.firewalls_not_checked == 0
        assert obs.appgw_not_checked == 0
        assert obs.lb_not_checked == 0

    # ── patch is ignored entirely ─────────────────────────────────────────

    @pytest.mark.parametrize("delta", [-1, 1, 99])
    def test_patch_difference_is_ignored(self, tmp_path, delta):
        major, minor, patch = (int(p) for p in TOPOLOGY_SCHEMA_VERSION.split("."))
        rec = self._record_at(
            tmp_path, topology_schema_version=f"{major}.{minor}.{max(patch + delta, 0)}"
        )
        dst = _store(tmp_path / "dst")
        assert import_batch_record(dst, "eng-b", rec).imported == ["123456789012"]

    # ── refuse: newer MINOR, i.e. a record this appliance may not understand ──

    def test_newer_topology_minor_refused_naming_the_direction(self, tmp_path):
        newer = self._bump(TOPOLOGY_SCHEMA_VERSION, minor=1)
        rec = self._record_at(tmp_path, topology_schema_version=newer)
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError) as exc:
            import_batch_record(dst, "eng-b", rec)
        message = str(exc.value)
        assert "newer appliance" in message
        assert newer in message
        assert TOPOLOGY_SCHEMA_VERSION in message
        assert "upgrade the appliance" in message

    def test_newer_record_schema_minor_refused(self, tmp_path):
        newer = self._bump(BATCH_RECORD_SCHEMA_VERSION, minor=1)
        rec = self._record_at(tmp_path, schema_version=newer)
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError, match="newer appliance"):
            import_batch_record(dst, "eng-b", rec)

    # ── refuse: differing MAJOR ───────────────────────────────────────────

    def test_newer_major_refused(self, tmp_path):
        rec = self._record_at(
            tmp_path, topology_schema_version=self._bump(TOPOLOGY_SCHEMA_VERSION, major=1)
        )
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError, match="major version differs"):
            import_batch_record(dst, "eng-b", rec)

    def test_older_major_refused(self, tmp_path):
        # 0.9.0 is "older" in every component, and still incompatible.
        rec = self._record_at(tmp_path, topology_schema_version="0.9.0")
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError, match="major version differs"):
            import_batch_record(dst, "eng-b", rec)

    def test_record_schema_major_refused(self, tmp_path):
        rec = self._record_at(tmp_path, schema_version="9.9.9")
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError, match="major version differs"):
            import_batch_record(dst, "eng-b", rec)

    # ── refuse: malformed / non-semver, fail closed ───────────────────────

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "1.4",
            "1",
            "v1.4.0",
            "1.4.0-rc1",
            "1.4.0.1",
            "1.x.0",
            "latest",
            "1.4.0 ; DROP",
            "  ",
        ],
    )
    def test_malformed_topology_version_fails_closed(self, tmp_path, bad):
        rec = self._record_at(tmp_path, topology_schema_version=bad)
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError, match="not a MAJOR.MINOR.PATCH"):
            import_batch_record(dst, "eng-b", rec)
        # fail-closed means no partial write either
        disc = tmp_path / "dst" / "eng-b" / "discovery"
        assert not disc.exists() or not list(disc.glob("*.json"))

    @pytest.mark.parametrize("bad", ["", "1.0", "not-a-version"])
    def test_malformed_record_schema_version_fails_closed(self, tmp_path, bad):
        rec = self._record_at(tmp_path, schema_version=bad)
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError, match="not a MAJOR.MINOR.PATCH"):
            import_batch_record(dst, "eng-b", rec)

    def test_missing_version_key_fails_closed(self, tmp_path):
        """A manifest with no version key at all parses to "" and is refused."""
        src = _store(tmp_path / "src")
        _write_checkpoint(src, "eng-a", "aws", _aws_ckpt())
        rec = export_batch_record(src, "eng-a", None, tmp_path / "rec.zip")
        with zipfile.ZipFile(rec) as zf:
            members = {n: zf.read(n) for n in zf.namelist()}
        manifest = json.loads(members["manifest.json"])
        del manifest["topology_schema_version"]
        members["manifest.json"] = json.dumps(manifest).encode()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, data in members.items():
                zf.writestr(name, data)
        rec.write_bytes(buf.getvalue())
        dst = _store(tmp_path / "dst")
        with pytest.raises(BatchRecordError, match="not a MAJOR.MINOR.PATCH"):
            import_batch_record(dst, "eng-b", rec)

    # ── the accept path is distinguishable from the refusal in logs ───────

    def test_accepting_an_older_record_is_logged(self, tmp_path, caplog):
        older = self._bump(TOPOLOGY_SCHEMA_VERSION, minor=-1)
        rec = self._record_at(tmp_path, topology_schema_version=older)
        dst = _store(tmp_path / "dst")
        with caplog.at_level(logging.INFO, logger="cna.core.batch_record"):
            import_batch_record(dst, "eng-b", rec)
        assert any(
            "predates this appliance" in r.getMessage() and older in r.getMessage()
            for r in caplog.records
        )
