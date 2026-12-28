"""Board CORE #351 — the trusted engagement bundle. Synthetic data only."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
from pathlib import Path

import pytest
from click.testing import CliRunner

from cna.cli.main import cli
from cna.delivery_portal import engagement_bundle
from cna.delivery_portal.bundle_extract import extract_bundle
from cna.delivery_portal.engagement_bundle import (
    BUNDLE_MANIFEST_NAME,
    EXIT_REFUSED,
    BundleError,
    BundleProvenance,
    BundleScope,
    create_bundle,
    sha256_file,
)

EID = "acme-20261226-0001"
ENV = "prod"
SCOPE = BundleScope(EID, ENV)


SOURCE_MTIME = 1_790_000_000
HTML = {"format": "html", "lang": "en"}


@pytest.fixture
def engagement(tmp_path, monkeypatch) -> Path:
    """The layout `cna report generate` leaves behind, with a relative --data-dir."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    data = tmp_path / "engagements"
    reports = data / EID / "reports"
    deliverables = data / EID / "deliverables"
    reports.mkdir(parents=True)
    deliverables.mkdir()
    (deliverables / "executive.html").write_text("<html>synthetic</html>", "utf-8")
    (deliverables / "technical.md").write_text("# synthetic", "utf-8")
    records = [
        {"label": "Executive", "path": str(deliverables / "executive.html"), **HTML},
        # RenderPipeline writes paths as given: relative to the working directory.
        {"label": "Technical", "path": f"engagements/{EID}/deliverables/technical.md", **HTML},
    ]
    (reports / "deliverable_manifest.json").write_text(
        json.dumps({"engagement_id": EID, "records": records}), "utf-8"
    )
    (reports / "findings_report.json").write_text("{}", "utf-8")
    (data / EID / "access_record.json").write_text("{}", "utf-8")
    for path in (*reports.iterdir(), *deliverables.iterdir()):
        os.utime(path, (SOURCE_MTIME, SOURCE_MTIME))
    return data


def _create(engagement: Path, out: Path):
    return create_bundle(SCOPE, engagement, out, BundleProvenance("0.0.0", "abc1234"))


