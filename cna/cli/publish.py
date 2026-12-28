"""CLI: cna publish — Phase F entry point.

Commands:
  cna publish run                      — upload deliverables, generate portal, issue access links
  cna publish backfill-first-delivery  — propose/record a legacy DD-019 first-delivery date
  cna publish status                   — check if portal is live and access link is still valid
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

import click

logger = logging.getLogger("cna.cli.publish")


def _parse_expires_at(_ctx, _param, value: str | None) -> datetime | None:
    if value is None:
        return None
    from cna.delivery_portal.access_manager import InvalidExpiryError, parse_rfc3339

    try:
        return parse_rfc3339(value)
    except InvalidExpiryError as err:
        raise click.BadParameter(str(err)) from None


@click.group("publish")
def publish_group():
    """Publish engagement deliverables to a client-accessible portal."""
    pass


def _rebase_bundle_paths(manifest_data: dict, store, engagement_id: str) -> None:
    """Resolve a bundle's engagement-relative record paths (board CORE #351).

    Only a manifest marked ``"path_base": "engagement"`` is rebased; one from
    `cna report generate` keeps its own (working-directory-relative) format.
    """
    if manifest_data.get("path_base") != "engagement":
        return
    from cna.delivery_portal.engagement_bundle import EXIT_REFUSED

    engagement_dir = store.engagement_dir(engagement_id).resolve()
    for record in manifest_data["records"]:
        path = (engagement_dir / record["path"]).resolve()
        if Path(record["path"]).is_absolute() or not path.is_relative_to(engagement_dir):
            click.echo("✗ The bundle's deliverable manifest names a path outside it.", err=True)
            sys.exit(EXIT_REFUSED)
        record["path"] = str(path)


@publish_group.command("run")
@click.option("--engagement-id", required=True, help="Engagement ID")
@click.option("--cloud", required=True, type=click.Choice(["aws", "azure"]), help="Storage target")
@click.option("--bucket", default=None, help="S3 bucket name (aws)")
@click.option("--s3-prefix", default=None, help="S3 key prefix (default: engagement-id)")
@click.option("--storage-account", default=None, help="Azure storage account name (azure)")
@click.option("--container", default=None, help="Azure Blob container name (azure)")
@click.option("--ttl-hours", default=168, help="Link TTL in hours (max 168 = 7 days)")
@click.option(
    "--expires-at",
    default=None,
    callback=_parse_expires_at,
    help=(
        "Absolute RFC 3339 expiry with an offset (e.g. 2026-01-31T18:00:00Z). Caps the "
        "TTL — pass the signing session's end so the page shows when the links really die."
    ),
)
@click.option(
    "--record-file",
    default=None,
    type=click.Path(dir_okay=False, writable=True, path_type=Path),
    help="Write the access record (no URL) as JSON here, for workflows to read the expiry.",
)
@click.option("--data-dir", default="./engagements")
def run(  # noqa: PLR0913, PLR0915
    engagement_id,
    cloud,
    bucket,
    s3_prefix,
    storage_account,
    container,
    ttl_hours,
    expires_at,
    record_file,
    data_dir,
):
    """Upload deliverables and publish portal.

    \b
    Every signed URL, the portal page and the access record carry ONE expiry:
    now + --ttl-hours, capped by --expires-at and by what the storage signer
    grants. It is fixed before anything is uploaded.

    \b
    Examples:
      # AWS S3
      cna publish run \\
        --engagement-id acme-20260305-a3f2 \\
        --cloud aws \\
        --bucket cna-deliverables-prod \\
        --ttl-hours 168

      # Azure Blob Storage
      cna publish run \\
        --engagement-id acme-20260305-a3f2 \\
        --cloud azure \\
        --storage-account cnadeliveries \\
        --container acme-20260305-a3f2
    """
    from cna.core.persistence import EngagementStore
    from cna.delivery_portal.access_manager import (
        AccessManager,
        InvalidExpiryError,
        SigningWindowError,
    )
    from cna.delivery_portal.first_delivery import AnchorStorage
    from cna.delivery_portal.portal_generator import PortalGenerator
    from cna.report_engine.deliverable_manifest import DeliverableManifest

    # CORE #317: one deadline, resolved before any storage call.
    try:
        issued_at, deadline, _ = AccessManager.resolve_deadline(ttl_hours, expires_at=expires_at)
    except InvalidExpiryError as err:
        raise click.BadParameter(str(err), param_hint="'--expires-at'") from None

    store = EngagementStore(
        engagement_id=engagement_id,
        data_dir=Path(data_dir),
    )
    # DD-019 (board CORE #350): the retention anchor is the write-once marker in
    # the publish storage. A local access record, dated or not, only proves an
    # earlier delivery happened.
    delivered_before = _has_access_record(store, engagement_id)

    # Load manifest
    click.echo("▶ Loading deliverable manifest...")
    try:
        manifest_data = store.load_deliverable_manifest(engagement_id)
        _rebase_bundle_paths(manifest_data, store, engagement_id)
        manifest = DeliverableManifest(
            engagement_id=engagement_id,
            records=manifest_data["records"],
        )
    except FileNotFoundError:
        click.echo("✗ No deliverable manifest found. Run `cna report generate` first.", err=True)
        sys.exit(1)

    # Current findings checksum for staleness detection
    try:
        findings_json = store.load_findings_report_json(engagement_id)
        current_checksum = DeliverableManifest.checksum(findings_json)
    except FileNotFoundError:
        current_checksum = None

    # Build deployer
    file_paths = [Path(r["path"]) for r in manifest_data["records"]]
    file_paths = [fp for fp in file_paths if fp.exists()]

    if not file_paths:
        click.echo("✗ No deliverable files found on disk.", err=True)
        sys.exit(1)

    click.echo(f"▶ Uploading {len(file_paths)} file(s) to {cloud.upper()}...")

    def _progress(name: str, transferred: int, total: int) -> None:
        pct = int(transferred / total * 100) if total else 100
        click.echo(f"   {name}: {pct}%", nl=False)
        click.echo("\r", nl=False)

    # Each branch keeps its deployer under its own name and hands back a
    # publish_portal closure, so no call is ever made against the
    # S3Deployer | AzureBlobDeployer union (their signing methods differ).
    if cloud == "aws":
        from cna.delivery_portal.s3_deployer import S3Deployer

        prefix = s3_prefix or engagement_id
        s3_deployer = S3Deployer(
            bucket=bucket,
            prefix=prefix,
            presigned_ttl_seconds=ttl_hours * 3600,
        )
        prepare_signing = s3_deployer.prepare_signing
        anchor_storage: AnchorStorage = s3_deployer
        storage_location = f"s3://{bucket}/{prefix}"

        def upload_all() -> dict[str, str]:
            return s3_deployer.upload_all(file_paths, progress_callback=_progress)

        def publish_portal(portal_path: Path) -> str:
            key = s3_deployer.upload(portal_path)
            return s3_deployer.generate_presigned_url(key)

    else:
        from cna.delivery_portal.azure_blob_deployer import AzureBlobDeployer

        cont = container or engagement_id
        blob_deployer = AzureBlobDeployer(
            account_name=storage_account,
            container_name=cont,
            sas_ttl_hours=ttl_hours,
        )
        prepare_signing = blob_deployer.prepare_signing
        anchor_storage = blob_deployer
        storage_location = f"https://{storage_account}.blob.core.windows.net/{cont}"

        def upload_all() -> dict[str, str]:
            return blob_deployer.upload_all(file_paths, progress_callback=_progress)

        def publish_portal(portal_path: Path) -> str:
            blob = blob_deployer.upload(portal_path)
            return blob_deployer.generate_sas_token(blob)

    # The signer may only lower the deadline (Azure: the delegation key's
    # returned expiry). Anything it refuses fails here, before any upload.
    try:
        deadline = prepare_signing(deadline)
    except SigningWindowError as err:
        click.echo(f"✗ Cannot sign to the requested expiry: {err}", err=True)
        sys.exit(1)

    # DD-019 FIRST, before any upload: refuse once the recorded anchor's 90 days
    # have passed, or when a delivered engagement has no anchor.
    anchor = _check_retention(anchor_storage, engagement_id, delivered_before)

    try:
        signed_urls = upload_all()
    except SigningWindowError as err:
        click.echo(f"\n✗ The expiry passed while publishing: {err}", err=True)
        sys.exit(1)

    click.echo("")

    # Rebuild manifest with DeliverableRecord objects
    from cna.report_engine.deliverable_manifest import DeliverableRecord

    records = [
        DeliverableRecord(
            **{k: v for k, v in r.items() if k in DeliverableRecord.__dataclass_fields__}
        )
        for r in manifest_data["records"]
    ]
    manifest.records = records

    entries = PortalGenerator.build_entries(
        manifest=manifest,
        signed_urls=signed_urls,
        current_findings_checksum=current_checksum or "",
    )

    # Generate and upload portal index.html
    access_record = AccessManager.build_record(
        engagement_id=engagement_id,
        cloud=cloud,
        storage_location=storage_location,
        deliverable_count=len(entries),
        ttl_hours=ttl_hours,
        expires_at=deadline,
        issued_at=issued_at,
    )
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        portal_path = Path(tmpdir) / "index.html"
        PortalGenerator().generate(
            manifest=manifest,
            entries=entries,
            published_at=access_record.issued_at,
            expires_at=access_record.expires_at,
            output_path=portal_path,
        )
        try:
            portal_url = publish_portal(portal_path)
        except SigningWindowError as err:
            click.echo(f"✗ The expiry passed while publishing: {err}", err=True)
            sys.exit(1)

    # Only a delivered portal starts the window: record the anchor now.
    access_record.first_delivered_at = _record_retention(
        anchor_storage, engagement_id, anchor, datetime.now(UTC)
    )

    # Store access record (metadata only, no URL)
    store.write_access_record(
        engagement_id=engagement_id,
        record=access_record.to_dict(),
    )

    stale_count = sum(1 for e in entries if e.is_stale)
    click.echo(f"\n✅ Portal published — {len(entries)} deliverable(s)")
    if stale_count:
        click.echo(
            f"   ⚠  {stale_count} stale deliverable(s) — re-run `cna report generate` to refresh"
        )
    click.echo(f"   Expires: {access_record.expires_at}")
    click.echo(f"   Portal URL: {portal_url}")
    click.echo("   (Share this URL with the client. It expires automatically.)")

    if record_file is not None:
        # The same URL-free record, for a workflow to read the expiry from
        # instead of scraping stdout, which carries the bearer portal URL.
        # Written after the URL is printed so a failed write cannot lose it.
        try:
            record_file.write_text(json.dumps(access_record.to_dict(), indent=2) + "\n", "utf-8")
        except OSError as err:
            click.echo(f"✗ Could not write --record-file: {err.strerror}", err=True)
            sys.exit(1)


def _has_access_record(store, engagement_id: str) -> bool:
    try:
        store.load_access_record(engagement_id)
    except FileNotFoundError:
        return False
    return True


def _check_retention(storage, engagement_id: str, delivered_before: bool) -> datetime | None:
    """The recorded DD-019 anchor (window open), None for a first delivery, or exit 3."""
    from cna.delivery_portal.first_delivery import (
        EXIT_REFUSED,
        FirstDeliveryError,
        check_first_delivery,
        check_window,
        format_instant,
    )

    click.echo("▶ Checking retention window (first delivery)...")
    try:
        anchor = check_first_delivery(storage, engagement_id, delivered_before=delivered_before)
        if anchor is not None:
            # The storage reads took time: judge the window again with a fresh clock.
            check_window(engagement_id, anchor)
    except FirstDeliveryError as err:
        click.echo(f"\n✗ Retention: {err}", err=True)
        sys.exit(EXIT_REFUSED)
    click.echo(
        f"   First delivered: {format_instant(anchor)}"
        if anchor
        else "   First delivery: recorded once the portal is published"
    )
    return anchor


def _record_retention(storage, engagement_id: str, anchor, delivered_at: datetime) -> str:
    """Record a first delivery's anchor; ``delivered_at`` is taken after the portal upload."""
    from cna.delivery_portal.first_delivery import (
        EXIT_REFUSED,
        FirstDeliveryError,
        format_instant,
        record_first_delivery,
    )

    if anchor is None:
        try:
            anchor = record_first_delivery(storage, engagement_id, delivered_at)
        except FirstDeliveryError as err:
            # The portal exists; the next publish will require a reviewed backfill.
            click.echo(f"✗ Retention: the first-delivery record was not written: {err}", err=True)
            sys.exit(EXIT_REFUSED)
    return format_instant(anchor)


