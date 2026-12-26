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
3. ``cna bundle extract`` (:mod:`cna.delivery_portal.bundle_extract`) lists
   every member before writing anything and refuses absolute paths, ``..``, backslashes, links, devices, duplicates,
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

#: Exit status of a refused create or extract (click's usage error is 2).
EXIT_REFUSED = 3

READ_CHUNK = 1024 * 1024
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class BundleError(RuntimeError):
    """The bundle is refused. The message names no path outside the bundle."""


@dataclass(frozen=True)
class BundleScope:
    """The engagement and client environment one bundle is bound to."""

    engagement_id: str
    environment: str

    def __post_init__(self) -> None:
        if not ENGAGEMENT_ID_RE.fullmatch(self.engagement_id or ""):
            raise BundleError("engagement id must match [A-Za-z0-9_-]{1,128}")
        if not ENVIRONMENT_RE.fullmatch(self.environment or ""):
            raise BundleError("environment must match [a-z0-9][a-z0-9-]{0,31}")

    @property
    def artifact_name(self) -> str:
        """The Actions artifact name, and the archive's stem."""
        return f"engagement-bundle-{self.engagement_id}-{self.environment}"


def safe_member_name(name: str, scope: BundleScope) -> str:
    """A relative POSIX member name inside the bundle, or refuse it."""
    unsafe = not name or "\x00" in name or "\\" in name or name.startswith("/")
    path = PurePosixPath(name)
    if unsafe or _DRIVE_RE.match(name) or any(p in ("", ".", "..") for p in path.parts):
        raise BundleError("archive member has an unsafe name")
    normalised = path.as_posix()
    if normalised != BUNDLE_MANIFEST_NAME and path.parts[0] != scope.engagement_id:
        raise BundleError("archive member lies outside the engagement")
    return normalised


@dataclass(frozen=True)
class BundleProvenance:
    """What the producer records about itself in the bundle manifest."""

    cna_version: str | None = None
    build_sha: str | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class CreatedBundle:
    archive: Path
    sha256: str
    artifact_name: str
    file_count: int


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(READ_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative_inside(path: Path, root: Path) -> PurePosixPath:
    resolved = path.resolve()
    try:
        rel = resolved.relative_to(root.resolve())
    except ValueError:
        raise BundleError("a deliverable lies outside the engagement directory") from None
    if path.is_symlink() or not resolved.is_file():
        raise BundleError("a deliverable is missing or is not a regular file")
    return PurePosixPath(rel.as_posix())


def _collect_members(scope: BundleScope, eng_dir: Path) -> dict[str, bytes]:
    """Every bundled file, keyed by archive member name, as bytes."""
    manifest_path = eng_dir / DELIVERABLE_MANIFEST_NAME
    if not manifest_path.is_file():
        raise BundleError("no deliverable manifest; run `cna report generate` first")
    deliverables = json.loads(manifest_path.read_text("utf-8"))
    records = deliverables.get("records")
    if not isinstance(records, list) or not records:
        raise BundleError("the deliverable manifest lists no deliverables")

    prefix = scope.engagement_id
    members: dict[str, bytes] = {}
    rewritten = []
    for record in records:
        raw = Path(record["path"])
        source = raw if raw.is_absolute() else eng_dir / raw
        rel = _relative_inside(source, eng_dir)
        members[f"{prefix}/{rel}"] = source.resolve().read_bytes()
        rewritten.append({**record, "path": str(rel)})
    members[f"{prefix}/{DELIVERABLE_MANIFEST_NAME}"] = _json_bytes(
        {**deliverables, "records": rewritten}
    )
    findings = eng_dir / FINDINGS_REPORT_NAME
    if findings.is_file() and not findings.is_symlink():
        members[f"{prefix}/{FINDINGS_REPORT_NAME}"] = findings.read_bytes()
    return members


def _json_bytes(value: object) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _tar_add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o644
    info.mtime = 0
    tar.addfile(info, io.BytesIO(data))


def create_bundle(
    scope: BundleScope,
    data_dir: Path,
    output_dir: Path,
    provenance: BundleProvenance | None = None,
) -> CreatedBundle:
    """Pack one engagement's deliverables into a deterministic, verifiable archive."""
    provenance = provenance or BundleProvenance()
    members = _collect_members(scope, data_dir / scope.engagement_id)
    created_at = (provenance.created_at or datetime.now(UTC)).astimezone(UTC)
    bundle_manifest = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "kind": BUNDLE_KIND,
        "engagement_id": scope.engagement_id,
        "environment": scope.environment,
        "created_at": created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cna_version": provenance.cna_version,
        "build_sha": provenance.build_sha or os.environ.get("CNA_BUILD_SHA"),
        "files": [
            {"path": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            for name, data in sorted(members.items())
        ],
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    archive = output_dir / f"{scope.artifact_name}.tar.gz"
    # gzip with mtime 0 and sorted members: the same inputs give the same digest.
    with archive.open("wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                _tar_add_bytes(tar, BUNDLE_MANIFEST_NAME, _json_bytes(bundle_manifest))
                for name, data in sorted(members.items()):
                    _tar_add_bytes(tar, name, data)
    return CreatedBundle(archive, sha256_file(archive), scope.artifact_name, len(members))
