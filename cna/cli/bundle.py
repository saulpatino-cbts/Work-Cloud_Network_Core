"""CLI: cna bundle — the trusted engagement bundle for portal publication (CORE #351).

Commands:
  cna bundle create   — pack an engagement's deliverables (the approved producer runs this)
  cna bundle extract  — verify and extract a bundle before any cloud login (320 runs this)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click


@click.group("bundle")
def bundle_group():
    """Create and verify engagement bundles for portal publication."""


@bundle_group.command("create")
@click.option("--engagement-id", required=True, help="Engagement ID")
@click.option("--environment", required=True, help="Client environment, e.g. prod")
@click.option("--data-dir", default="./engagements", type=click.Path(path_type=Path))
@click.option("--output-dir", required=True, type=click.Path(file_okay=False, path_type=Path))
def create(engagement_id, environment, data_dir, output_dir):
    """Write engagement-bundle-<engagement_id>-<environment>.tar.gz.

    \b
    Prints one JSON line: artifact_name, archive, sha256, file_count. The
    producer workflow uploads the archive as the artifact of that name and
    attests the archive with actions/attest-build-provenance.
    """
    from cna import __version__
    from cna.delivery_portal.engagement_bundle import (
        EXIT_REFUSED,
        BundleError,
        BundleProvenance,
        BundleScope,
        create_bundle,
    )

    try:
        scope = BundleScope(engagement_id, environment)
        bundle = create_bundle(
            scope, data_dir, output_dir, BundleProvenance(cna_version=__version__)
        )
    except BundleError as err:
        click.echo(f"✗ Bundle refused: {err}", err=True)
        sys.exit(EXIT_REFUSED)
    click.echo(
        json.dumps(
            {
                "artifact_name": bundle.artifact_name,
                "archive": str(bundle.archive),
                "sha256": bundle.sha256,
                "file_count": bundle.file_count,
            }
        )
    )


@bundle_group.command("extract")
@click.option("--archive", required=True, type=click.Path(dir_okay=False, path_type=Path))
@click.option("--engagement-id", required=True, help="The engagement 320 was asked to publish")
@click.option("--environment", required=True, help="The environment 320 was asked to publish")
@click.option(
    "--expected-sha256",
    required=True,
    help="The digest `gh attestation verify` proved; the archive must match it.",
)
@click.option("--dest", required=True, type=click.Path(file_okay=False, path_type=Path))
def extract(archive, engagement_id, environment, expected_sha256, dest):
    """Verify a bundle and extract it into an empty --dest.

    \b
    Refuses (exit 3, nothing left behind) on a digest mismatch, an unsafe or
    unexpected member, a link or device, a size limit, or any mismatch with
    bundle-manifest.json. Then run `cna publish run --data-dir <dest>`.
    """
    from cna.delivery_portal.bundle_extract import extract_bundle
    from cna.delivery_portal.engagement_bundle import EXIT_REFUSED, BundleError, BundleScope

    try:
        scope = BundleScope(engagement_id, environment)
        manifest = extract_bundle(archive, scope, dest, expected_sha256)
    except BundleError as err:
        click.echo(f"✗ Bundle refused: {err}", err=True)
        sys.exit(EXIT_REFUSED)
    click.echo(f"✅ Bundle verified: {len(manifest['files'])} file(s) for {engagement_id}")