class TestCreate:
    def test_round_trip_extracts_a_publishable_tree(self, engagement, tmp_path):
        bundle = _create(engagement, tmp_path / "out")
        assert bundle.archive.name == f"{SCOPE.artifact_name}.tar.gz"
        dest = tmp_path / "root"
        manifest = extract_bundle(bundle.archive, SCOPE, dest, bundle.sha256)
        assert manifest["build_sha"] == "abc1234"
        deliverables = json.loads(
            (dest / EID / "reports" / "deliverable_manifest.json").read_text()
        )
        for record in deliverables["records"]:
            assert not Path(record["path"]).is_absolute()
            assert (dest / EID / record["path"]).is_file()
        assert deliverables["path_base"] == "engagement"
        assert (dest / EID / "reports" / "findings_report.json").is_file()
        assert not (dest / EID / "access_record.json").exists()
        executive = dest / EID / "deliverables" / "executive.html"
        assert executive.read_text() == "<html>synthetic</html>"

    def test_the_same_inputs_give_the_same_digest_at_any_wall_clock_time(
        self, engagement, tmp_path
    ):
        first = _create(engagement, tmp_path / "a")
        # No wall clock is read: created_at is the newest source file's mtime.
        with tarfile.open(first.archive) as tar:
            member = tar.extractfile(BUNDLE_MANIFEST_NAME)
            assert member is not None
            created_at = json.loads(member.read())["created_at"]
        assert created_at == "2026-09-21T14:13:20Z"  # SOURCE_MTIME
        second = _create(engagement, tmp_path / "b")
        assert first.sha256 == second.sha256

    def test_source_date_epoch_sets_created_at(self, engagement, tmp_path, monkeypatch):
        monkeypatch.setenv("SOURCE_DATE_EPOCH", "0")
        bundle = _create(engagement, tmp_path / "out")
        manifest = extract_bundle(bundle.archive, SCOPE, tmp_path / "r", bundle.sha256)
        assert manifest["created_at"] == "1970-01-01T00:00:00Z"

    def test_a_bundled_manifest_rebundles(self, engagement, tmp_path):
        bundle = _create(engagement, tmp_path / "out")
        extract_bundle(bundle.archive, SCOPE, tmp_path / "root", bundle.sha256)
        again = _create(tmp_path / "root", tmp_path / "again")
        assert again.file_count == bundle.file_count

    @pytest.mark.parametrize("alias", ["direct", "hardlink"])
    def test_the_access_record_is_never_bundled(self, engagement, tmp_path, alias):
        eng = engagement / EID
        target = eng / "access_record.json"
        if alias == "hardlink":
            target = eng / "deliverables" / "looks-harmless.json"
            os.link(eng / "access_record.json", target)
        manifest = eng / "reports" / "deliverable_manifest.json"
        manifest.write_text(
            json.dumps(
                {"engagement_id": EID, "records": [{"label": "x", "path": str(target), **HTML}]}
            )
        )
        with pytest.raises(BundleError, match="access record"):
            _create(engagement, tmp_path / "out")

    def test_a_manifest_for_another_engagement_is_refused(self, engagement, tmp_path):
        manifest = engagement / EID / "reports" / "deliverable_manifest.json"
        body = json.loads(manifest.read_text())
        manifest.write_text(json.dumps({**body, "engagement_id": "other-0001"}))
        with pytest.raises(BundleError, match="different engagement"):
            _create(engagement, tmp_path / "out")

    @pytest.mark.parametrize("alias", ["symlinked-reports-dir", "hardlinked-access-record"])
    def test_the_findings_report_gets_the_deliverable_checks(self, engagement, tmp_path, alias):
        eng = engagement / EID
        findings = eng / "reports" / "findings_report.json"
        if alias == "hardlinked-access-record":
            findings.unlink()
            os.link(eng / "access_record.json", findings)
        else:
            outside = tmp_path / "outside-reports"
            (eng / "reports").rename(outside)
            try:
                (eng / "reports").symlink_to(outside, target_is_directory=True)
            except OSError:
                pytest.skip("creating symlinks needs a privilege this host lacks")
        with pytest.raises(BundleError):
            _create(engagement, tmp_path / "out")

    @pytest.mark.parametrize("name", ["index.html", ".cna-first-delivery.json"])
    def test_creation_refuses_reserved_upload_names(self, engagement, tmp_path, name):
        eng = engagement / EID
        (eng / "deliverables" / name).write_text("x")
        manifest = eng / "reports" / "deliverable_manifest.json"
        body = json.loads(manifest.read_text())
        body["records"].append({"label": "x", "path": str(eng / "deliverables" / name), **HTML})
        manifest.write_text(json.dumps(body))
        with pytest.raises(BundleError, match="reserved"):
            _create(engagement, tmp_path / "out")

    def test_creation_applies_the_extraction_limits(self, engagement, tmp_path, monkeypatch):
        monkeypatch.setattr(engagement_bundle, "MAX_MEMBERS", 3)
        with pytest.raises(BundleError, match="limits"):
            _create(engagement, tmp_path / "out")

    def test_a_deliverable_outside_the_engagement_is_refused(self, engagement, tmp_path):
        outside = tmp_path / "secret.txt"
        outside.write_text("x")
        manifest = engagement / EID / "reports" / "deliverable_manifest.json"
        manifest.write_text(
            json.dumps(
                {"engagement_id": EID, "records": [{"label": "x", "path": str(outside), **HTML}]}
            )
        )
        with pytest.raises(BundleError, match="outside"):
            _create(engagement, tmp_path / "out")

    @pytest.mark.parametrize(("eid", "env"), [("../x", ENV), (EID, "Prod"), (EID, "")])
    def test_bad_identifiers_are_refused(self, eid, env):
        with pytest.raises(BundleError):
            BundleScope(eid, env)


def _write_archive(path: Path, members: list[tuple[tarfile.TarInfo, bytes | None]]) -> str:
    with tarfile.open(path, "w:gz") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return sha256_file(path)


def _file(name: str, data: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def _manifest(files: dict[str, bytes], **overrides) -> bytes:
    body = {
        "schema_version": 1,
        "kind": "cna-engagement-bundle",
        "engagement_id": EID,
        "environment": ENV,
        "files": [
            {"path": n, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)}
            for n, d in files.items()
        ],
        **overrides,
    }
    return json.dumps(body).encode()


def _deliverables(*paths: str, **overrides) -> bytes:
    body = {
        "engagement_id": EID,
        "path_base": "engagement",
        "records": [{"label": p, "path": p, **HTML} for p in paths],
        **overrides,
    }
    return json.dumps(body).encode()


GOOD = {
    f"{EID}/reports/deliverable_manifest.json": _deliverables("deliverables/a.html"),
    f"{EID}/deliverables/a.html": b"<html>synthetic</html>",
}


def _special(name: str, kind: bytes, linkname: str = "") -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    return info, None


