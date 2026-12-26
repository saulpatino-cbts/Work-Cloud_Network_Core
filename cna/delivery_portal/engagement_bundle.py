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
   every member before writing anything and refuses absolute paths, ``..``,
   backslashes, links, devices, duplicates, members outside
   ``<engagement_id>/``, oversize archives and unreadable ones. It extracts into
   an empty root and then checks the tree against ``bundle-manifest.json``
   exactly: same files, same sizes, same SHA-256, same engagement and
   environment. Any refusal exits 3 and removes what it wrote.

Archive layout::

    bundle-manifest.json
    <engagement_id>/reports/deliverable_manifest.json   (path_base "engagement")
    <engagement_id>/reports/findings_report.json        (optional, staleness checksum)
    <engagement_id>/<every deliverable file the manifest lists>

The bundled deliverable manifest carries ``"path_base": "engagement"`` and
engagement-relative record paths, so ``cna publish run`` rebases exactly those;
a manifest written by ``cna report generate`` keeps its own path format. The
producer refuses the inputs the consumer would refuse (the same member, size
and manifest limits), and ``created_at`` comes from ``SOURCE_DATE_EPOCH`` or the
newest bundled source file, never the wall clock, so unchanged inputs give an
identical archive.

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

from cna.delivery_portal.first_delivery import MARKER_NAME, PORTAL_PAGE_NAME

BUNDLE_SCHEMA_VERSION = 1
BUNDLE_KIND = "cna-engagement-bundle"
BUNDLE_MANIFEST_NAME = "bundle-manifest.json"
#: Engagement-relative locations, matching ``EngagementStore``'s layout.
DELIVERABLE_MANIFEST_NAME = "reports/deliverable_manifest.json"
FINDINGS_REPORT_NAME = "reports/findings_report.json"
#: Never bundled: the access record is per-publish metadata (CORE #350).
ACCESS_RECORD_NAME = "access_record.json"
#: Marks a deliverable manifest whose record paths are engagement-relative.
PATH_BASE_KEY = "path_base"
PATH_BASE_ENGAGEMENT = "engagement"

#: Limits both ends enforce: a bundle is a handful of reports, not a dataset.
MAX_MEMBERS = 2_000
MAX_TOTAL_BYTES = 2 * 1024**3
MAX_MANIFEST_BYTES = 4 * 1024**2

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
    bad_part = any(p in ("", ".", "..") for p in path.parts)
    if unsafe or _DRIVE_RE.match(name) or bad_part or not path.parts:
        raise BundleError("archive member has an unsafe name")
    normalised = path.as_posix()
    if normalised != BUNDLE_MANIFEST_NAME and path.parts[0] != scope.engagement_id:
        raise BundleError("archive member lies outside the engagement")
    return normalised


def valid_file_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    path, digest, size = entry.get("path"), entry.get("sha256"), entry.get("size")
    path_ok = isinstance(path, str)
    digest_ok = isinstance(digest, str) and SHA256_RE.fullmatch(digest) is not None
    size_ok = isinstance(size, int) and size >= 0
    return path_ok and digest_ok and size_ok


def check_manifest_header(manifest: dict, scope: BundleScope) -> None:
    if manifest.get("schema_version") != BUNDLE_SCHEMA_VERSION:
        raise BundleError("bundle manifest has an unsupported schema")
    if manifest.get("kind") != BUNDLE_KIND:
        raise BundleError("bundle manifest has an unsupported schema")
    if manifest.get("engagement_id") != scope.engagement_id:
        raise BundleError("bundle is for a different engagement")
    if manifest.get("environment") != scope.environment:
        raise BundleError("bundle is for a different environment")


#: Fields `publish run` needs to build each DeliverableRecord after uploading.
_REQUIRED_RECORD_FIELDS = ("label", "path", "format", "lang")
#: Storage names a deliverable must not take: the deployers upload by basename.
_RESERVED_UPLOAD_NAMES = frozenset({MARKER_NAME, PORTAL_PAGE_NAME})


def check_records(records: list) -> None:
    """Refuse records `publish run` could not publish cleanly.

    Every record needs the fields DeliverableRecord requires, and a basename
    that is unique and not reserved: the deployers upload by basename, so a
    duplicate would overwrite another deliverable and a reserved name would
    replace the portal page or the write-once first-delivery marker.
    """
    seen: set[str] = set()
    for record in records:
        fields_ok = isinstance(record, dict) and all(
            isinstance(record.get(key), str) and record[key] for key in _REQUIRED_RECORD_FIELDS
        )
        if not fields_ok:
            raise BundleError("a deliverable record lacks label, path, format or lang")
        name = PurePosixPath(record["path"].replace("\\", "/")).name
        if name in _RESERVED_UPLOAD_NAMES:
            raise BundleError("a deliverable uses a reserved storage name")
        if name in seen:
            raise BundleError("two deliverables share an upload name")
        seen.add(name)


