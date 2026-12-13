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

Not every import is an edge
---------------------------

CORE #235 found the next shape of the same trap, and it is the reason this
guard now filters its edges. `aws_discovery.py` carried

    from cna.modules.network.discovery.aws_cost import AWSNetworkCost  # noqa: F401

`AWSNetworkCost` is a schema class that `aws_cost` does not define — it imports
it from `cna.core.topology_schema` — and nothing in `aws_discovery` used the
name. So the import reached `aws_cost` for no part of `aws_cost`, this guard
called the module live, and `AWSCostCollector`, the only thing in it, had no
caller at all. The false positive is not the guard being imprecise about
functions: it is the guard counting an import that conveys nothing.

Two filters close that class, and an edge must survive both:

  1. **The importing module must use the bound name.** An import whose name is
     never read binds nothing and is only executed for its side effects. Ruff's
     F401 already forbids these repository-wide, so one can exist only behind a
     `# noqa` — exactly how #235 hid.
  2. **The imported module must be where the name comes from.** For
     `from A import n`, the edge is attributed to whichever module actually
     defines `n`, following A's own re-export of it to its source. A module
     that merely passes a name through earns no reachability from it, which is
     the `__init__.py` re-export trap stated as a rule instead of a warning.

Both filters are conservative where they cannot be sure: `import a.b.c`, a
star-import, and a name whose definer cannot be resolved all confer
reachability as before. A dropped edge is never the last word either — a module
stays reached if any other edge reaches it.

What is still out of scope, said plainly: this is module granularity. A dead
function inside a module that something genuinely uses is invisible here, and
`tests/unit/test_discovery_is_read_only.py` is the guard that works on call
sites.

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
import re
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


def _parse(py_file: Path) -> ast.Module:
    source = py_file.read_text(encoding="utf-8")
    try:
        return ast.parse(source, filename=str(py_file))
    except SyntaxError as exc:  # pragma: no cover - a broken file in the tree
        raise AssertionError(
            f"{py_file.relative_to(REPO_ROOT)} does not parse, so the import "
            f"graph cannot be built: {exc}"
        ) from exc


def _package_parts(py_file: Path) -> list[str]:
    """The dotted parts of the package a file lives in, for relative imports."""
    own = list(py_file.relative_to(REPO_ROOT).with_suffix("").parts)
    # Stripping `__init__` yields the package itself, which is also the package
    # a plain module lives in — so one expression serves both cases.
    return own[:-1]


def resolve_import_from(node: ast.ImportFrom, package: list[str]) -> str:
    """The absolute module an `ImportFrom` names, or `""` when it cannot be."""
    if not node.level:
        return node.module or ""
    if node.level - 1 > len(package):
        # More dots than there are packages to climb: an ImportError at
        # runtime. Return nothing rather than resolve it to nonsense.
        return ""
    base = package[: len(package) - (node.level - 1)]
    tail = node.module.split(".") if node.module else []
    return ".".join(base + tail)


