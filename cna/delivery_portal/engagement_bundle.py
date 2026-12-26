"""Engagement bundle: the trusted artifact a portal publish runs from (board CORE #351).

An appliance's portal publish (``320``) must not publish an artifact it cannot
trace. The Core owns the bundle format and the two commands; the appliances own
the workflow plumbing around them:

1. The ONE approved producer workflow (``refs/heads/main`` of the appliance)
   runs ``cna bundle create``. It writes ``engagement-bundle-<engagement_id>-
   <environment>.tar.gz``, uploads it as the Actions artifact of the same name
   (:func:`artifact_name`) and attests the archive's SHA-256 with
   ``actions/attest-build-provenance``.
2. ``320`` takes that run's ``run_id`` as an input, downloads only from it, runs
   ``gh attestation verify <archive> --repo <owner>/<appliance>
   --signer-workflow <owner>/<appliance>/.github/workflows/<producer>.yml
   --source-ref refs/heads/main``, and only then calls ``cna bundle extract``
   with the expected engagement, environment and digest — all before any cloud
   login.
3. ``cna bundle extract`` lists every member before writing anything and
   refuses absolute paths, ``..``, backslashes, links, devices, duplicates,
   members outside ``<engagement_id>/`` and oversize archives. It extracts into
   an empty root and then checks the tree against ``bundle-manifest.json``
   exactly: same files, same sizes, same SHA-256, same engagement and
   environment. Any refusal exits 3 and removes what it wrote.

Archive layout::

    bundle-manifest.json
    <engagement_id>/deliverable_manifest.json   (record paths engagement-relative)
    <engagement_id>/findings_report.json        (optional, staleness checksum)
    <engagement_id>/<every deliverable file the manifest lists>

``cna publish run --data-dir <root>`` then runs unchanged from the extracted
root. The access record is deliberately not bundled: the DD-019 anchor lives in
the publish storage (board CORE #350).
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

BUNDLE_SCHEMA_VERSION = 1
BUNDLE_KIND = "cna-engagement-bundle"
BUNDLE_MANIFEST_NAME = "bundle-manifest.json"
DELIVERABLE_MANIFEST_NAME = "deliverable_manifest.json"
FINDINGS_REPORT_NAME = "findings_report.json"

#: Same alphabet the API's portal publisher accepts for an engagement id.
ENGAGEMENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
ENVIRONMENT_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")

#: Extraction limits: a bundle is a handful of reports, not a dataset.
MAX_MEMBERS = 2_000
MAX_TOTAL_BYTES = 2 * 1024**3
MAX_MANIFEST_BYTES = 4 * 1024**2

#: Exit status of a refused create or extract (click's usage error is 2).
EXIT_REFUSED = 3

_READ_CHUNK = 1024 * 1024


class BundleError(RuntimeError):
    """The bundle is refused. The message names no path outside the bundle."""


def _check_ids(engagement_id: str, environment: str) -> None:
    if not ENGAGEMENT_ID_RE.fullmatch(engagement_id or ""):
        raise BundleError("engagement id must match [A-Za-z0-9_-]{1,128}")
    if not ENVIRONMENT_RE.fullmatch(environment or ""):
        raise BundleError("environment must match [a-z0-9][a-z0-9-]{0,31}")


def artifact_name(engagement_id: str, environment: str) -> str:
    """The Actions artifact name, and the archive's stem."""
    _check_ids(engagement_id, environment)
    return f"engagement-bundle-{engagement_id}-{environment}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_READ_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ── Producer ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class CreatedBundle:
    archive: Path
    sha256: str
    artifact_name: str
    file_count: int


def _relative_inside(path: Path, root: Path) -> PurePosixPath:
    resolved = path.resolve()
    try:
        rel = resolved.relative_to(root.resolve())
    except ValueError:
        raise BundleError("a deliverable lies outside the engagement directory") from None
    if path.is_symlink() or not resolved.is_file():
        raise BundleError("a deliverable is missing or is not a regular file")
    return PurePosixPath(rel.as_posix())


def _tar_add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o644
    info.mtime = 0
    tar.addfile(info, io.BytesIO(data))


