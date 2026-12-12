"""Guard: every `cna.*` module is reachable from something (CORE T-714).

T-714 found 26 modules in the `cna` package that nothing reached: superseded
duplicates, re-export shims for a phase that never shipped, file-writing
wrappers the current architecture routes around, and `# TODO` files with no
code in them. Nineteen files were deleted, `cna.modules.registry` was wired to
`cna module list`, and six package markers were accepted as deliberate.

This guard keeps that true. It builds the import graph with `ast`, over every
Python file in `cna/`, `apps/`, `tests/` and `scripts/`, and then asks the
question that matters: **is this module reachable?** — not merely "does some
file mention it". Reachability starts from

  * the console-script entry points declared in `pyproject.toml`, and
  * every `cna.*` module imported from outside the `cna` package itself,

and follows `cna` -> `cna` import edges from there, adding each reached
module's ancestor packages (importing `cna.a.b` executes `cna.a`).

Asking for reachability rather than "is it mentioned" is deliberate. Two dead
modules that import each other each have a referrer, so a mention-counting
guard passes them both — and a mutually-importing pair of shims is exactly what
T-714 deleted. A re-export in a package `__init__.py` is the same trap.

It is a ratchet, in the shape of `test_azure_broad_except_guard.py`: a pinned
count plus a named allow-list. Both move *down* as modules are wired or
removed. Adding to the allow-list means accepting a module nothing reaches,
which needs a reason beside it and a reviewer who agrees.

It is a static check: it parses the files, it does not import or run them.

Known limit, stated so nobody reads more into a pass than is there: this guard
works at module granularity, and a module imported by a test counts as
reached. A module whose only caller is its own test still passes. Dead
*functions* inside a reachable module are out of its scope too.
"""

from __future__ import annotations

import ast
import tomllib
from functools import cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CNA_PACKAGE = REPO_ROOT / "cna"
PYPROJECT = REPO_ROOT / "pyproject.toml"

# Trees searched for references to `cna.*`.
SEARCH_ROOTS = ("cna", "apps", "tests", "scripts")

# Never walked: vendored agent configuration (which pyproject also keeps out of
# lint and typing), dependency trees, and build artefacts.
EXCLUDED_PARTS = frozenset(
    {
        ".agents",
        ".claude",
        ".codex",
        ".kiro",
        ".venv",
        "__pycache__",
        "node_modules",
        "venv",
    }
)

# `cna.*` modules that nothing reaches, and deliberately so. Each entry needs a
# reason. Lower the pin and drop the entry when one is wired or deleted; never
# add one to make a red build green.
#
# All six are the package marker of a module directory whose `module.yaml` IS
# read at runtime, by `cna.modules.registry.list_all_modules` (which globs
# `*/module.yaml`) and by `scripts/validate_module_deps.py`. The manifest is the
# whole module: `container`, `dns`, `hybrid` and `iam` are declared
# `available_not_installed` and ship no code at all, and `landingzone` and
# `zerotrust` are analysis layers over data the network and security modules
# collect, with no module of their own to import. The `__init__.py` is what
# makes setuptools' `packages.find` treat the directory as part of the
# distribution, so it stays even though no `import` names it.
ALLOWED_UNREACHABLE = frozenset(
    {
        "cna.modules.container",
        "cna.modules.dns",
        "cna.modules.hybrid",
        "cna.modules.iam",
        "cna.modules.landingzone",
        "cna.modules.zerotrust",
    }
)
ALLOWED_UNREACHABLE_COUNT = 6


def _is_searchable(path: Path) -> bool:
    """True unless the path passes through an excluded directory.

    Matched against the path *relative to the repository root*: a git worktree
    of this repository lives under `.claude/worktrees/`, so testing the
    absolute path would exclude every file in the tree.
    """
    return not EXCLUDED_PARTS.intersection(path.relative_to(REPO_ROOT).parts)