def _anchor_storage(target: dict):
    """The publish storage for backfill-first-delivery's target options."""
    engagement_id = target["engagement_id"]
    if target["cloud"] == "aws":
        from cna.delivery_portal.s3_deployer import S3Deployer

        return S3Deployer(bucket=target["bucket"], prefix=target["s3_prefix"] or engagement_id)
    from cna.delivery_portal.azure_blob_deployer import AzureBlobDeployer

    return AzureBlobDeployer(
        account_name=target["storage_account"],
        container_name=target["container"] or engagement_id,
    )


@publish_group.command("backfill-first-delivery")
@click.option("--engagement-id", required=True, help="Engagement ID")
@click.option("--cloud", required=True, type=click.Choice(["aws", "azure"]), help="Storage target")
@click.option("--bucket", default=None, help="S3 bucket name (aws)")
@click.option("--s3-prefix", default=None, help="S3 key prefix (default: engagement-id)")
@click.option("--storage-account", default=None, help="Azure storage account name (azure)")
@click.option("--container", default=None, help="Azure Blob container name (azure)")
@click.option(
    "--evidence",
    multiple=True,
    help=(
        "An RFC 3339 instant from trusted delivery evidence (an earlier access record's "
        "issued_at in retained Actions logs or summaries). Repeatable."
    ),
)
@click.option(
    "--board-decision",
    default=None,
    help="The CNA Total Workboard issue recording the reviewed date. Required with --apply.",
)
@click.option(
    "--apply", is_flag=True, help="Write the marker. Without it, only print the proposal."
)
@click.option("--data-dir", default="./engagements")
def backfill_first_delivery(evidence, board_decision, apply, **target):
    """Propose (and, reviewed, record) a legacy engagement's first-delivery date.

    \b
    The proposal is the EARLIEST trusted evidence: the local access record's
    date, if any, plus every --evidence value. Unparsable or future evidence,
    or none at all, is refused: the owner decides on the board. An existing
    marker is never overwritten, and evidence earlier than it is refused for
    a board decision. Board CORE #350.
    """
    from cna.core.persistence import EngagementStore
    from cna.delivery_portal.first_delivery import (
        EXIT_REFUSED,
        FirstDeliveryError,
        create_marker,
        format_instant,
        propose_backfill,
        read_anchor,
    )

    if apply and not board_decision:
        raise click.UsageError("--apply needs --board-decision naming the reviewed board issue")

    engagement_id = target["engagement_id"]
    store = EngagementStore(engagement_id=engagement_id, data_dir=Path(target["data_dir"]))
    items = list(evidence)
    local = store.get_delivery_date(engagement_id)
    if local is not None:
        items.append(local)
    deployer = _anchor_storage(target)

    created = False
    try:
        anchor = read_anchor(deployer, engagement_id, datetime.now(UTC))
        if anchor is not None:
            if items and propose_backfill(items).proposed < anchor:
                raise FirstDeliveryError(
                    "evidence predates the recorded first delivery; resolve on the board"
                )
            click.echo(f"✓ First delivery already recorded: {format_instant(anchor)}. Unchanged.")
            return
        proposal = propose_backfill(items)
        if apply:
            created = create_marker(deployer, engagement_id, proposal.proposed)
    except FirstDeliveryError as err:
        click.echo(f"✗ Backfill refused: {err}", err=True)
        sys.exit(EXIT_REFUSED)

    click.echo(f"▶ Proposed first_delivered_at: {format_instant(proposal.proposed)}")
    click.echo(f"   Evidence items: {len(proposal.evidence)}; spread: {proposal.spread}")
    if not apply:
        click.echo(
            "   Dry run. Review, record the decision on the board, then re-run with --apply."
        )
        return
    if created:
        click.echo(f"✅ Recorded (board decision: {board_decision}).")
    else:
        click.echo("✗ A first-delivery record appeared meanwhile; nothing written.", err=True)
        sys.exit(EXIT_REFUSED)


