"""Module registry — loads installed modules, lists stubs.

Reads every `cna/modules/*/module.yaml`. Until CORE T-714 nothing called this;
it is now what `cna module list` renders, so a malformed manifest reaches an
operator's terminal. A manifest that is not a mapping is skipped with a
warning rather than raising: one bad file must not hide the other seven.
"""

import logging
from pathlib import Path

import yaml

MODULES_DIR = Path(__file__).parent

logger = logging.getLogger("cna.modules.registry")


def list_all_modules() -> list:
    """Return all modules (installed + stubs), sorted by name.

    A manifest that does not parse, or that parses to anything other than a
    mapping (an empty file yields None, a top-level sequence yields a list), is
    skipped with a warning.
    """
    modules = []
    for manifest in sorted(MODULES_DIR.glob("*/module.yaml")):
        try:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            logger.warning("Skipping unreadable module manifest %s: %s", manifest, exc)
            continue
        if not isinstance(data, dict):
            logger.warning(
                "Skipping module manifest %s: expected a mapping, got %s",
                manifest,
                type(data).__name__,
            )
            continue
        modules.append(data)
    return sorted(modules, key=lambda m: str(m.get("name", "")))


def get_installed_modules() -> list:
    """Return names of installed modules only."""
    return [
        name
        for m in list_all_modules()
        if m.get("status") == "installed" and (name := m.get("name"))
    ]
