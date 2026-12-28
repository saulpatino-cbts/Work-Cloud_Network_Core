"""Static guard: ``.env.example`` is the authoritative runtime environment inventory (CORE T-711).

``CLAUDE.md`` names ``.env.example`` as the authoritative inventory of the runtime environment
contract — the list the appliance repositories' Terraform injects into the containers. Nothing
enforced it, so the file drifted from the code: ``CREDENTIAL_ENCRYPTION_KEY`` (the name
``cna/core/credential_crypto.py`` and ``apps/cna-web/lib/crypto.ts`` actually read) was documented
only in prose, the AWS storage variable ``CNA_STORAGE_BUCKET`` was missing entirely, and
``CNA_API_INTERNAL_URL`` lived only in the web app's own ``.env.example``. A wrong or missing name
here is a deployment failure, because the appliance injects what this file says.

What is checked:

* every environment variable the shipped code reads is documented as a ``NAME=`` entry in the root
  ``.env.example``;
* every ``NAME=`` entry in the root ``.env.example`` is read by the shipped code, by a dependency
  listed in :data:`READ_BY_DEPENDENCY`, or is an injected-but-unconsumed contract item listed in
  :data:`INJECTED_NOT_READ`;
* the web app's own ``apps/cna-web/.env.example`` documents no variable the root inventory omits,
  and none the web app does not read.

False positives are kept out by scope, not by a loose match: test files, vendored agent
configuration, ``node_modules`` and build output are not scanned, and the allow-lists below are
explicit, commented and themselves checked for stale entries. Indirect reads
(``os.environ.get(CONSTANT)``, ``process.env[ident]``, an environment ``Mapping`` passed to a
helper) are resolved through string constants and the small named lists in :data:`PY_ENV_WRAPPERS`,
:data:`PY_ENV_MAPPING_FUNCTIONS` and :data:`TS_DYNAMIC_READS`. An indirection this guard cannot
resolve is reported as unresolved and fails the test rather than being skipped, so a new one has to
be declared here. :func:`test_the_scanners_catch_indirect_reads` pins that behaviour against
purpose-built fixtures.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ROOT_INVENTORY = ROOT / ".env.example"
WEB_INVENTORY = ROOT / "apps" / "cna-web" / ".env.example"

# Shipped source only. `tests/` and `scripts/` are developer tooling, not the runtime contract the
# appliances inject, so a variable read there alone never has to be documented.
PY_SOURCE_ROOTS = (ROOT / "cna", ROOT / "apps" / "cna-api")
TS_SOURCE_ROOTS = (ROOT / "apps" / "cna-web",)

# Vendored agent configuration (CLAUDE.md: not project source), dependencies and build output.
# Deliberately short: a directory name that a first-party module could plausibly use (`tests`,
# `build`) is NOT listed, because excluding it by name anywhere in the path would silently drop
# real source. Test *files* are filtered by TEST_FILE_RE instead.
EXCLUDED_DIR_NAMES = frozenset(
    {".agents", ".claude", ".codex", ".git", ".kiro", ".next", "__pycache__", "node_modules"}
)
PY_SUFFIXES = (".py",)
TS_SUFFIXES = (".ts", ".tsx", ".js", ".mjs", ".cjs")
TEST_FILE_RE = re.compile(r"(^|[./\\])(test_[^/\\]*\.py|[^/\\]*\.(test|spec)\.[tj]sx?)$")

ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
# `NAME=value` at the start of a line, or `#NAME=value` with no space after the hash — the form
# used for a variable that is documented but must stay unset by default, because an empty value
# would behave differently from an absent one. The commented tables at the top of `.env.example`
# list GitHub Actions secret and variable names, which are deliberately NOT runtime env vars
# ("These are NOT set in .env"); they are written `# NAME | description`, with a space and no `=`,
# so they are not parsed as inventory entries.
INVENTORY_ENTRY_RE = re.compile(r"^#?([A-Z][A-Z0-9_]*)=")

# ---------------------------------------------------------------------------
# Allow-lists — the only places a genuine exception belongs.
# ---------------------------------------------------------------------------

# Read by the code but deliberately absent from the inventory: supplied by the runtime or the image
# itself, never by the appliance's Terraform, so documenting it would invite an operator to set it
# by hand.
NOT_IN_INVENTORY = {
    # Set by Node.js / Next.js itself (`next dev` vs `next start`); never injected.
    "NODE_ENV",
    # Set by Next.js itself ("nodejs" | "edge") when it calls instrumentation.ts register();
    # never injected.
    "NEXT_RUNTIME",
    # Baked into every image by 200-build-images.yml (CLAUDE.md contract item 4); the inventory
    # says so in a comment rather than as an entry, because setting it by hand would lie about
    # which build is running.
    "CNA_BUILD_SHA",
    # Listen address of the Next.js standalone server, set by `ENV` in apps/cna-web/Dockerfile
    # and read by apps/cna-web/runtime/start.mjs to put the CORE #251 TLS listener where server.js
    # would have listened. Image defaults, not something the appliances inject.
    "PORT",
    "HOSTNAME",
}

# The readers are bound to names rather than repeated as literals. Besides removing the duplication,
# it keeps a variable name ending in SECRET from sitting next to a quoted literal, which is the
# keyword-to-literal shape detect-secrets flags. No value here is a credential.
_BOTOCORE = (
    "botocore default credential chain"  # `cna discover aws`, boto3 clients in cna/ai_engine.
)
_NEXT_AUTH = "next-auth"
# azure-identity EnvironmentCredential, the first link of DefaultAzureCredential (azure_discovery,
# cna/ai_engine). cna/core/auth.py read these too until CORE #193 removed its unused stubs.
_AZURE_IDENTITY = "azure-identity EnvironmentCredential (DefaultAzureCredential chain)"
# Read only by the unused credential stubs that CORE #193 removed from cna/core/auth.py.
_REMOVED_AUTH_STUB = "only reader was the unused cna/core/auth.py stub removed by CORE #193"

# Documented in the inventory but read by a dependency rather than by our own code. Each entry names
# the reader, so a stale row cannot hide here.
READ_BY_DEPENDENCY = {
    "AWS_ACCESS_KEY_ID": _BOTOCORE,
    "AWS_SECRET_ACCESS_KEY": _BOTOCORE,
    "AWS_SESSION_TOKEN": _BOTOCORE,
    "AZURE_CLIENT_ID": _AZURE_IDENTITY,
    "AZURE_CLIENT_SECRET": _AZURE_IDENTITY,
    "AZURE_TENANT_ID": _AZURE_IDENTITY,
    # next-auth reads its own signing secret from the environment. apps/cna-web/lib/auth.ts
    # configures NextAuth but never touches this variable.
    "NEXTAUTH_SECRET": _NEXT_AUTH,
}

# Documented in the inventory, injected by the appliances, and consumed by nothing in this
# repository today. They stay documented because removing them would change what the appliances
# inject — a core <-> appliance contract change (CLAUDE.md contract item 4) — but each one is a
# standing follow-up, not a read.
INJECTED_NOT_READ = {
    # The Azure appliance's Terraform injects it into the containers, but no OpenTelemetry or
    # Application Insights collector is wired up in cna/, apps/cna-api/ or apps/cna-web/ (the only
    # azure-monitor dependency is azure-monitor-query, used for traffic analytics, not for export).
    "APPLICATIONINSIGHTS_CONNECTION_STRING": "no telemetry exporter is initialised in this repo",
    # Provisioned by the Azure appliance's Terraform; no CNA code opens a Key Vault.
    "AZURE_KEY_VAULT_URL": _REMOVED_AUTH_STUB,
    # Discovery takes role ARNs and the external ID per engagement from the web app, not from
    # these process variables; the names stay for the publish workflow secret of the same name.
    "CNA_AWS_EXTERNAL_ID": _REMOVED_AUTH_STUB,
    "CNA_AWS_ROLE_ARN": _REMOVED_AUTH_STUB,
}

# Documented in apps/cna-web/.env.example and read by a web dependency rather than by the web app's
# own TypeScript. Kept separate from READ_BY_DEPENDENCY because the Python side does read this one.
WEB_READ_BY_DEPENDENCY = {
    # Prisma resolves the datasource from schema.prisma's env("DATABASE_URL") binding.
    "DATABASE_URL": "prisma",
}

# Python helpers that take an environment-variable NAME as an argument. Each entry maps the function
# name to the index of that argument within ``node.args`` (``self`` is not in ``node.args``).
# Listing them explicitly keeps the scan from treating every string literal as a variable name.
PY_ENV_WRAPPERS = {
    "_positive_int_env": 0,  # apps/cna-api/db.py — (name, default)
    "_positive_float_env": 0,  # apps/cna-api/db.py — (name, default)
    "_byo_model": 1,  # cna/ai_engine/chat_agent.py — (provider, env_name, default)
}

# Python helpers that take the whole environment as a Mapping. Each entry maps the function name to
# the parameter that holds it; reads of that parameter inside the function body are scanned as
# environment reads, and passing a bare ``os.environ`` to anything else is reported as unresolved.
PY_ENV_MAPPING_FUNCTIONS = {
    "_validate_startup_config": "env",  # apps/cna-api/main.py
}

# ``os.environ`` methods that take a variable name as their first argument.
PY_ENV_METHODS = frozenset({"get", "setdefault", "pop"})

# TypeScript computed reads (`process.env[ident]`) whose identifier is not a module-level string
# constant. Keyed by the repository-relative file and the identifier; the value is every name the
# expression can produce.
TS_DYNAMIC_READS = {
    # lib/ai-engine.ts byoModel(): `provider === "anthropic" ? ... : ...`
    ("apps/cna-web/lib/ai-engine.ts", "envName"): ("CNA_ANTHROPIC_MODEL", "CNA_OPENAI_MODEL"),
}


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------


def _walk(root: Path, suffixes: tuple[str, ...]) -> list[Path]:
    """Every source file under ``root``, skipping vendored trees and test files."""
    files: list[Path] = []
    if not root.is_dir():
        return files
    stack = [root]
    while stack:
        directory = stack.pop()
        for entry in sorted(directory.iterdir()):
            if entry.is_dir():
                if entry.name not in EXCLUDED_DIR_NAMES:
                    stack.append(entry)
            elif entry.suffix in suffixes and not TEST_FILE_RE.search(entry.name):
                files.append(entry)
    return sorted(files)


def _relative(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:  # a fixture tree outside the repository
        return path.as_posix()


def _skipped_bodies(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name in PY_ENV_WRAPPERS | PY_ENV_MAPPING_FUNCTIONS.keys()
    )


def _nodes(tree: ast.AST):
    """Walk the tree, skipping the bodies of the declared wrapper and mapping helpers.

    Those read the environment through a parameter; the names they resolve to live at the call site
    (wrappers) or are scanned separately (mapping helpers). Descending into the body here would
    report an unresolvable read.
    """
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(child for child in ast.iter_child_nodes(node) if not _skipped_bodies(child))


def _string_constants(tree: ast.AST) -> dict[str, str]:
    """``NAME = "LITERAL"`` bindings that look like env-var names, at any nesting level."""
    constants: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target, value = node.targets[0], node.value
        if (
            isinstance(target, ast.Name)
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and ENV_NAME_RE.match(value.value)
        ):
            constants[target.id] = value.value
    return constants


def _is_environ_ref(node: ast.AST) -> bool:
    """``os.environ`` or a bare ``environ`` imported with ``from os import environ``."""
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ"
    )


def _is_getenv(func: ast.AST) -> bool:
    return (isinstance(func, ast.Attribute) and func.attr == "getenv") or (
        isinstance(func, ast.Name) and func.id == "getenv"
    )


class _Collector:
    """Accumulates resolved variable names and the reads that could not be resolved."""

    def __init__(self) -> None:
        self.names: set[str] = set()
        self.unresolved: list[str] = []

    def record(
        self, argument: ast.AST | None, constants: dict[str, str], rel: str, line: object
    ) -> None:
        if argument is None:
            self.unresolved.append(f"{rel}:{line} (no positional name argument)")
            return
        resolved = _resolve(argument, constants)
        if resolved is None:
            self.unresolved.append(f"{rel}:{getattr(argument, 'lineno', line)}")
        elif ENV_NAME_RE.match(resolved):
            self.names.add(resolved)
        else:
            self.unresolved.append(
                f"{rel}:{getattr(argument, 'lineno', line)} ({resolved!r} is not an env-var name)"
            )


def _resolve(node: ast.AST, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def _scan_mapping_function(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    parameter: str,
    constants: dict[str, str],
    rel: str,
    collector: _Collector,
) -> None:
    """Scan ``parameter.get("X")`` / ``parameter["X"]`` inside a declared mapping helper."""
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == parameter
        ):
            collector.record(node.slice, constants, rel, node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in PY_ENV_METHODS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == parameter
        ):
            collector.record(node.args[0] if node.args else None, constants, rel, node.lineno)


def scan_python(roots: tuple[Path, ...] = PY_SOURCE_ROOTS) -> tuple[set[str], list[str]]:
    """Return (variable names read, unresolved reads) across the shipped Python."""
    collector = _Collector()
    for source_root in roots:
        for path in _walk(source_root, PY_SUFFIXES):
            rel = _relative(path)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            constants = _string_constants(tree)

            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    parameter = PY_ENV_MAPPING_FUNCTIONS.get(node.name)
                    if parameter:
                        _scan_mapping_function(node, parameter, constants, rel, collector)

            for node in _nodes(tree):
                if isinstance(node, ast.Subscript) and _is_environ_ref(node.value):
                    collector.record(node.slice, constants, rel, node.lineno)
                    continue
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr in PY_ENV_METHODS
                    and _is_environ_ref(func.value)
                ) or _is_getenv(func):
                    collector.record(
                        node.args[0] if node.args else None, constants, rel, node.lineno
                    )
                    continue
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if called in PY_ENV_WRAPPERS:
                    index = PY_ENV_WRAPPERS[called]
                    collector.record(
                        node.args[index] if len(node.args) > index else None,
                        constants,
                        rel,
                        node.lineno,
                    )
                    continue
                # The whole environment handed to something that is not a declared mapping helper:
                # its reads are invisible to this scan, so say so instead of passing silently.
                if any(_is_environ_ref(argument) for argument in node.args) and (
                    called not in PY_ENV_MAPPING_FUNCTIONS
                ):
                    collector.unresolved.append(
                        f"{rel}:{node.lineno} (os.environ passed to {called or 'a callable'}())"
                    )
    return collector.names, collector.unresolved


TS_CONSTANT_RE = re.compile(
    r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*(?::\s*[^=]+)?=\s*[\"']([A-Z][A-Z0-9_]*)[\"']",
    re.MULTILINE,
)
TS_ENV_RE = re.compile(
    r"process\.env(?:\.([A-Za-z_$][\w$]*)|\[\s*(?:[\"']([^\"']+)[\"']|([A-Za-z_$][\w$]*))\s*\])"
)
TS_DESTRUCTURE_RE = re.compile(r"\{([^{}]*)\}\s*=\s*process\.env")


def scan_typescript(roots: tuple[Path, ...] = TS_SOURCE_ROOTS) -> tuple[set[str], list[str]]:
    """Return (variable names read, unresolved reads) across the shipped web app."""
    names: set[str] = set()
    unresolved: list[str] = []
    for source_root in roots:
        for path in _walk(source_root, TS_SUFFIXES):
            rel = _relative(path)
            text = path.read_text(encoding="utf-8")
            constants = dict(TS_CONSTANT_RE.findall(text))

            for block in TS_DESTRUCTURE_RE.findall(text):
                for part in block.split(","):
                    key = part.split(":")[0].split("=")[0].strip()
                    if not key:
                        continue
                    if ENV_NAME_RE.match(key):
                        names.add(key)
                    else:
                        unresolved.append(f"{rel}: destructured process.env key {key!r}")

            for direct, quoted, identifier in TS_ENV_RE.findall(text):
                literal = direct or quoted
                if literal:
                    if ENV_NAME_RE.match(literal):
                        names.add(literal)
                    else:
                        unresolved.append(f"{rel}: process.env.{literal} is not an env-var name")
                    continue
                if identifier in constants:
                    names.add(constants[identifier])
                elif declared := TS_DYNAMIC_READS.get((rel, identifier)):
                    names.update(declared)
                else:
                    unresolved.append(f"{rel}: process.env[{identifier}]")
    return names, unresolved


def read_inventory(path: Path) -> set[str]:
    return {
        match.group(1)
        for line in path.read_text(encoding="utf-8").splitlines()
        if (match := INVENTORY_ENTRY_RE.match(line))
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

# Names that must appear in any healthy scan. They catch a scan that silently found nothing —
# a broken exclusion rule or a moved source root — which would otherwise make the guard vacuous.
SCAN_SENTINELS = {
    "CREDENTIAL_ENCRYPTION_KEY",  # apps/cna-web/lib/crypto.ts, cna/core/credential_crypto.py
    "CNA_BYO_KEY_ENCRYPTION_KEY",  # both tiers, separate from the cloud credential keyring
    "CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS",
    "CNA_STORAGE_BUCKET",  # apps/cna-web/lib/storage.ts
    "CNA_DB_POOL_MAX",  # apps/cna-api/db.py, through a wrapper
    "CNA_BYO_AI_PROVIDERS",  # both sides, through a string constant
    "LOCAL_ADMIN_PASSWORD",  # apps/cna-web/prisma/seed-local-admin.js
}


@pytest.fixture(scope="module")
def scan() -> tuple[set[str], set[str]]:
    """(every variable the shipped code reads, the subset the web app reads)."""
    python_names, python_unresolved = scan_python()
    typescript_names, typescript_unresolved = scan_typescript()
    unresolved = python_unresolved + typescript_unresolved
    assert not unresolved, (
        "Environment reads this guard cannot resolve to a name:\n  "
        + "\n  ".join(unresolved)
        + "\nDeclare the indirection in PY_ENV_WRAPPERS, PY_ENV_MAPPING_FUNCTIONS or "
        "TS_DYNAMIC_READS so the inventory check stays complete."
    )
    return python_names | typescript_names, typescript_names


def test_the_scan_reaches_the_shipped_source(scan: tuple[set[str], set[str]]) -> None:
    code_variables, _ = scan
    missing = sorted(SCAN_SENTINELS - code_variables)
    assert not missing, (
        "The scan did not find variables that are definitely read; it is not reaching the source "
        f"(check EXCLUDED_DIR_NAMES and the source roots): {missing}"
    )


def test_byo_keyring_is_used_in_both_tiers() -> None:
    byo_keyring = {"CNA_BYO_KEY_ENCRYPTION_KEY", "CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS"}
    assert byo_keyring <= scan_python()[0]
    assert byo_keyring <= scan_typescript()[0]


def test_every_variable_the_code_reads_is_documented(scan: tuple[set[str], set[str]]) -> None:
    code_variables, _ = scan
    documented = read_inventory(ROOT_INVENTORY)
    missing = sorted(code_variables - documented - NOT_IN_INVENTORY)
    assert not missing, (
        "Read by the shipped code but missing from .env.example, the authoritative runtime "
        f"inventory the appliances inject from: {missing}"
    )


def test_every_documented_variable_is_read(scan: tuple[set[str], set[str]]) -> None:
    code_variables, _ = scan
    documented = read_inventory(ROOT_INVENTORY)
    excused = set(READ_BY_DEPENDENCY) | set(INJECTED_NOT_READ)
    unread = sorted(documented - code_variables - excused)
    assert not unread, (
        "Documented in .env.example but read by nothing. Remove the entry, or add it to "
        f"READ_BY_DEPENDENCY or INJECTED_NOT_READ with the reason: {unread}"
    )


def test_allow_lists_have_no_stale_entries(scan: tuple[set[str], set[str]]) -> None:
    code_variables, typescript_names = scan
    documented = read_inventory(ROOT_INVENTORY)
    web_documented = read_inventory(WEB_INVENTORY)

    assert not sorted(NOT_IN_INVENTORY - code_variables), (
        f"NOT_IN_INVENTORY names variables no code reads: {sorted(NOT_IN_INVENTORY - code_variables)}"
    )
    assert not sorted(NOT_IN_INVENTORY & documented), (
        "NOT_IN_INVENTORY names variables .env.example documents after all; drop the exception: "
        f"{sorted(NOT_IN_INVENTORY & documented)}"
    )
    for allow_list, label in (
        (READ_BY_DEPENDENCY, "READ_BY_DEPENDENCY"),
        (INJECTED_NOT_READ, "INJECTED_NOT_READ"),
    ):
        assert not sorted(set(allow_list) - documented), (
            f"{label} names variables .env.example no longer documents: "
            f"{sorted(set(allow_list) - documented)}"
        )
        assert not sorted(set(allow_list) & code_variables), (
            f"{label} names variables our own code reads directly; drop the exception: "
            f"{sorted(set(allow_list) & code_variables)}"
        )
    assert not sorted(set(WEB_READ_BY_DEPENDENCY) - web_documented), (
        "WEB_READ_BY_DEPENDENCY names variables apps/cna-web/.env.example no longer documents: "
        f"{sorted(set(WEB_READ_BY_DEPENDENCY) - web_documented)}"
    )
    assert not sorted(set(WEB_READ_BY_DEPENDENCY) & typescript_names), (
        "WEB_READ_BY_DEPENDENCY names variables the web app reads directly; drop the exception: "
        f"{sorted(set(WEB_READ_BY_DEPENDENCY) & typescript_names)}"
    )


def test_web_inventory_is_a_subset_of_the_root_inventory() -> None:
    missing = sorted(read_inventory(WEB_INVENTORY) - read_inventory(ROOT_INVENTORY))
    assert not missing, (
        "apps/cna-web/.env.example documents variables the root .env.example omits; the root file "
        f"is the authoritative inventory: {missing}"
    )


def test_web_inventory_documents_only_what_the_web_app_reads(
    scan: tuple[set[str], set[str]],
) -> None:
    _, typescript_names = scan
    allowed = set(READ_BY_DEPENDENCY) | set(INJECTED_NOT_READ) | set(WEB_READ_BY_DEPENDENCY)
    unread = sorted(read_inventory(WEB_INVENTORY) - typescript_names - allowed)
    assert not unread, (
        f"apps/cna-web/.env.example documents variables the web app does not read: {unread}"
    )


# --- the guard's own regression cases --------------------------------------

PY_FIXTURE = """
import os
from os import environ, getenv