HOSTILE = {
    "absolute-path": [_file("/etc/cron.d/x", b"x")],
    "traversal": [_file(f"{EID}/../../x", b"x")],
    "backslash": [_file(f"{EID}\\..\\x", b"x")],
    "outside-engagement": [_file("other-engagement/x", b"x")],
    "symlink": [_special(f"{EID}/link", tarfile.SYMTYPE, "/home/runner/.azure")],
    "hardlink": [
        _special(f"{EID}/hard", tarfile.LNKTYPE, f"{EID}/reports/deliverable_manifest.json")
    ],
    "device": [_special(f"{EID}/dev", tarfile.CHRTYPE)],
    "fifo": [_special(f"{EID}/fifo", tarfile.FIFOTYPE)],
    "duplicate": [_file(f"{EID}/reports/deliverable_manifest.json", b"{}")],
    "unlisted-extra-file": [_file(f"{EID}/extra.html", b"x")],
}


class TestExtractRefusals:
    @pytest.mark.parametrize("extra", list(HOSTILE.values()), ids=list(HOSTILE))
    def test_hostile_members_are_refused_before_anything_is_written(self, tmp_path, extra):
        archive = tmp_path / "b.tar.gz"
        members = [
            _file(BUNDLE_MANIFEST_NAME, _manifest(GOOD)),
            *[_file(n, d) for n, d in GOOD.items()],
            *extra,
        ]
        digest = _write_archive(archive, members)
        dest = tmp_path / "root"
        with pytest.raises(BundleError):
            extract_bundle(archive, SCOPE, dest, digest)
        assert not dest.exists()

    @pytest.mark.parametrize(
        ("overrides", "eid", "env"),
        [({}, "other-0001", ENV), ({}, EID, "staging"), ({"schema_version": 2}, EID, ENV)],
        ids=["wrong-engagement", "wrong-environment", "unknown-schema"],
    )
    def test_scope_mismatch_is_refused(self, tmp_path, overrides, eid, env):
        archive = tmp_path / "b.tar.gz"
        manifest = _manifest(GOOD, **overrides)
        if eid != EID:
            manifest = manifest.replace(EID.encode(), eid.encode())
            files = {n.replace(EID, eid): d for n, d in GOOD.items()}
        else:
            files = GOOD
        digest = _write_archive(
            archive,
            [_file(BUNDLE_MANIFEST_NAME, manifest), *[_file(n, d) for n, d in files.items()]],
        )
        with pytest.raises(BundleError):
            extract_bundle(archive, BundleScope(EID, env), tmp_path / "r", digest)

    def test_tampered_content_is_refused_and_cleaned_up(self, tmp_path):
        archive = tmp_path / "b.tar.gz"
        digest = _write_archive(
            archive,
            [
                _file(BUNDLE_MANIFEST_NAME, _manifest(GOOD)),
                _file(
                    f"{EID}/reports/deliverable_manifest.json",
                    GOOD[f"{EID}/reports/deliverable_manifest.json"],
                ),
                _file(f"{EID}/deliverables/a.html", b"<html>tampered</html>"),
            ],
        )
        dest = tmp_path / "root"
        dest.mkdir()
        with pytest.raises(BundleError, match="does not match"):
            extract_bundle(archive, SCOPE, dest, digest)
        assert list(dest.iterdir()) == []

    @pytest.mark.parametrize(
        "deliverables",
        [
            _deliverables("/etc/passwd"),
            _deliverables("../../outside.html"),
            _deliverables("deliverables/unlisted.html"),
            _deliverables("deliverables/a.html", path_base=None),
            _deliverables("deliverables/a.html", engagement_id="other-0001"),
            _deliverables("."),
            _deliverables("/deliverables/a.html"),
            _deliverables(
                "deliverables/a.html", records=[{"label": "a", "path": "deliverables/a.html"}]
            ),
            _deliverables("deliverables/a.html", "deliverables/.cna-first-delivery.json"),
            _deliverables("deliverables/a.html", "other/a.html"),
        ],
        ids=[
            "absolute",
            "traversal",
            "unlisted",
            "unmarked",
            "other-engagement",
            "dot",
            "leading-slash",
            "missing-fields",
            "reserved-name",
            "duplicate-basename",
        ],
    )
    def test_the_consumed_deliverable_manifest_must_name_verified_files(
        self, tmp_path, deliverables
    ):
        files = {**GOOD, f"{EID}/reports/deliverable_manifest.json": deliverables}
        archive = tmp_path / "b.tar.gz"
        digest = _write_archive(
            archive,
            [
                _file(BUNDLE_MANIFEST_NAME, _manifest(files)),
                *[_file(n, d) for n, d in files.items()],
            ],
        )
        dest = tmp_path / "root"
        with pytest.raises(BundleError):
            extract_bundle(archive, SCOPE, dest, digest)
        assert not dest.exists()

    @pytest.mark.parametrize(("limit", "value"), [("MAX_MEMBERS", 2), ("MAX_TOTAL_BYTES", 10)])
    def test_the_limits_refuse_while_reading_headers(self, tmp_path, monkeypatch, limit, value):
        from cna.delivery_portal import bundle_extract

        archive = tmp_path / "b.tar.gz"
        digest = _write_archive(
            archive,
            [_file(BUNDLE_MANIFEST_NAME, _manifest(GOOD)), *[_file(n, d) for n, d in GOOD.items()]],
        )
        monkeypatch.setattr(bundle_extract, limit, value)
        with pytest.raises(BundleError, match="too many|too large"):
            extract_bundle(archive, SCOPE, tmp_path / "r", digest)

    def test_a_negative_member_size_is_refused(self, tmp_path):
        from cna.delivery_portal.bundle_extract import _list_files

        class _Tar:
            def __init__(self):
                info = tarfile.TarInfo(f"{EID}/d")
                info.type, info.size = tarfile.DIRTYPE, -10
                self.members = iter([info])

            def next(self):
                return next(self.members, None)

        with pytest.raises(BundleError, match="negative"):
            _list_files(_Tar(), SCOPE)

    @pytest.mark.parametrize("name", [".", "./", ""])
    def test_a_dot_member_name_is_refused(self, name):
        from cna.delivery_portal.engagement_bundle import safe_member_name

        with pytest.raises(BundleError, match="unsafe"):
            safe_member_name(name, SCOPE)

    def test_a_missing_or_truncated_archive_is_a_refusal(self, engagement, tmp_path):
        with pytest.raises(BundleError):
            extract_bundle(tmp_path / "absent.tar.gz", SCOPE, tmp_path / "r", "0" * 64)
        bundle = _create(engagement, tmp_path / "out")
        truncated = tmp_path / "truncated.tar.gz"
        truncated.write_bytes(bundle.archive.read_bytes()[:200])
        with pytest.raises(BundleError, match="could not be read"):
            extract_bundle(truncated, SCOPE, tmp_path / "r", sha256_file(truncated))
        assert not (tmp_path / "r").exists()

    def test_a_file_colliding_with_a_directory_is_refused_and_cleaned_up(self, tmp_path):
        files = {**GOOD, f"{EID}/a": b"x", f"{EID}/a/b": b"y"}
        archive = tmp_path / "b.tar.gz"
        digest = _write_archive(
            archive,
            [
                _file(BUNDLE_MANIFEST_NAME, _manifest(files)),
                *[_file(n, d) for n, d in files.items()],
            ],
        )
        dest = tmp_path / "root"
        with pytest.raises(BundleError, match="could not be read or extracted"):
            extract_bundle(archive, SCOPE, dest, digest)
        assert not dest.exists()

    def test_a_digest_other_than_the_attested_one_is_refused(self, engagement, tmp_path):
        bundle = _create(engagement, tmp_path / "out")
        with pytest.raises(BundleError, match="attested"):
            extract_bundle(bundle.archive, SCOPE, tmp_path / "r", "0" * 64)

    def test_a_non_empty_root_is_refused(self, engagement, tmp_path):
        bundle = _create(engagement, tmp_path / "out")
        dest = tmp_path / "root"
        dest.mkdir()
        (dest / "leftover").write_text("x")
        with pytest.raises(BundleError, match="empty"):
            extract_bundle(bundle.archive, SCOPE, dest, bundle.sha256)