def _dotted_name(py_file: Path) -> str:
    """`cna/core/auth.py` -> `cna.core.auth`; a package's `__init__` -> the package."""
    parts = list(py_file.relative_to(REPO_ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _prefixes(dotted: str) -> set[str]:
    """`a.b.c` -> {`a`, `a.b`, `a.b.c`} — importing a submodule loads its parents."""
    bits = dotted.split(".")
    return {".".join(bits[: i + 1]) for i in range(len(bits))}


@cache
def _cna_modules() -> dict[str, Path]:
    return {_dotted_name(p): p for p in sorted(CNA_PACKAGE.rglob("*.py")) if _is_searchable(p)}


@cache
def _python_sources() -> tuple[Path, ...]:
    found: list[Path] = []
    for root in SEARCH_ROOTS:
        base = REPO_ROOT / root
        if base.is_dir():
            found.extend(p for p in sorted(base.rglob("*.py")) if _is_searchable(p))
    return tuple(found)


def _imported_names(py_file: Path) -> set[str]:
    """Every dotted name this file imports, relative imports resolved."""
    source = py_file.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(py_file))
    except SyntaxError as exc:  # pragma: no cover - a broken file in the tree
        raise AssertionError(
            f"{py_file.relative_to(REPO_ROOT)} does not parse, so the import "
            f"graph cannot be built: {exc}"
        ) from exc

    own = list(py_file.relative_to(REPO_ROOT).with_suffix("").parts)
    # Stripping `__init__` yields the package itself, which is also the package
    # a plain module lives in — so one expression serves both cases.
    package = own[:-1]

    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names |= _prefixes(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.level - 1 > len(package):
                    # More dots than there are packages to climb: an ImportError
                    # at runtime. Skip rather than resolve it to nonsense.
                    continue
                base = package[: len(package) - (node.level - 1)]
                tail = node.module.split(".") if node.module else []
                module = ".".join(base + tail)
            else:
                module = node.module or ""
            if not module:
                continue
            names |= _prefixes(module)
            # `from pkg import thing` — `thing` may itself be a submodule.
            names |= {f"{module}.{alias.name}" for alias in node.names}
    return names


@cache
def _import_edges() -> dict[Path, frozenset[str]]:
    """Every searched file, mapped to the `cna.*` modules it imports."""
    modules = _cna_modules()
    return {
        source: frozenset(name for name in _imported_names(source) if name in modules)
        for source in _python_sources()
    }


def _entry_point_modules() -> set[str]:
    """Modules named by a console script or entry point in pyproject.toml."""
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    project = data.get("project", {})

    targets: list[str] = list(project.get("scripts", {}).values())
    targets += list(project.get("gui-scripts", {}).values())
    for group in project.get("entry-points", {}).values():
        targets += list(group.values())

    names: set[str] = set()
    for target in targets:
        module = target.split(":", 1)[0].strip()
        if module:
            names |= _prefixes(module)
    return names


def _roots() -> set[str]:
    """Where reachability starts: entry points, and imports from outside `cna`."""
    modules = _cna_modules()
    roots = {name for name in _entry_point_modules() if name in modules}

    for source, imported in _import_edges().items():
        if CNA_PACKAGE in source.parents:
            continue  # an import from inside `cna` is an edge, not a root
        roots |= set(imported)
    return roots


@cache
def _unreachable_modules() -> tuple[str, ...]:
    """`cna.*` modules not reachable from any root."""
    modules = _cna_modules()
    edges = _import_edges()

    # module -> the cna modules it imports
    out_edges: dict[str, set[str]] = {name: set() for name in modules}
    for source, imported in edges.items():
        owner = _dotted_name(source)
        if owner in out_edges:
            out_edges[owner] |= set(imported) - {owner}

    reached: set[str] = set()
    stack = sorted(_roots())
    while stack:
        current = stack.pop()
        if current in reached or current not in modules:
            continue
        reached.add(current)
        # Importing `cna.a.b` executes `cna.a` and `cna`.
        stack.extend(_prefixes(current) - reached)
        stack.extend(out_edges.get(current, set()) - reached)

    return tuple(sorted(set(modules) - reached))


def test_the_package_and_manifest_are_present():
    assert CNA_PACKAGE.is_dir(), CNA_PACKAGE
    assert PYPROJECT.is_file(), PYPROJECT


def test_the_graph_itself_resolves_known_references():
    """The guard is worthless if its graph silently finds nothing.

    Each of these is reached a different way, and each is asserted against the
    *referrer we mean*, not merely against being reachable somehow — otherwise
    a second importer elsewhere would keep the canary green after the edge it
    was meant to watch had gone.
    """
    edges = _import_edges()

    def importers(dotted: str) -> set[str]:
        return {
            str(source.relative_to(REPO_ROOT)).replace("\\", "/")
            for source, imported in edges.items()
            if dotted in imported
        }

    # A console script, named nowhere else in the tree.
    assert "cna.cli.main" in _entry_point_modules()
    # `from cna.cli.commands import module_cmd` in the CLI root.
    assert "cna/cli/main.py" in importers("cna.cli.commands.module_cmd")
    # The wiring T-714 added: the CLI command reads the registry.
    assert "cna/cli/commands/module_cmd.py" in importers("cna.modules.registry")

    unreachable = set(_unreachable_modules())
    for reached in ("cna.cli.main", "cna.cli.commands.module_cmd", "cna.modules.registry"):
        assert reached not in unreachable, (
            f"{reached} was reported unreachable. The guard's import graph is "
            f"broken — fix it before trusting any other result in this file."
        )


def test_the_graph_finds_a_plausible_number_of_edges():
    """A graph that resolves almost nothing would pass every other test here."""
    resolved = sum(len(imported) for imported in _import_edges().values())
    assert resolved > 100, (
        f"the import graph resolved only {resolved} cna.* edges across "
        f"{len(_python_sources())} files — it is not working."
    )


def test_no_unlisted_cna_module_is_unreachable():
    unexpected = sorted(set(_unreachable_modules()) - ALLOWED_UNREACHABLE)

    assert not unexpected, (
        f"{len(unexpected)} cna.* module(s) that nothing reaches: "
        f"{', '.join(unexpected)}. Either wire each one to the caller that "
        f"should be using it, or delete it (CORE T-714). If it must stay "
        f"unreachable, add it to ALLOWED_UNREACHABLE with the reason and "
        f"raise ALLOWED_UNREACHABLE_COUNT — with a reviewer's agreement."
    )


def test_the_allow_list_has_not_gone_stale():
    modules = _cna_modules()
    unreachable = set(_unreachable_modules())

    missing = sorted(name for name in ALLOWED_UNREACHABLE if name not in modules)
    assert not missing, (
        f"ALLOWED_UNREACHABLE names module(s) that no longer exist: "
        f"{', '.join(missing)}. Remove them and lower "
        f"ALLOWED_UNREACHABLE_COUNT to {len(ALLOWED_UNREACHABLE) - len(missing)}."
    )

    now_reached = sorted(ALLOWED_UNREACHABLE - unreachable)
    assert not now_reached, (
        f"ALLOWED_UNREACHABLE names module(s) that something reaches now: "
        f"{', '.join(now_reached)}. Remove them and lower "
        f"ALLOWED_UNREACHABLE_COUNT to {len(ALLOWED_UNREACHABLE) - len(now_reached)} "
        f"so the ratchet holds."
    )


def test_allow_list_matches_the_pin():
    assert len(ALLOWED_UNREACHABLE) == ALLOWED_UNREACHABLE_COUNT, (
        f"ALLOWED_UNREACHABLE holds {len(ALLOWED_UNREACHABLE)} entries but the "
        f"pin says {ALLOWED_UNREACHABLE_COUNT}. Move the pin deliberately; it "
        f"is the one number a reviewer reads."
    )