NAME_CONST = "CNA_FIXTURE_CONST"


def _positive_int_env(name, default):
    return int(os.environ.get(name, default))


def _validate_startup_config(env):
    return env.get("CNA_FIXTURE_MAPPING"), env["CNA_FIXTURE_MAPPING_ITEM"]


def read():
    _validate_startup_config(os.environ)
    return (
        os.environ["CNA_FIXTURE_SUBSCRIPT"],
        os.environ.get("CNA_FIXTURE_GET"),
        os.environ.setdefault("CNA_FIXTURE_SETDEFAULT", ""),
        os.getenv("CNA_FIXTURE_GETENV"),
        getenv("CNA_FIXTURE_BARE_GETENV"),
        environ["CNA_FIXTURE_BARE_SUBSCRIPT"],
        os.environ.get(NAME_CONST),
        _positive_int_env("CNA_FIXTURE_WRAPPER", 1),
    )
"""

PY_FIXTURE_UNRESOLVABLE = """
import os


def read(key, sink):
    sink(os.environ)
    return os.environ.get(key), os.getenv(key="CNA_KEYWORD")
"""

TS_FIXTURE = """
const CONST_NAME = "CNA_FIXTURE_TS_CONST";
export const direct = process.env.CNA_FIXTURE_TS_DIRECT;
export const quoted = process.env["CNA_FIXTURE_TS_QUOTED"];
export const viaConst = process.env[CONST_NAME];
const { CNA_FIXTURE_TS_DESTRUCTURED, CNA_FIXTURE_TS_RENAMED: alias } = process.env;
"""

TS_FIXTURE_UNRESOLVABLE = """
export function read(key: string) {
  return process.env[key];
}
"""


def _fixture_root(tmp_path: Path, name: str, body: str) -> tuple[Path, ...]:
    root = tmp_path / "fixture"
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(body, encoding="utf-8")
    return (root,)


def test_the_scanners_catch_indirect_reads(tmp_path: Path) -> None:
    """Every read form the repository uses, or could grow, is seen — not silently skipped."""
    python_names, python_unresolved = scan_python(
        _fixture_root(tmp_path / "py", "module.py", PY_FIXTURE)
    )
    assert not python_unresolved
    assert python_names == {
        "CNA_FIXTURE_CONST",
        "CNA_FIXTURE_SUBSCRIPT",
        "CNA_FIXTURE_GET",
        "CNA_FIXTURE_SETDEFAULT",
        "CNA_FIXTURE_GETENV",
        "CNA_FIXTURE_BARE_GETENV",
        "CNA_FIXTURE_BARE_SUBSCRIPT",
        "CNA_FIXTURE_WRAPPER",
        "CNA_FIXTURE_MAPPING",
        "CNA_FIXTURE_MAPPING_ITEM",
    }

    typescript_names, typescript_unresolved = scan_typescript(
        _fixture_root(tmp_path / "ts", "module.ts", TS_FIXTURE)
    )
    assert not typescript_unresolved
    assert typescript_names == {
        "CNA_FIXTURE_TS_CONST",
        "CNA_FIXTURE_TS_DIRECT",
        "CNA_FIXTURE_TS_QUOTED",
        "CNA_FIXTURE_TS_DESTRUCTURED",
        "CNA_FIXTURE_TS_RENAMED",
    }


def test_the_scanners_report_what_they_cannot_resolve(tmp_path: Path) -> None:
    """An unresolvable read fails the guard; it is never dropped."""
    _, python_unresolved = scan_python(
        _fixture_root(tmp_path / "py", "module.py", PY_FIXTURE_UNRESOLVABLE)
    )
    assert len(python_unresolved) == 3, python_unresolved
    assert any("os.environ passed to sink()" in entry for entry in python_unresolved)
    assert any("no positional name argument" in entry for entry in python_unresolved)

    _, typescript_unresolved = scan_typescript(
        _fixture_root(tmp_path / "ts", "module.ts", TS_FIXTURE_UNRESOLVABLE)
    )
    assert len(typescript_unresolved) == 1, typescript_unresolved
    assert typescript_unresolved[0].endswith("module.ts: process.env[key]")


def test_test_files_are_not_scanned(tmp_path: Path) -> None:
    """A variable read only by a test never has to appear in the runtime inventory."""
    for name in ("module.test.ts", "module.spec.tsx"):
        names, _ = scan_typescript(
            _fixture_root(tmp_path / name, name, "process.env.CNA_ONLY_IN_A_TEST;")
        )
        assert names == set(), name
    names, _ = scan_python(
        _fixture_root(tmp_path / "py", "test_module.py", "import os\nos.environ['CNA_ONLY_TEST']\n")
    )
    assert names == set()