class TestCli:
    def test_create_then_extract(self, engagement, tmp_path):
        runner = CliRunner()
        created = runner.invoke(
            cli,
            ["bundle", "create", "--engagement-id", EID, "--environment", ENV,
             "--data-dir", str(engagement), "--output-dir", str(tmp_path / "out")],
            catch_exceptions=False,
        )  # fmt: skip
        assert created.exit_code == 0, created.output
        result = json.loads(created.output)
        assert result["artifact_name"] == f"engagement-bundle-{EID}-{ENV}"
        extracted = runner.invoke(
            cli,
            ["bundle", "extract", "--archive", result["archive"], "--engagement-id", EID,
             "--environment", ENV, "--expected-sha256", result["sha256"],
             "--dest", str(tmp_path / "root")],
            catch_exceptions=False,
        )  # fmt: skip
        assert extracted.exit_code == 0, extracted.output

    def test_extract_refusal_exits_3(self, engagement, tmp_path):
        bundle = _create(engagement, tmp_path / "out")
        result = CliRunner().invoke(
            cli,
            ["bundle", "extract", "--archive", str(bundle.archive), "--engagement-id", EID,
             "--environment", "staging", "--expected-sha256", bundle.sha256,
             "--dest", str(tmp_path / "root")],
        )  # fmt: skip
        assert result.exit_code == EXIT_REFUSED
        assert not (tmp_path / "root").exists()
