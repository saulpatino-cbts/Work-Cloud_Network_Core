"""CLI: cna module — assessment module inventory.

`cna module list` reads the module manifests through `cna.modules.registry`,
which is the one place that knows where they live. Before CORE T-714 this
printed a "Phase A: TODO" placeholder and the registry had no caller at all.

`cna module install` remains a placeholder: nothing in the platform installs a
module at runtime yet (every shipping module is present in the image), so there
is no install path to call.
"""

import click
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from cna.modules.registry import list_all_modules

console = Console()

# Manifest status values, and how each is shown. Declared here and resolved at
# runtime from the manifest's own `status` — never spelled out at a call site.
_STATUS_LABELS: dict[str, str] = {
    "installed": "[green]installed[/green]",
    "available_not_installed": "[yellow]available[/yellow]",
}
_UNKNOWN_STATUS_LABEL = "[red]unknown[/red]"

# Shown when a manifest omits a field. One constant, not a literal per column.
_MISSING = "—"


def _cell(value: object) -> str:
    """One manifest value as a safe table cell.

    YAML decides these types, not us: `version: 1.0` is a float and rich
    refuses to render a non-string, and a `display_name` containing square
    brackets would otherwise be parsed as rich markup.
    """
    if value is None or value == "":
        return _MISSING
    return escape(str(value))


def _depends_on_cell(value: object) -> str:
    """`depends_on` as a cell. A bare scalar is one dependency, not a string to
    iterate — joining it character by character would print `n, e, t, ...`."""
    if not value:
        return _MISSING
    if isinstance(value, str):
        return escape(value)
    if isinstance(value, (list, tuple)):
        return escape(", ".join(str(v) for v in value))
    return escape(str(value))


@click.group(name="module")
def module():
    """Manage assessment modules."""
    pass


@module.command(name="list")
def list_modules():
    """List all available and installed modules (including stubs)."""
    modules = list_all_modules()
    if not modules:
        console.print("[yellow]No module manifests found.[/yellow]")
        return

    table = Table(title="CNA assessment modules")
    table.add_column("Name")
    table.add_column("Version")
    table.add_column("Status")
    table.add_column("Depends on")
    table.add_column("Display name")

    for manifest in modules:
        status = manifest.get("status")
        # A list or dict status is unhashable, so look it up defensively.
        label = (
            _STATUS_LABELS.get(status, _UNKNOWN_STATUS_LABEL)
            if isinstance(status, str)
            else _UNKNOWN_STATUS_LABEL
        )
        table.add_row(
            _cell(manifest.get("name")),
            _cell(manifest.get("version")),
            label,
            _depends_on_cell(manifest.get("depends_on")),
            _cell(manifest.get("display_name")),
        )

    console.print(table)


@module.command(name="install")
@click.argument("module_name")
def install(module_name):
    """Install an available module."""
    console.print(f"[yellow]Phase A: TODO — install {module_name}[/yellow]")
