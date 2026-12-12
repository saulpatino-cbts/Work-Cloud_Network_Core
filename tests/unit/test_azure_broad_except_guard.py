"""Guard: bare `except Exception` in the Azure discovery module (CORE T-404).

The module once had 42 bare `except Exception` handlers, which is how a rejected
Azure credential came to be reported as a per-resource warning instead of an
auth failure. T-404 narrowed 30 of them to the `azure.core.exceptions` types the
guarded call actually raises and kept 12, each at a sweep boundary that must not
let one bad item abort the run.

This guard keeps that true:

  - the number of bare handlers may never rise above the pin, and the pin is
    lowered — never raised — when one more handler is narrowed;
  - every bare handler that remains carries a comment saying it is deliberate,
    on the `except` line itself or on the line above it.

It is a static check: it parses the module, it does not import or run it.
"""

from __future__ import annotations

import ast
from pathlib import Path

# The module under guard and the number of bare `except Exception` handlers it
# is allowed to contain. Declared here, never inlined below, so the ratchet has
# one place to move. Lower it when a handler is narrowed; never raise it.
AZURE_DISCOVERY_MODULE = (
    Path(__file__).resolve().parents[2]
    / "cna"
    / "modules"
    / "network"
    / "discovery"
    / "azure_discovery.py"
)
ALLOWED_BROAD_EXCEPT_HANDLERS = 12

# A remaining bare handler must say why, in a comment on its own line or the one
# above it, containing this marker.
DELIBERATE_MARKER = "deliberate"


def _broad_handler_lines(source: str) -> list[int]:
    """1-based line numbers of every `except Exception`-only handler."""
    found: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ExceptHandler) or node.type is None:
            continue
        caught = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
        names = {n.id for n in caught if isinstance(n, ast.Name)}
        if names == {"Exception"}:
            found.append(node.lineno)
    return found


def _is_marked_deliberate(lines: list[str], lineno: int) -> bool:
    """True when the handler line, or the line above it, is marked deliberate."""
    candidates = [lines[lineno - 1]]
    if lineno >= 2:
        candidates.append(lines[lineno - 2])
    return any(DELIBERATE_MARKER in c for c in candidates)


def test_the_module_is_present():
    assert AZURE_DISCOVERY_MODULE.is_file(), AZURE_DISCOVERY_MODULE


def test_bare_except_count_matches_the_pin():
    source = AZURE_DISCOVERY_MODULE.read_text(encoding="utf-8")
    found = _broad_handler_lines(source)

    assert len(found) <= ALLOWED_BROAD_EXCEPT_HANDLERS, (
        f"{len(found)} bare `except Exception` handlers in "
        f"{AZURE_DISCOVERY_MODULE.name}, pinned at {ALLOWED_BROAD_EXCEPT_HANDLERS} "
        f"(T-404). Catch the azure.core.exceptions type the call actually raises; "
        f"if the broad catch is a deliberate sweep boundary, say so in a comment "
        f"and raise the pin only with a reviewer's agreement. Lines: {found}"
    )
    assert len(found) == ALLOWED_BROAD_EXCEPT_HANDLERS, (
        f"only {len(found)} bare `except Exception` handlers remain — lower "
        f"ALLOWED_BROAD_EXCEPT_HANDLERS to {len(found)} so the ratchet holds."
    )


def test_every_remaining_bare_except_says_it_is_deliberate():
    source = AZURE_DISCOVERY_MODULE.read_text(encoding="utf-8")
    lines = source.splitlines()
    unmarked = [n for n in _broad_handler_lines(source) if not _is_marked_deliberate(lines, n)]

    assert not unmarked, (
        f"bare `except Exception` without a '{DELIBERATE_MARKER}' comment at "
        f"{AZURE_DISCOVERY_MODULE.name} line(s) {unmarked}. Narrow it to the "
        f"azure.core.exceptions type the guarded call raises, or add a comment "
        f"on that line saying why the broad catch is deliberate (T-404)."
    )
