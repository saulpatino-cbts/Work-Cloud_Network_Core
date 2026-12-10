#!/usr/bin/env python3
"""Exercise the real headless draw.io export chain inside a built image.

``tests/unit/test_export_pipeline.py::TestRealDrawioExport`` covers the same two
paths, but it skips wherever the draw.io CLI is absent — which is every runner
and every developer machine, so in practice it has never run (TODO.md T-716).
The CLI lives only in the API image, and that image deliberately ships no pytest
and no pip (``apps/cna-api/Dockerfile`` strips pip), so the test cannot be
invoked there. This script is the pytest-free driver for the same two
assertions, run from CI with::

    docker run --rm -v "$PWD/scripts/ci:/smoke:ro" --entrypoint python \\
        cna-ci:api /smoke/drawio_export_smoke.py

It needs nothing beyond the installed ``cna`` package, the ``drawio`` wrapper on
PATH (``scripts/drawio-headless.sh``) and a writable output directory.

Exit 0: both paths produced real SVG. Exit 1: a path degraded or failed.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

# A diagram smaller than this is draw.io's empty-canvas output, i.e. the chain
# degraded silently instead of rendering (the CNA-0.90 gap this guards).
MIN_SVG_BYTES = 1000
OUTPUT_PREFIX = "drawio-export-smoke"


def _topology():
    """The one-VNet Azure topology both checks render, as the pytest class builds it."""
    from cna.core.topology_schema import (
        AzureSubnet,
        AzureSubscriptionTopology,
        AzureTopology,
        VNet,
    )

    subscription = AzureSubscriptionTopology(
        subscription_id="sub-1",
        subscription_name="acme-prod",
        tenant_id="t1",
        vnets=[
            VNet(
                id="/v1",
                name="vnet-hub",
                location="eastus",
                resource_group="rg1",
                subscription_id="sub-1",
                address_space=["10.0.0.0/16"],
                subnets=[
                    AzureSubnet(id="/v1/s1", name="GatewaySubnet", address_prefix="10.0.0.0/24")
                ],
            )
        ],
    )
    return subscription, AzureTopology(
        engagement_id="e1", tenant_id="t1", subscriptions=[subscription]
    )


def check_exporter_produces_real_svg(output_dir: Path) -> None:
    """DiagramExporter drives the CLI and writes a non-degenerate .svg."""
    from cna.diagram_engine.drawio_generator import generate_vnet_topology
    from cna.diagram_engine.export_pipeline import DiagramExporter

    subscription, _ = _topology()
    paths = DiagramExporter(output_dir=output_dir).export(
        generate_vnet_topology(subscription), OUTPUT_PREFIX
    )
    if ".svg" not in paths:
        raise SystemExit(f"no .svg among the exported formats: {sorted(paths)}")
    svg = paths[".svg"].read_text(encoding="utf-8")
    if "<svg" not in svg or len(svg) <= MIN_SVG_BYTES:
        raise SystemExit(f"exported SVG is degenerate ({len(svg)} bytes): {paths['.svg']}")
    print(f"ok: DiagramExporter wrote {len(svg)} bytes of SVG to {paths['.svg']}")


def check_encyclopedia_diagrams_render() -> None:
    """The encyclopedia report's current/future diagram SVGs both render."""
    from cna.modules.network.analysis.topology_classifier import classify_topology
    from cna.report_engine.encyclopedia_report import generate_diagram_svgs

    _, topology = _topology()
    current_svg, future_svg = generate_diagram_svgs(topology, classify_topology(topology))
    for label, svg in (("current", current_svg), ("future", future_svg)):
        if not svg or "<svg" not in svg:
            raise SystemExit(f"encyclopedia {label}-state diagram did not render")
        print(f"ok: encyclopedia {label}-state diagram rendered ({len(svg)} bytes)")


def main() -> int:
    drawio = shutil.which("drawio")
    if drawio is None:
        # Running this at all is a statement that the image carries the CLI; a
        # missing CLI is the failure the whole check exists to catch, never a skip.
        print("FAIL: no `drawio` on PATH — this image does not carry the CLI", file=sys.stderr)
        return 1
    print(f"draw.io CLI: {drawio}")
    with tempfile.TemporaryDirectory() as directory:
        check_exporter_produces_real_svg(Path(directory))
        check_encyclopedia_diagrams_render()
    print("draw.io export smoke test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