@publish_group.command("status")
@click.option("--engagement-id", required=True, help="Engagement ID")
@click.option("--data-dir", default="./engagements")
def status(engagement_id, data_dir):
    """Check portal publication status and access link expiry.

    \b
    Example:
      cna publish status --engagement-id acme-20260305-a3f2
    """
    from cna.core.persistence import EngagementStore
    from cna.delivery_portal.access_manager import AccessRecord

    store = EngagementStore(
        engagement_id=engagement_id,
        data_dir=Path(data_dir),
    )

    try:
        record_data = store.load_access_record(engagement_id)
    except FileNotFoundError:
        click.echo("✗ No publication record found. Run `cna publish run` first.")
        sys.exit(1)

    record = AccessRecord(**record_data)
    hours = record.hours_remaining()

    if record.is_expired():
        click.echo(f"✗ Access link EXPIRED ({-hours:.1f}h ago)")
        click.echo(f"   Expired at: {record.expires_at}")
        click.echo("   Re-run `cna publish run` to issue a new link.")
    else:
        click.echo("✅ Portal active")
        click.echo(f"   Cloud:        {record.cloud.upper()}")
        click.echo(f"   Location:     {record.storage_location}")
        click.echo(f"   Deliverables: {record.deliverable_count}")
        click.echo(f"   Expires:      {record.expires_at} ({hours:.1f}h remaining)")