def create_bundle(  # noqa: PLR0913
    engagement_id: str,
    environment: str,
    data_dir: Path,
    output_dir: Path,
    *,
    now: datetime | None = None,
    build_sha: str | None = None,
    cna_version: str | None = None,
) -> CreatedBundle:
    """Pack one engagement's deliverables into a deterministic, verifiable archive."""
    name = artifact_name(engagement_id, environment)
    eng_dir = data_dir / engagement_id
    manifest_path = eng_dir / DELIVERABLE_MANIFEST_NAME
    if not manifest_path.is_file():
        raise BundleError("no deliverable manifest; run `cna report generate` first")
    deliverables = json.loads(manifest_path.read_text("utf-8"))
    records = deliverables.get("records")
    if not isinstance(records, list) or not records:
        raise BundleError("the deliverable manifest lists no deliverables")

    members: dict[str, bytes | Path] = {}
    rewritten = []
    for record in records:
        raw = Path(record["path"])
        source = raw if raw.is_absolute() else eng_dir / raw
        rel = _relative_inside(source, eng_dir)
        members[f"{engagement_id}/{rel}"] = source.resolve()
        rewritten.append({**record, "path": str(rel)})
    members[f"{engagement_id}/{DELIVERABLE_MANIFEST_NAME}"] = (
        json.dumps({**deliverables, "records": rewritten}, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    findings = eng_dir / FINDINGS_REPORT_NAME
    if findings.is_file() and not findings.is_symlink():
        members[f"{engagement_id}/{FINDINGS_REPORT_NAME}"] = findings

    files = []
    for member_name in sorted(members):
        content = members[member_name]
        data = content if isinstance(content, bytes) else content.read_bytes()
        files.append(
            {"path": member_name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        )
    bundle_manifest = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "kind": BUNDLE_KIND,
        "engagement_id": engagement_id,
        "environment": environment,
        "created_at": (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cna_version": cna_version,
        "build_sha": build_sha if build_sha is not None else os.environ.get("CNA_BUILD_SHA"),
        "files": files,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    archive = output_dir / f"{name}.tar.gz"
    # gzip with mtime 0 and sorted members: the same inputs give the same digest.
    with archive.open("wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                _tar_add_bytes(
                    tar,
                    BUNDLE_MANIFEST_NAME,
                    (json.dumps(bundle_manifest, indent=2, sort_keys=True) + "\n").encode(),
                )
                for member_name in sorted(members):
                    content = members[member_name]
                    data = content if isinstance(content, bytes) else content.read_bytes()
                    _tar_add_bytes(tar, member_name, data)
    return CreatedBundle(archive, sha256_file(archive), name, len(files))


# ── Consumer ──────────────────────────────────────────────────────────────────


def _safe_member_name(name: str, engagement_id: str) -> str:
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        raise BundleError("archive member has an unsafe name")
    path = PurePosixPath(name)
    if any(part in ("", ".", "..") for part in path.parts) or re.match(r"^[A-Za-z]:", name):
        raise BundleError("archive member has an unsafe name")
    normalised = path.as_posix()
    if normalised != BUNDLE_MANIFEST_NAME and path.parts[0] != engagement_id:
        raise BundleError("archive member lies outside the engagement")
    return normalised


def _list_members(tar: tarfile.TarFile, engagement_id: str) -> list[tarfile.TarInfo]:
    members = tar.getmembers()
    if len(members) > MAX_MEMBERS:
        raise BundleError("archive has too many members")
    seen: set[str] = set()
    total = 0
    files = []
    for member in members:
        name = _safe_member_name(
            member.name.rstrip("/") if member.isdir() else member.name, engagement_id
        )
        if member.isdir():
            continue
        if not member.isreg():
            raise BundleError("archive member is a link, device or other special file")
        if name in seen:
            raise BundleError("archive member is duplicated")
        seen.add(name)
        total += member.size
        if total > MAX_TOTAL_BYTES:
            raise BundleError("archive is too large")
        files.append(member)
    if BUNDLE_MANIFEST_NAME not in seen:
        raise BundleError("archive has no bundle manifest")
    return files


def _load_bundle_manifest(tar: tarfile.TarFile, member: tarfile.TarInfo) -> dict:
    if member.size > MAX_MANIFEST_BYTES:
        raise BundleError("bundle manifest is too large")
    handle = tar.extractfile(member)
    if handle is None:
        raise BundleError("bundle manifest is unreadable")
    try:
        manifest = json.loads(handle.read().decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BundleError("bundle manifest is not valid JSON") from None
    if not isinstance(manifest, dict):
        raise BundleError("bundle manifest is not an object")
    return manifest


def _validate_manifest(manifest: dict, engagement_id: str, environment: str) -> dict[str, dict]:
    if (
        manifest.get("schema_version") != BUNDLE_SCHEMA_VERSION
        or manifest.get("kind") != BUNDLE_KIND
    ):
        raise BundleError("bundle manifest has an unsupported schema")
    if manifest.get("engagement_id") != engagement_id:
        raise BundleError("bundle is for a different engagement")
    if manifest.get("environment") != environment:
        raise BundleError("bundle is for a different environment")
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise BundleError("bundle manifest lists no files")
    expected: dict[str, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise BundleError("bundle manifest file entry is malformed")
        path, digest, size = entry.get("path"), entry.get("sha256"), entry.get("size")
        if (
            not isinstance(path, str)
            or not isinstance(digest, str)
            or not SHA256_RE.fullmatch(digest)
            or not isinstance(size, int)
            or size < 0
        ):
            raise BundleError("bundle manifest file entry is malformed")
        name = _safe_member_name(path, engagement_id)
        if name == BUNDLE_MANIFEST_NAME or name in expected:
            raise BundleError("bundle manifest file entry is malformed")
        expected[name] = entry
    if f"{engagement_id}/{DELIVERABLE_MANIFEST_NAME}" not in expected:
        raise BundleError("bundle has no deliverable manifest")
    return expected


def extract_bundle(
    archive: Path,
    engagement_id: str,
    environment: str,
    dest: Path,
    *,
    expected_sha256: str | None = None,
) -> dict:
    """Verify and extract a bundle into the empty ``dest``; return its manifest.

    Nothing is written until every member has been listed and the manifest
    validated; anything written is removed again if a later check fails.
    """
    _check_ids(engagement_id, environment)
    if expected_sha256 is not None:
        if not SHA256_RE.fullmatch(expected_sha256):
            raise BundleError("expected digest must be 64 lowercase hex characters")
        if sha256_file(archive) != expected_sha256:
            raise BundleError("archive digest does not match the attested digest")
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise BundleError("extraction root must be empty")

    try:
        tar = tarfile.open(archive, mode="r:gz")
    except (tarfile.TarError, OSError):
        raise BundleError("archive is not a readable .tar.gz") from None
    with tar:
        members = _list_members(tar, engagement_id)
        by_name = {m.name: m for m in members}
        manifest = _load_bundle_manifest(tar, by_name[BUNDLE_MANIFEST_NAME])
        expected = _validate_manifest(manifest, engagement_id, environment)
        if set(expected) != set(by_name) - {BUNDLE_MANIFEST_NAME}:
            raise BundleError("archive members do not match the bundle manifest")

        created_root = not dest.exists()
        dest.mkdir(parents=True, exist_ok=True)
        try:
            for name, entry in sorted(expected.items()):
                member = by_name[name]
                if member.size != entry["size"]:
                    raise BundleError("a file's size does not match the bundle manifest")
                target = dest.joinpath(*PurePosixPath(name).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise BundleError("archive member is unreadable")
                digest = hashlib.sha256()
                with target.open("xb") as out:
                    for chunk in iter(lambda src=source: src.read(_READ_CHUNK), b""):
                        digest.update(chunk)
                        out.write(chunk)
                if digest.hexdigest() != entry["sha256"]:
                    raise BundleError("a file's digest does not match the bundle manifest")
            manifest_target = dest / BUNDLE_MANIFEST_NAME
            manifest_target.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        except BaseException:
            _clear(dest, remove_root=created_root)
            raise
    return manifest


def _clear(dest: Path, *, remove_root: bool) -> None:
    if remove_root:
        shutil.rmtree(dest, ignore_errors=True)
        return
    for child in dest.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)