def used_names(tree: ast.Module) -> set[str]:
    """Names the module body reads, plus every word that appears in a string.

    The string sweep is deliberately generous: it catches `__all__` entries and
    string annotations, and it errs towards calling a name used. A guard that
    drops a real edge produces a false *failure*, which is worse than letting
    one dead import through — the second filter in `definer_of` still has to
    agree before an edge counts.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names |= set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", node.value))
    return names


def _module_level_statements(body: list[ast.stmt]) -> list[ast.stmt]:
    """Statements that run when the module is imported, `if`/`try` included.

    Function and class bodies are *not* descended into: an import inside a
    function binds nothing at module level, so it is neither a definition nor a
    re-export of the module that holds it.
    """
    out: list[ast.stmt] = []
    for stmt in body:
        out.append(stmt)
        if isinstance(stmt, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
            out.extend(_module_level_statements(stmt.body))
            out.extend(_module_level_statements(getattr(stmt, "orelse", [])))
            out.extend(_module_level_statements(getattr(stmt, "finalbody", [])))
            for handler in getattr(stmt, "handlers", []):
                out.extend(_module_level_statements(handler.body))
    return out


def module_facts(tree: ast.Module, package: list[str]) -> tuple[frozenset[str], dict[str, str]]:
    """What a module binds itself, and which names it merely passes through.

    Returns `(defines, reexports)`: the names bound by a `def`, `class` or
    assignment, and a map from each name bound by a `from X import name` to
    `X`. A name in both is a definition — the module took the import and did
    something of its own with it.
    """
    defines: set[str] = set()
    reexports: dict[str, str] = {}

    for stmt in _module_level_statements(tree.body):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defines.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    defines.add(target.id)
        elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
            if isinstance(stmt.target, ast.Name):
                defines.add(stmt.target.id)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                defines.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(stmt, ast.ImportFrom):
            source = resolve_import_from(stmt, package)
            for alias in stmt.names:
                if alias.name == "*" or not source:
                    continue
                reexports[alias.asname or alias.name] = source

    return frozenset(defines), {k: v for k, v in reexports.items() if k not in defines}


@cache
def _facts_of(dotted: str) -> tuple[frozenset[str], tuple[tuple[str, str], ...]]:
    path = _cna_modules()[dotted]
    defines, reexports = module_facts(_parse(path), _package_parts(path))
    return defines, tuple(sorted(reexports.items()))


def definer_of(
    module: str,
    name: str,
    *,
    is_module,
    facts_of,
    _seen: frozenset[str] = frozenset(),
) -> str:
    """The module `name` actually comes from, following re-exports.

    `from A import n` reaches whatever defines `n`, not necessarily A. When A
    only passes `n` through, A has contributed nothing and the edge belongs
    further along the chain. Where the answer cannot be established — A is not
    one of ours, A defines the name, a cycle, a star-import — the answer is A,
    so an unresolvable case keeps the old, permissive behaviour.
    """
    if not is_module(module) or module in _seen:
        return module
    if is_module(f"{module}.{name}"):
        # `from pkg import submodule` — the submodule is the thing reached.
        return f"{module}.{name}"
    defines, reexports = facts_of(module)
    if name in defines:
        return module
    source = dict(reexports).get(name)
    if source is None:
        return module
    return definer_of(
        source,
        name,
        is_module=is_module,
        facts_of=facts_of,
        _seen=_seen | {module},
    )


def reachability_edges(tree: ast.Module, package: list[str], *, is_module, facts_of) -> set[str]:
    """The modules this file's imports actually reach.

    An import earns an edge only when the file uses the name it binds and the
    target is where that name comes from. See this module's docstring for why
    both filters exist (CORE #235).
    """
    used = used_names(tree)
    reached: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound in used:
                    reached |= _prefixes(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = resolve_import_from(node, package)
            if not module:
                continue
            for alias in node.names:
                if alias.name == "*":
                    # Opaque: the module is executed and anything may come from
                    # it. Treated as reached, as it was before #235.
                    reached |= _prefixes(module)
                    continue
                if (alias.asname or alias.name) not in used:
                    continue
                reached |= _prefixes(
                    definer_of(module, alias.name, is_module=is_module, facts_of=facts_of)
                )
    return reached


@cache
def _import_edges() -> dict[Path, frozenset[str]]:
    """Every searched file, mapped to the `cna.*` modules its imports reach."""
    modules = _cna_modules()

    def is_module(name: str) -> bool:
        return name in modules

    return {
        source: frozenset(
            name
            for name in reachability_edges(
                _parse(source),
                _package_parts(source),
                is_module=is_module,
                facts_of=_facts_of,
            )
            if name in modules
        )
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
    # The wiring #235 added: the discovery path constructs the cost collector.
    # Named against the referrer we mean, because the point of #235 is that an
    # edge from somewhere else — a test, or an unused schema import — is not
    # the same fact.
    assert "cna/modules/network/discovery/aws_discovery.py" in importers(
        "cna.modules.network.discovery.aws_cost"
    )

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


# ---------------------------------------------------------------------------
# The two edge filters (CORE #235)
# ---------------------------------------------------------------------------


def _fake_universe(sources: dict[str, str]):
    """An `is_module` / `facts_of` pair over a dictionary of module sources.

    The filters are pure functions of a module index, so they are exercised
    against a two-or-three-module universe rather than against the repository.
    A test that needed the repository to hold the bug could only be written
    once the bug was back.
    """
    facts = {
        dotted: module_facts(ast.parse(src), dotted.split(".")[:-1])
        for dotted, src in sources.items()
    }

    def is_module(name: str) -> bool:
        return name in sources

    def facts_of(name: str):
        defines, reexports = facts[name]
        return defines, tuple(sorted(reexports.items()))

    return is_module, facts_of


def _edges(source: str, dotted: str, universe: dict[str, str]) -> set[str]:
    is_module, facts_of = _fake_universe(universe)
    return {
        name
        for name in reachability_edges(
            ast.parse(source),
            dotted.split(".")[:-1],
            is_module=is_module,
            facts_of=facts_of,
        )
        if is_module(name)
    }


#: The exact shape CORE #235 found: `aws_cost` holds the collector nothing
#: called, and re-exports a schema class it does not define.
_COST_UNIVERSE = {
    "cna.core.topology_schema": "class AWSNetworkCost:\n    pass\n",
    "cna.modules.network.discovery.aws_cost": (
        "from cna.core.topology_schema import AWSNetworkCost\n"
        "class AWSCostCollector:\n"
        "    def collect(self) -> AWSNetworkCost:\n"
        "        return AWSNetworkCost()\n"
    ),
}


def test_an_import_whose_name_is_never_used_is_not_an_edge():
    """The literal #235 line, `# noqa` and all, reaches nothing."""
    source = (
        "from cna.modules.network.discovery.aws_cost import AWSNetworkCost  "
        "# noqa: F401 (type ref)\n"
        "def go():\n"
        "    return 1\n"
    )
    assert _edges(source, "cna.modules.network.discovery.aws_discovery", _COST_UNIVERSE) == set()


def test_importing_a_name_a_module_only_re_exports_is_not_an_edge():
    """Even used, a schema class reaches the module that defines it.

    This is the half of the fix that survives someone deleting the `# noqa`:
    `aws_cost` passes `AWSNetworkCost` through from `topology_schema`, so the
    import says nothing about whether anything in `aws_cost` is alive.
    """
    source = (
        "from cna.modules.network.discovery.aws_cost import AWSNetworkCost\n"
        "def go(x: AWSNetworkCost) -> None:\n"
        "    return None\n"
    )
    reached = _edges(source, "cna.modules.network.discovery.aws_discovery", _COST_UNIVERSE)
    assert "cna.core.topology_schema" in reached
    assert "cna.modules.network.discovery.aws_cost" not in reached


def test_importing_a_name_the_module_defines_is_an_edge():
    """The fix must not make every import invisible — the wiring #235 added."""
    source = (
        "from cna.modules.network.discovery.aws_cost import AWSCostCollector\n"
        "def go():\n"
        "    return AWSCostCollector().collect()\n"
    )
    reached = _edges(source, "cna.modules.network.discovery.aws_discovery", _COST_UNIVERSE)
    assert "cna.modules.network.discovery.aws_cost" in reached


def test_a_name_used_only_in_a_string_annotation_still_counts():
    """`used_names` sweeps strings, so a quoted annotation is not a dead import."""
    source = (
        "from cna.modules.network.discovery.aws_cost import AWSCostCollector\n"
        'def go(c: "AWSCostCollector") -> None:\n'
        "    return None\n"
    )
    reached = _edges(source, "cna.modules.network.discovery.aws_discovery", _COST_UNIVERSE)
    assert "cna.modules.network.discovery.aws_cost" in reached


def test_an_unresolvable_import_keeps_the_permissive_answer():
    """Where the filters cannot be sure they must not drop the edge.

    A star-import, and a name that comes from outside `cna`, are both cases the
    guard cannot reason about. Both stay reached, so the fix can only ever make
    the guard stricter about imports it does understand.
    """
    universe = {
        "cna.shim": "from pydantic import BaseModel\n",
        "cna.opaque": "from cna.shim import *\n",
    }
    assert _edges("from cna.opaque import *\n", "cna.caller", universe) == {"cna.opaque"}
    # `BaseModel` is pydantic's, so `cna.shim` contributed nothing to it.
    assert (
        _edges("from cna.shim import BaseModel\nx = BaseModel\n", "cna.caller", universe) == set()
    )


def test_a_re_export_cycle_terminates():
    """Two modules re-exporting each other must not recurse forever.

    The chain comes back to where it started, which is the unresolvable case:
    the edge stays on the module that was imported, exactly as before #235.
    """
    universe = {
        "cna.a": "from cna.b import Thing\n",
        "cna.b": "from cna.a import Thing\n",
    }
    assert _edges("from cna.a import Thing\nx = Thing\n", "cna.caller", universe) == {"cna.a"}


def test_a_function_local_import_does_not_make_the_module_a_re_exporter():
    """`module_facts` reads module-level statements only.

    `aws_discovery` imports the cost collector inside a method. If that counted
    as a re-export, a caller asking `aws_discovery` for `AWSCostCollector`
    would be sent to `aws_cost` — a name `aws_discovery` does not actually
    publish.
    """
    source = "def go():\n    from cna.other import Thing\n    return Thing\n"
    defines, reexports = module_facts(ast.parse(source), ["cna"])
    assert defines == frozenset({"go"})
    assert reexports == {}


def test_the_repository_still_shows_the_cost_schema_re_export():
    """The filter is pointed at the real module, not only at a fake one."""
    modules = _cna_modules()
    assert "cna.modules.network.discovery.aws_cost" in modules

    def is_module(name: str) -> bool:
        return name in modules

    assert (
        definer_of(
            "cna.modules.network.discovery.aws_cost",
            "AWSNetworkCost",
            is_module=is_module,
            facts_of=_facts_of,
        )
        == "cna.core.topology_schema"
    )
    assert (
        definer_of(
            "cna.modules.network.discovery.aws_cost",
            "AWSCostCollector",
            is_module=is_module,
            facts_of=_facts_of,
        )
        == "cna.modules.network.discovery.aws_cost"
    )