def check_bundle_deliverables(deliverables: dict, members: set[str], scope: BundleScope) -> None:
    """Every record of a bundled deliverable manifest names a member the bundle holds."""
    records = deliverables.get("records")
    marked = deliverables.get(PATH_BASE_KEY) == PATH_BASE_ENGAGEMENT
    ours = deliverables.get("engagement_id") == scope.engagement_id
    if not (marked and ours and isinstance(records, list) and records):
        raise BundleError("the deliverable manifest is not a bundle manifest for this engagement")
    check_records(records)
    for record in records:
        path = record["path"]
        if path.startswith("/") or "\\" in path or _DRIVE_RE.match(path):
            raise BundleError("a deliverable record path is not engagement-relative")
        if safe_member_name(f"{scope.engagement_id}/{path}", scope) not in members:
            raise BundleError("a deliverable record names a file the bundle does not hold")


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


def _is_access_record(source: Path, eng_dir: Path) -> bool:
    record = eng_dir / ACCESS_RECORD_NAME
    if source.resolve() == record.resolve():
        return True
    return record.is_file() and os.path.samefile(source, record)  # a hard-link alias


def _source_path(raw: str, eng_dir: Path, engagement_relative: bool) -> Path:
    """Where a record's file is: absolute, engagement-relative (a bundle), or as written."""
    path = Path(raw)
    if path.is_absolute():
        return path
    # `cna report generate` writes paths as given (relative to the working
    # directory); only a bundled manifest marks its paths engagement-relative.
    return eng_dir / path if engagement_relative else path


@dataclass
class _Members:
    """The files one bundle will hold, read under the extraction limits."""

    files: dict[str, bytes]
    total: int = 0
    newest_mtime: float = 0.0

    def add(self, name: str, source: Path) -> None:
        stat = source.stat()
        self.total += stat.st_size
        if len(self.files) + 2 > MAX_MEMBERS or self.total > MAX_TOTAL_BYTES:
            raise BundleError("the deliverables exceed the bundle size limits")
        self.files[name] = source.read_bytes()
        self.newest_mtime = max(self.newest_mtime, stat.st_mtime)


def _collect_members(scope: BundleScope, eng_dir: Path) -> _Members:
    """Every bundled file, keyed by archive member name."""
    manifest_path = eng_dir / DELIVERABLE_MANIFEST_NAME
    if not manifest_path.is_file():
        raise BundleError("no deliverable manifest; run `cna report generate` first")
    _relative_inside(manifest_path, eng_dir)  # refuses a symlinked reports/ outside
    deliverables = json.loads(manifest_path.read_text("utf-8"))
    if deliverables.get("engagement_id") != scope.engagement_id:
        raise BundleError("the deliverable manifest names a different engagement")
    records = deliverables.get("records")
    if not isinstance(records, list) or not records:
        raise BundleError("the deliverable manifest lists no deliverables")
    check_records(records)

    engagement_relative = deliverables.get(PATH_BASE_KEY) == PATH_BASE_ENGAGEMENT
    prefix = scope.engagement_id
    members = _Members(files={})
    rewritten = []
    for record in records:
        source = _source_path(record["path"], eng_dir, engagement_relative)
        rel = _relative_inside(source, eng_dir)
        if _is_access_record(source, eng_dir):
            raise BundleError("a deliverable record names the access record")
        members.add(f"{prefix}/{rel}", source.resolve())
        rewritten.append({**record, "path": str(rel)})
    bundled = {**deliverables, PATH_BASE_KEY: PATH_BASE_ENGAGEMENT, "records": rewritten}
    members.files[f"{prefix}/{DELIVERABLE_MANIFEST_NAME}"] = _json_bytes(bundled)
    findings = eng_dir / FINDINGS_REPORT_NAME
    if findings.exists() or findings.is_symlink():
        # The same containment and access-record checks every deliverable gets.
        _relative_inside(findings, eng_dir)
        if _is_access_record(findings, eng_dir):
            raise BundleError("the findings report is the access record")
        members.add(f"{prefix}/{FINDINGS_REPORT_NAME}", findings.resolve())
    return members


def _created_at(provenance: BundleProvenance, members: _Members) -> datetime:
    """A reproducible timestamp: explicit, SOURCE_DATE_EPOCH, or the newest source."""
    if provenance.created_at is not None:
        return provenance.created_at.astimezone(UTC)
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    if epoch is not None:
        try:
            return datetime.fromtimestamp(int(epoch), UTC)
        except (ValueError, OverflowError):
            raise BundleError("SOURCE_DATE_EPOCH must be whole seconds") from None
    return datetime.fromtimestamp(int(members.newest_mtime), UTC)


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
    collected = _collect_members(scope, data_dir / scope.engagement_id)
    members = collected.files
    created_at = _created_at(provenance, collected)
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

    manifest_bytes = _json_bytes(bundle_manifest)
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise BundleError("the bundle manifest exceeds its size limit")

    output_dir.mkdir(parents=True, exist_ok=True)
    archive = output_dir / f"{scope.artifact_name}.tar.gz"
    # gzip with mtime 0 and sorted members: the same inputs give the same digest.
    with archive.open("wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                _tar_add_bytes(tar, BUNDLE_MANIFEST_NAME, manifest_bytes)
                for name, data in sorted(members.items()):
                    _tar_add_bytes(tar, name, data)
    return CreatedBundle(archive, sha256_file(archive), scope.artifact_name, len(members))
