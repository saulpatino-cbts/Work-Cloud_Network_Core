"""Board CORE #351 — the trusted engagement bundle. Synthetic data only."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from click.testing import CliRunner

from cna.cli.main import cli
from cna.delivery_portal.engagement_bundle import (
    BUNDLE_MANIFEST_NAME,
    EXIT_REFUSED,
    BundleError,
    artifact_name,
    create_bundle,
    extract_bundle,
    sha256_file,
)

EID = "acme-20261226-0001"
ENV = "prod"


@pytest.fixture
def engagement(tmp_path) -> Path:
    data = tmp_path / "engagements"
    reports = data / EID / "reports"
    reports.mkdir(parents=True)
    (reports / "executive.html").write_text("<html>synthetic</html>", "utf-8")
    (reports / "technical.md").write_text("# synthetic", "utf-8")
    records = [
        {"label": "Executive", "path": str(reports / "executive.html"), "format": "html"},
        {"label": "Technical", "path": "reports/technical.md", "format": "md"},
    ]
    (data / EID / "deliverable_manifest.json").write_text(
        json.dumps({"engagement_id": EID, "records": records}), "utf-8"
    )
    (data / EID / "findings_report.json").write_text("{}", "utf-8")
    (data / EID / "access_record.json").write_text("{}", "utf-8")
    return data


def _create(engagement: Path, out: Path):
    return create_bundle(EID, ENV, engagement, out, build_sha="abc1234", cna_version="0.0.0")


class TestCreate:
    def test_round_trip_extracts_a_publishable_tree(self, engagement, tmp_path):
        bundle = _create(engagement, tmp_path / "out")
        assert bundle.archive.name == f"{artifact_name(EID, ENV)}.tar.gz"
        dest = tmp_path / "root"
        manifest = extract_bundle(bundle.archive, EID, ENV, dest, expected_sha256=bundle.sha256)
        assert manifest["build_sha"] == "abc1234"
        deliverables = json.loads((dest / EID / "deliverable_manifest.json").read_text())
        for record in deliverables["records"]:
            assert not Path(record["path"]).is_absolute()
            assert (dest / EID / record["path"]).is_file()
        assert not (dest / EID / "access_record.json").exists()
        assert (dest / EID / "reports" / "executive.html").read_text() == "<html>synthetic</html>"

    def test_the_same_inputs_give_the_same_digest(self, engagement, tmp_path):
        first = _create(engagement, tmp_path / "a")
        second = _create(engagement, tmp_path / "b")
        assert first.sha256 == second.sha256

    def test_a_deliverable_outside_the_engagement_is_refused(self, engagement, tmp_path):
        outside = tmp_path / "secret.txt"
        outside.write_text("x")
        manifest = engagement / EID / "deliverable_manifest.json"
        manifest.write_text(json.dumps({"records": [{"label": "x", "path": str(outside)}]}))
        with pytest.raises(BundleError, match="outside"):
            _create(engagement, tmp_path / "out")

    @pytest.mark.parametrize(("eid", "env"), [("../x", ENV), (EID, "Prod"), (EID, "")])
    def test_bad_identifiers_are_refused(self, eid, env):
        with pytest.raises(BundleError):
            artifact_name(eid, env)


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


GOOD = {f"{EID}/deliverable_manifest.json": b'{"records": []}'}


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
    "hardlink": [_special(f"{EID}/hard", tarfile.LNKTYPE, f"{EID}/deliverable_manifest.json")],
    "device": [_special(f"{EID}/dev", tarfile.CHRTYPE)],
    "fifo": [_special(f"{EID}/fifo", tarfile.FIFOTYPE)],
    "duplicate": [_file(f"{EID}/deliverable_manifest.json", b"{}")],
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
            extract_bundle(archive, EID, ENV, dest, expected_sha256=digest)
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
            extract_bundle(archive, EID, env, tmp_path / "r", expected_sha256=digest)

    def test_tampered_content_is_refused_and_cleaned_up(self, tmp_path):
        archive = tmp_path / "b.tar.gz"
        digest = _write_archive(
            archive,
            [
                _file(BUNDLE_MANIFEST_NAME, _manifest(GOOD)),
                _file(f"{EID}/deliverable_manifest.json", b'{"records": [1]}'),
            ],
        )
        dest = tmp_path / "root"
        dest.mkdir()
        with pytest.raises(BundleError, match="does not match"):
            extract_bundle(archive, EID, ENV, dest, expected_sha256=digest)
        assert list(dest.iterdir()) == []

    def test_a_digest_other_than_the_attested_one_is_refused(self, engagement, tmp_path):
        bundle = _create(engagement, tmp_path / "out")
        with pytest.raises(BundleError, match="attested"):
            extract_bundle(bundle.archive, EID, ENV, tmp_path / "r", expected_sha256="0" * 64)

    def test_a_non_empty_root_is_refused(self, engagement, tmp_path):
        bundle = _create(engagement, tmp_path / "out")
        dest = tmp_path / "root"
        dest.mkdir()
        (dest / "leftover").write_text("x")
        with pytest.raises(BundleError, match="empty"):
            extract_bundle(bundle.archive, EID, ENV, dest, expected_sha256=bundle.sha256)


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
