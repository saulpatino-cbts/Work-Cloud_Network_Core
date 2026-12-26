"""Verify and extract an engagement bundle before any cloud login (board CORE #351).

``extract_bundle`` writes nothing until the archive digest matches the attested
one, every member has been listed and judged safe, and ``bundle-manifest.json``
names exactly the files present for the expected engagement and environment.
It then extracts into an empty root, re-hashing every file as it is written,
and removes everything it wrote if any later check fails.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tarfile
import zlib
from pathlib import Path, PurePosixPath

from cna.delivery_portal.engagement_bundle import (
    BUNDLE_KIND,
    BUNDLE_MANIFEST_NAME,
    BUNDLE_SCHEMA_VERSION,
    DELIVERABLE_MANIFEST_NAME,
    MAX_MANIFEST_BYTES,
    MAX_MEMBERS,
    MAX_TOTAL_BYTES,
    READ_CHUNK,
    SHA256_RE,
    BundleError,
    BundleScope,
    safe_member_name,
    sha256_file,
)

#: Read and filesystem failures a damaged archive or a colliding member raises.
_ARCHIVE_ERRORS = (OSError, EOFError, tarfile.TarError, zlib.error)


def _list_files(tar: tarfile.TarFile, scope: BundleScope) -> dict[str, tarfile.TarInfo]:
    """Every regular-file member by name; refuse anything else before writing."""
    members = tar.getmembers()
    if len(members) > MAX_MEMBERS:
        raise BundleError("archive has too many members")
    files: dict[str, tarfile.TarInfo] = {}
    for member in members:
        name = safe_member_name(member.name.rstrip("/"), scope)
        if member.isdir():
            continue
        if not member.isreg():
            raise BundleError("archive member is a link, device or other special file")
        if name in files:
            raise BundleError("archive member is duplicated")
        files[name] = member
    if sum(m.size for m in files.values()) > MAX_TOTAL_BYTES:
        raise BundleError("archive is too large")
    if BUNDLE_MANIFEST_NAME not in files:
        raise BundleError("archive has no bundle manifest")
    return files


def _read_manifest(tar: tarfile.TarFile, member: tarfile.TarInfo) -> dict:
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


def _valid_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    path, digest, size = entry.get("path"), entry.get("sha256"), entry.get("size")
    path_ok = isinstance(path, str)
    digest_ok = isinstance(digest, str) and SHA256_RE.fullmatch(digest) is not None
    size_ok = isinstance(size, int) and size >= 0
    return path_ok and digest_ok and size_ok


def _check_header(manifest: dict, scope: BundleScope) -> None:
    if manifest.get("schema_version") != BUNDLE_SCHEMA_VERSION:
        raise BundleError("bundle manifest has an unsupported schema")
    if manifest.get("kind") != BUNDLE_KIND:
        raise BundleError("bundle manifest has an unsupported schema")
    if manifest.get("engagement_id") != scope.engagement_id:
        raise BundleError("bundle is for a different engagement")
    if manifest.get("environment") != scope.environment:
        raise BundleError("bundle is for a different environment")


def _expected_files(manifest: dict, scope: BundleScope) -> dict[str, dict]:
    _check_header(manifest, scope)
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise BundleError("bundle manifest lists no files")
    expected: dict[str, dict] = {}
    for entry in entries:
        if not _valid_entry(entry):
            raise BundleError("bundle manifest file entry is malformed")
        name = safe_member_name(entry["path"], scope)
        if name == BUNDLE_MANIFEST_NAME or name in expected:
            raise BundleError("bundle manifest file entry is malformed")
        expected[name] = entry
    if f"{scope.engagement_id}/{DELIVERABLE_MANIFEST_NAME}" not in expected:
        raise BundleError("bundle has no deliverable manifest")
    return expected


def _check_destination(archive: Path, dest: Path, expected_sha256: str) -> None:
    if not SHA256_RE.fullmatch(expected_sha256 or ""):
        raise BundleError("expected digest must be 64 lowercase hex characters")
    if sha256_file(archive) != expected_sha256:
        raise BundleError("archive digest does not match the attested digest")
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise BundleError("extraction root must be empty")


def _write_member(tar: tarfile.TarFile, member: tarfile.TarInfo, entry: dict, dest: Path) -> None:
    if member.size != entry["size"]:
        raise BundleError("a file's size does not match the bundle manifest")
    source = tar.extractfile(member)
    if source is None:
        raise BundleError("archive member is unreadable")
    target = dest.joinpath(*PurePosixPath(member.name).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with target.open("xb") as out:
        for chunk in iter(lambda: source.read(READ_CHUNK), b""):
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != entry["sha256"]:
        raise BundleError("a file's digest does not match the bundle manifest")


def _clear(dest: Path, *, remove_root: bool) -> None:
    if remove_root:
        shutil.rmtree(dest, ignore_errors=True)
        return
    for child in dest.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _open(archive: Path) -> tarfile.TarFile:
    try:
        return tarfile.open(archive, mode="r:gz")
    except (tarfile.TarError, OSError):
        raise BundleError("archive is not a readable .tar.gz") from None


def extract_bundle(archive: Path, scope: BundleScope, dest: Path, expected_sha256: str) -> dict:
    """Verify a bundle and extract it into the empty ``dest``; return its manifest.

    A missing, truncated or corrupt archive, or a member that collides with
    another on disk, is a refusal like any other (nothing is left behind).
    """
    try:
        return _extract(archive, scope, dest, expected_sha256)
    except _ARCHIVE_ERRORS:
        raise BundleError("archive could not be read or extracted") from None


def _extract(archive: Path, scope: BundleScope, dest: Path, expected_sha256: str) -> dict:
    _check_destination(archive, dest, expected_sha256)
    with _open(archive) as tar:
        files = _list_files(tar, scope)
        manifest = _read_manifest(tar, files[BUNDLE_MANIFEST_NAME])
        expected = _expected_files(manifest, scope)
        if set(expected) != set(files) - {BUNDLE_MANIFEST_NAME}:
            raise BundleError("archive members do not match the bundle manifest")

        created_root = not dest.exists()
        dest.mkdir(parents=True, exist_ok=True)
        try:
            for name, entry in sorted(expected.items()):
                _write_member(tar, files[name], entry, dest)
            (dest / BUNDLE_MANIFEST_NAME).write_bytes(
                (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
            )
        except BaseException:
            _clear(dest, remove_root=created_root)
            raise
    return manifest
