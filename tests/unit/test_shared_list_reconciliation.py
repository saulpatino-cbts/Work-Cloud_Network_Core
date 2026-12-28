"""Every list that must agree in several places is reconciled with one source (CORE #247).

The Azure appliance found this shape in its own CI (AZURE #109): `300-validate.yml`
enumerated its Terraform roots while the toolchain-pin guard *discovered* them, two
authoritative lists of the same thing with nothing comparing them. The core has no
Terraform, but it has the class — `COSIGN_VERSION` is the documented instance, eight
files, where an appliance's pin sat a release behind while every guard stayed green.

The sweep CORE #247 asked for found five more, and this module closes them. Each test
takes **one** source of truth and measures every other spelling against it:

* the four image roles — `resolve_scan_targets.IMAGE_KEYS`, the module that already
  fails closed on an unexpected manifest key, and the only place the set is documented
  as the contract with the appliances (`CLAUDE.md` contract item 2);
* the guardrail scripts — the `scripts/validate_*.py` glob, i.e. the filesystem;
* the Dockerfiles — the `Dockerfile*` glob, likewise;
* the ruff version (CORE #254) — the ruff hook's `rev:` in `.pre-commit-config.yaml`,
  the only place it is declared now that `300-test-codebase` runs ruff *through*
  pre-commit instead of installing its own.

What each guard is worth, stated plainly: these are static reads of workflow text, so
they prove the files agree with one another. They do not prove a published image, a
registry listing or a Dependabot run behaves as the files say.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
BUILD_WORKFLOW = WORKFLOWS / "200-build-images.yml"
TEST_WORKFLOW = WORKFLOWS / "300-test-codebase.yml"
CLEANUP_WORKFLOW = WORKFLOWS / "370-registry-cleanup.yml"
SCRIPTS_DIR = REPO_ROOT / "scripts"
COMMITTED_MANIFEST = REPO_ROOT / ".deployment-catalog" / "latest-build.json"
PRE_COMMIT_CONFIG = REPO_ROOT / ".pre-commit-config.yaml"
PYPROJECT = REPO_ROOT / "pyproject.toml"

# The one source of truth for the role set. Loaded from the script rather than
# restated, so this module cannot become the next unreconciled copy.
_spec = importlib.util.spec_from_file_location(
    "resolve_scan_targets_for_reconciliation", SCRIPTS_DIR / "ci" / "resolve_scan_targets.py"
)
assert _spec and _spec.loader
resolve_scan_targets = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = resolve_scan_targets
_spec.loader.exec_module(resolve_scan_targets)

IMAGE_KEYS: tuple[str, ...] = resolve_scan_targets.IMAGE_KEYS

# Roles published before and retired since. They may never appear in the publish
# path, and once their tags have been deleted by hand they leave the cleanup
# workflow too (board CORE #177 removed `worker` from 370). A role is added here
# only when it is deliberately retired.
RETIRED_ROLES = frozenset({"worker"})

# `CLAUDE.md` contract item 2, written out: the manifest both appliances read.
# Catalog v1 (no `schema_version`) is what main carried before board CORE #354.
MANIFEST_V1_KEYS = frozenset({"sha_tag", "commit", "built_at", "run_id", "images", "digests"})
MANIFEST_TOP_LEVEL_KEYS = MANIFEST_V1_KEYS | {"schema_version", "registries", "evidence"}
CATALOG_SCHEMA = REPO_ROOT / ".deployment-catalog" / "latest-build.schema.json"


def tag_prefix(role: str) -> str:
    """The tag prefix `200-build-images` publishes a role under.

    The CLI image owns the bare tag (`cna:sha-<7>` / `cna:latest`); every other
    role is prefixed. This single definition is what the tests below measure the
    workflows' literal prefixes against.
    """
    return "" if role == "cli" else f"{role}-"


def workflow_document(path: Path) -> dict:
    # PyYAML reads the workflow key `on:` as the boolean True; `jobs` is normal.
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def step_script(path: Path, step_id: str) -> str:
    """The `run:` body of the one step with this id, in whichever job holds it."""
    document = workflow_document(path)
    matches = [
        step
        for job in document["jobs"].values()
        for step in job.get("steps", [])
        if step.get("id") == step_id
    ]
    assert len(matches) == 1, (
        f"expected exactly one step with id {step_id!r} in {path.name}, found {len(matches)}"
    )
    return matches[0]["run"]


def job_scripts(path: Path, job_id: str) -> list[str]:
    document = workflow_document(path)
    return [step["run"] for step in document["jobs"][job_id].get("steps", []) if "run" in step]


def manifest_heredoc(script: str) -> str:
    """The body of the `cat > …/latest-build.json <<EOF` heredoc, verbatim."""
    match = re.search(
        r"cat > \.deployment-catalog/latest-build\.json <<EOF\n(.*?)\n\s*EOF\b",
        script,
        re.DOTALL,
    )
    assert match, "the manifest step no longer writes the catalog with a `<<EOF` heredoc"
    return match.group(1)


def resolve_shell(text: str) -> str:
    """Replace every shell and workflow expansion with a placeholder string.

    Enough to make the heredoc parse as JSON so its *shape* can be asserted. The
    values are not the subject here; the key set is.
    """
    text = re.sub(r"\$\{\{[^}]*\}\}", "X", text)  # ${{ github.run_id }}
    text = re.sub(r"\$\([^)]*\)", "X", text)  # $(date -u …)
    text = re.sub(r"\$\{[A-Za-z_][^}]*\}", "X", text)  # ${IMAGE}, ${SHA_TAG}
    return text


# ── U1: the build manifest's schema, producer against consumers ───────────────
class TestTheBuildManifestSchema:
    """`CLAUDE.md` contract item 2. 200 writes it; 390 and 370 read it.

    Rename or drop a key in the heredoc and every static check stays green: the
    first symptom is `390-scan-images` failing, or 370 refusing to prune, *after*
    the images are published and the appliances have already polled the manifest.
    """

    @pytest.fixture
    def written(self) -> dict:
        return json.loads(resolve_shell(manifest_heredoc(step_script(BUILD_WORKFLOW, "manifest"))))

    def test_the_written_manifest_has_exactly_the_contracted_top_level_keys(
        self, written: dict
    ) -> None:
        assert set(written) == MANIFEST_TOP_LEVEL_KEYS

    def test_the_written_manifest_covers_every_image_role_and_no_other(self, written: dict) -> None:
        assert set(written["images"]) == set(IMAGE_KEYS), (
            "200 writes an `images{}` the scanner does not expect; a role published "
            "here but absent from resolve_scan_targets.IMAGE_KEYS is never scanned"
        )
        assert set(written["digests"]) == set(IMAGE_KEYS), (
            "200 writes a `digests{}` the scanner does not expect; `digests{}` is the "
            "authoritative pull for both appliances and the input 390 re-verifies"
        )

    def test_the_committed_manifest_matches_the_same_schema(self) -> None:
        committed = json.loads(COMMITTED_MANIFEST.read_text(encoding="utf-8"))
        # The first main publish after CORE #354 rewrites v1 as v2.
        assert set(committed) in (MANIFEST_V1_KEYS, MANIFEST_TOP_LEVEL_KEYS)
        # A placeholder manifest before the first publish carries no digests; a
        # real one carries every role. Both are legal, nothing else is.
        for section in ("images", "digests"):
            keys = set(committed.get(section, {}))
            assert keys in (set(), set(IMAGE_KEYS)), (
                f"the committed manifest's `{section}` is neither empty nor the "
                f"full role set: {sorted(keys)}"
            )

    def test_the_written_manifest_is_the_v2_the_schema_describes(self, written: dict) -> None:
        schema = json.loads(CATALOG_SCHEMA.read_text(encoding="utf-8"))
        props = schema["properties"]
        assert set(schema["required"]) == MANIFEST_TOP_LEVEL_KEYS == set(props)
        assert written["schema_version"] == props["schema_version"]["const"]
        for section in ("images", "digests"):
            assert set(props[section]["required"]) == set(props[section]["properties"])
            assert set(props[section]["required"]) == set(IMAGE_KEYS)
        evidence = props["evidence"]["properties"]
        assert written["evidence"] == {key: spec["const"] for key, spec in evidence.items()}
        # Docker Hub is the only registry 200 can vouch for; a vendor registry is
        # listed by the mirror that copied and re-read its digests, never here.
        assert set(written["registries"]) == set(props["registries"]["required"]) == {"dockerhub"}

    @staticmethod
    def _validator():
        from jsonschema import Draft202012Validator

        schema = json.loads(CATALOG_SCHEMA.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        return Draft202012Validator(schema)

    @staticmethod
    def _representative(_written: dict) -> dict:
        """The emitted heredoc with the shell's runtime values filled in."""
        text = manifest_heredoc(step_script(BUILD_WORKFLOW, "manifest"))
        digest = "sha256:" + "a" * 64
        for name, value in {
            "${IMAGE}": "docker.io/synthetic/cna",
            "${SHA_TAG}": "sha-0123abc",
            "${RUN_SHA}": "0123abc" + "0" * 33,
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)": "2026-12-26T12:00:00Z",
            "${{ github.run_id }}": "123456789",
            "${DIGEST_CLI}": digest,
            "${DIGEST_API}": digest,
            "${DIGEST_WEB}": digest,
            "${DIGEST_MIGRATOR}": digest,
        }.items():
            text = text.replace(name, value)
        assert "$" not in text, "the heredoc gained an expansion this test does not fill"
        return json.loads(text)

    def test_the_emitted_manifest_validates_against_the_schema(self, written: dict) -> None:
        document = self._representative(written)
        errors = [e.message for e in self._validator().iter_errors(document)]
        assert errors == []

    @pytest.mark.parametrize(
        ("mutate", "why"),
        [
            (lambda m: m["images"].__setitem__("web", m["images"]["api"]), "another role's tag"),
            (lambda m: m["images"].__setitem__("api", m["images"]["cli"]), "the CLI's tag"),
            (lambda m: m["digests"].pop("migrator"), "a missing role"),
            (lambda m: m["digests"].__setitem__("extra", m["digests"]["cli"]), "an extra role"),
            (lambda m: m["digests"].__setitem__("cli", m["images"]["cli"]), "a tag as a digest"),
            (lambda m: m["evidence"].pop("signature_storage"), "no signature storage"),
            (lambda m: m["registries"].__setitem__("acr", "Bad.azurecr.io/cna"), "a bad ACR"),
        ],
        ids=lambda v: v if isinstance(v, str) else "",
    )
    def test_the_schema_refuses(self, written: dict, mutate, why) -> None:
        document = self._representative(written)
        mutate(document)
        assert list(self._validator().iter_errors(document)), why

    @pytest.mark.parametrize(
        "acr",
        ["contosoregistry.azurecr.io/cna", "contosoregistry-abc123.azurecr.io/cna"],
        ids=["plain", "dnl-protected"],
    )
    def test_the_schema_accepts_vendor_registries(self, written: dict, acr: str) -> None:
        document = self._representative(written)
        document["registries"]["acr"] = acr
        document["registries"]["ecr"] = "123456789012.dkr.ecr.us-east-1.amazonaws.com/cna"
        assert [e.message for e in self._validator().iter_errors(document)] == []

    def test_each_role_is_written_under_its_own_tag_prefix(self) -> None:
        heredoc = manifest_heredoc(step_script(BUILD_WORKFLOW, "manifest"))
        for role in IMAGE_KEYS:
            expected = rf'"{role}":\s*"\$\{{IMAGE\}}:{tag_prefix(role)}\$\{{SHA_TAG\}}"'
            assert re.search(expected, heredoc), (
                f"the manifest's `images.{role}` is not written as "
                f"`${{IMAGE}}:{tag_prefix(role)}${{SHA_TAG}}`; the tag half of every "
                "deployment reference the appliances build comes from this line"
            )


# ── U7: the tag-class regexes against the prefixes that produce the tags ──────
class TestTheTagClassRegexesCoverEveryRole:
    """The `tag-images` step sorts generated tags into immutable and floating.

    Both regexes spell the non-CLI prefixes out by hand. A fifth role, or a
    changed prefix, passes every other test and then strands a publish: the
    digests are pushed and signed, and the job fails on "Expected one immutable
    tag" before any tag is applied.
    """

    @pytest.fixture
    def script(self) -> str:
        return step_script(BUILD_WORKFLOW, "tag")

    @pytest.mark.parametrize("suffix", ["sha-[0-9a-f]{7}", "latest"])
    def test_the_alternation_lists_exactly_the_prefixed_roles(
        self, script: str, suffix: str
    ) -> None:
        match = re.search(rf'test\(":\(([^)]*)\)\?{re.escape(suffix)}\$"\)', script)
        assert match, f"no tag-class test for {suffix!r} was found in the tag step"
        alternation = set(match.group(1).split("|"))
        expected = {tag_prefix(role) for role in IMAGE_KEYS if tag_prefix(role)}
        assert alternation == expected, (
            f"the {suffix!r} tag class matches prefixes {sorted(alternation)} but the "
            f"published roles use {sorted(expected)}"
        )

    def test_the_components_list_is_the_role_set(self, script: str) -> None:
        declared = re.search(r'COMPONENTS="([^"]+)"', script)
        assert declared, "COMPONENTS is not declared as a literal list in the tag step"
        assert tuple(declared.group(1).split()) == IMAGE_KEYS


# ── U2: the cleanup workflow's role map ───────────────────────────────────────
class TestTheRegistryCleanupKnowsEveryRole:
    """370 prunes `<role>-sha-*` tags and protects `<role>-latest`.

    Both lists are literal. Add a fifth role to the publish path and 370 silently
    never prunes its SHA tags — unbounded registry growth — and never protects its
    floating tag, so the cleanup can delete the tag a rollback would reach for.
    """

    @pytest.fixture
    def script(self) -> str:
        document = workflow_document(CLEANUP_WORKFLOW)
        bodies = [
            step["run"]
            for job in document["jobs"].values()
            for step in job.get("steps", [])
            if "run" in step and "COMPONENT_PATTERNS" in step["run"]
        ]
        assert len(bodies) == 1, "expected exactly one step to declare COMPONENT_PATTERNS"
        return bodies[0]

    @pytest.fixture
    def patterns(self, script: str) -> dict[str, str]:
        block = re.search(r"declare -A COMPONENT_PATTERNS=\((.*?)\n\s*\)", script, re.DOTALL)
        assert block, "COMPONENT_PATTERNS is no longer a `declare -A` block"
        return dict(re.findall(r'\["([^"]+)"\]="([^"]+)"', block.group(1)))

    def test_every_live_role_has_a_prune_pattern(self, patterns: dict[str, str]) -> None:
        missing = sorted(set(IMAGE_KEYS) - set(patterns))
        assert not missing, (
            f"370 has no prune pattern for published role(s) {missing}; their "
            "`*-sha-*` tags accumulate in Docker Hub forever"
        )

    def test_no_pattern_names_a_role_that_is_not_published(self, patterns: dict[str, str]) -> None:
        unknown = sorted(set(patterns) - set(IMAGE_KEYS))
        assert not unknown, f"370 prunes role(s) {unknown} that the publish path does not produce"

    @pytest.mark.parametrize("role", sorted(RETIRED_ROLES))
    def test_no_retired_role_is_pruned_or_protected(self, script: str, role: str) -> None:
        # CORE #177: a retired role's tags are deleted by a human on Docker Hub;
        # 370 neither ages them out nor protects a floating tag that no longer exists.
        assert f"{tag_prefix(role)}sha-" not in script
        declared = re.search(r'PROTECTED_RAW="([^"]+)"', script)
        assert declared, "PROTECTED_RAW is not declared as a literal list"
        assert f"{tag_prefix(role)}latest" not in declared.group(1).split()

    @pytest.mark.parametrize("role", IMAGE_KEYS)
    def test_each_live_pattern_matches_the_prefix_that_role_is_published_under(
        self, patterns: dict[str, str], role: str
    ) -> None:
        assert patterns[role] == f"^{tag_prefix(role)}sha-[0-9a-f]+$"

    @pytest.mark.parametrize("role", IMAGE_KEYS)
    def test_each_live_floating_tag_is_protected(self, script: str, role: str) -> None:
        declared = re.search(r'PROTECTED_RAW="([^"]+)"', script)
        assert declared, "PROTECTED_RAW is not declared as a literal list"
        protected = set(declared.group(1).split())
        assert f"{tag_prefix(role)}latest" in protected, (
            f"370 does not protect `{tag_prefix(role)}latest`; the cleanup can delete "
            "the floating tag of a live role"
        )


# ── U5: the guardrail scripts, discovered rather than enumerated ──────────────
GUARDRAIL_SCRIPTS = tuple(sorted(p.name for p in SCRIPTS_DIR.glob("validate_*.py")))


def test_the_repository_still_has_guardrail_scripts_to_reconcile() -> None:
    # A glob that silently matched nothing would make both tests below vacuous.
    assert GUARDRAIL_SCRIPTS


@pytest.mark.parametrize("script_name", GUARDRAIL_SCRIPTS)
def test_every_guardrail_script_runs_as_a_pre_commit_hook(script_name: str) -> None:
    config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    entries = {
        hook["entry"]
        for repo in config["repos"]
        if repo["repo"] == "local"
        for hook in repo["hooks"]
    }
    assert f"python scripts/{script_name}" in entries, (
        f"scripts/{script_name} exists but no local pre-commit hook runs it; a guard "
        "nothing invokes is not a guard"
    )


@pytest.mark.parametrize("script_name", GUARDRAIL_SCRIPTS)
def test_every_guardrail_script_runs_in_the_repository_guardrails_job(script_name: str) -> None:
    # CI uses `python3`; the hook uses the project environment's `python`.
    body = "\n".join(job_scripts(TEST_WORKFLOW, "repository-guardrails"))
    assert f"python3 scripts/{script_name}" in body, (
        f"scripts/{script_name} exists but 300-test-codebase's repository-guardrails "
        "job never runs it; pre-commit alone is not a gate"
    )


# ── U6: the Dockerfiles, discovered rather than enumerated ────────────────────
def discovered_dockerfiles() -> tuple[Path, ...]:
    return tuple(
        sorted(
            path
            for path in REPO_ROOT.rglob("Dockerfile*")
            if path.is_file()
            and not any(part in {".git", "node_modules", ".venv", "venv"} for part in path.parts)
        )
    )


def test_the_python_dockerfile_list_in_300_is_the_set_on_disk() -> None:
    """300 derives the shared interpreter and uv pins from a hand-written list.

    A third Python image added without touching that array escapes the
    shared-base rule, the interpreter check and the `uv==` check at once, and
    nothing fails.
    """
    on_disk = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in discovered_dockerfiles()
        if re.search(r"^FROM python:", path.read_text(encoding="utf-8"), re.MULTILINE)
    }
    body = "\n".join(job_scripts(TEST_WORKFLOW, "lockfile"))
    declared = re.search(r"FILES=\(([^)]*)\)", body)
    assert declared, "300 no longer declares a `FILES=(…)` list of Python Dockerfiles"
    assert set(declared.group(1).split()) == on_disk


def test_dependabot_watches_the_directory_of_every_dockerfile() -> None:
    config = yaml.safe_load((REPO_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    docker = [u for u in config["updates"] if u["package-ecosystem"] == "docker"]
    assert len(docker) == 1, "expected exactly one docker update entry in dependabot.yml"
    watched = set(docker[0]["directories"])
    for path in discovered_dockerfiles():
        directory = path.parent.relative_to(REPO_ROOT).as_posix()
        directory = "/" if directory == "." else f"/{directory}"
        assert directory in watched, (
            f"{path.relative_to(REPO_ROOT).as_posix()} sits in {directory}, which "
            "Dependabot's docker updater does not scan; its pinned base digest "
            "would go stale unnoticed"
        )


# ── U8: the ruff version, declared once in the hook's `rev:` (CORE #254) ──────
RUFF_HOOK_REPO = "https://github.com/astral-sh/ruff-pre-commit"

# A pinned or floored ruff, in any of the spellings a dependency or an install
# command uses: `ruff>=0.17.6`, `"ruff==0.17.6"`, `ruff<0.18`. The `rev:` of the
# hook repository is read separately, below, because it carries no package name.
RUFF_VERSION_SPECIFIER = re.compile(r"""ruff["']?\s*(?:[=<>!~]=|[<>])\s*v?(\d+(?:\.\d+)+)""")

# Where a ruff version may legitimately appear. `pyproject.toml` mirrors the
# hook's `rev:` so a contributor's own `ruff check .` is the same binary; the
# test below asserts the two agree. Anything else that pins ruff is the third
# declaration this guard exists to prevent.
RUFF_SPECIFIER_HOMES = frozenset({"pyproject.toml"})

# Files the scan reads: the ones where installing or constraining a tool has an
# effect. Vendored agent configuration is not project source (`CLAUDE.md`), and
# `tests/` installs nothing — a pin there would not reach CI or a contributor.
SCANNED_SUFFIXES = frozenset({".yml", ".yaml", ".toml", ".cfg", ".txt", ".sh", ".py"})
SCAN_EXCLUDED_PREFIXES = (".claude/", ".agents/", ".codex/", ".kiro/", "tests/")


def tracked_files() -> tuple[str, ...]:
    """Every tracked path, from git — the filesystem as the source, as above."""
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return tuple(part for part in out.split("\0") if part)


def scanned_files() -> tuple[str, ...]:
    return tuple(
        path
        for path in tracked_files()
        if (Path(path).suffix in SCANNED_SUFFIXES or Path(path).name.startswith("Dockerfile"))
        and not path.startswith(SCAN_EXCLUDED_PREFIXES)
    )


def uncommented(text: str) -> str:
    """Drop whole-line `#` comments, so prose *about* the old pins is not a pin."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def ruff_hook_rev() -> str:
    """The one declaration of the ruff version, without its leading `v`."""
    config = yaml.safe_load(PRE_COMMIT_CONFIG.read_text(encoding="utf-8"))
    revs = [repo["rev"] for repo in config["repos"] if repo["repo"] == RUFF_HOOK_REPO]
    assert len(revs) == 1, f"expected exactly one {RUFF_HOOK_REPO} entry, found {len(revs)}"
    assert revs[0].startswith("v"), f"the ruff hook rev {revs[0]!r} is not a `v`-prefixed release"
    return revs[0][1:]


def ruff_hook_ids() -> set[str]:
    config = yaml.safe_load(PRE_COMMIT_CONFIG.read_text(encoding="utf-8"))
    return {
        hook["id"]
        for repo in config["repos"]
        if repo["repo"] == RUFF_HOOK_REPO
        for hook in repo["hooks"]
    }


class TestTheRuffVersionIsDeclaredOnce:
    """CORE #254. Three declarations, two of them floors, already disagreeing.

    `300-test-codebase` ran `pip install "ruff>=0.15.10"` and then the gating
    `ruff format --check .`, so it formatted against whatever ruff released that
    morning while the hook ran exactly 0.15.10 and `pyproject.toml` floored at
    0.17.6. A formatting change in any ruff release failed a build for code
    nobody touched, detached from the commit that caused it, while the local
    hook kept calling the tree clean.

    The lint job now runs the hooks through pre-commit, so the hook's `rev:` is
    the version and the gate is the same invocation a contributor runs. These
    are static reads of file text: they prove the declarations agree, not that a
    CI run installed what they say.
    """

    def test_the_scan_reads_something(self) -> None:
        # A glob or an exclusion that silently matched nothing would make the
        # third-declaration test below pass by reading no files at all.
        files = scanned_files()
        assert len(files) > 20, f"the ruff-pin scan selected only {len(files)} files"
        assert "pyproject.toml" in files
        assert ".github/workflows/300-test-codebase.yml" in files

    def test_the_dev_group_pins_exactly_the_hook_rev(self) -> None:
        declared = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        dev = declared["project"]["optional-dependencies"]["dev"]
        pins = [entry for entry in dev if entry.replace(" ", "").startswith("ruff")]
        assert pins == [f"ruff=={ruff_hook_rev()}"], (
            f"pyproject.toml's dev group declares {pins}; it must pin exactly the "
            f"ruff hook's rev (v{ruff_hook_rev()}), or a contributor's `ruff check .` "
            "and the CI gate are different binaries again"
        )

    def test_no_other_file_declares_a_ruff_version(self) -> None:
        found = {
            path: sorted(set(RUFF_VERSION_SPECIFIER.findall(uncommented(body))))
            for path in scanned_files()
            if (body := (REPO_ROOT / path).read_text(encoding="utf-8", errors="replace"))
            and RUFF_VERSION_SPECIFIER.search(uncommented(body))
        }
        unexpected = {
            path: versions for path, versions in found.items() if path not in RUFF_SPECIFIER_HOMES
        }
        assert not unexpected, (
            f"a second declaration of the ruff version appeared in {sorted(unexpected)}; "
            "the version belongs in `.pre-commit-config.yaml`'s ruff `rev:` alone, "
            "mirrored only by pyproject.toml's dev-group pin"
        )
        assert set(found) == RUFF_SPECIFIER_HOMES, (
            "pyproject.toml no longer declares a ruff version; the dev-group pin is "
            "what keeps a contributor's ruff equal to the hook's"
        )
        for versions in found.values():
            assert versions == [ruff_hook_rev()], (
                f"a ruff version {versions} disagrees with the hook's rev ({ruff_hook_rev()})"
            )

    def test_the_lint_job_runs_both_ruff_hooks_through_pre_commit(self) -> None:
        body = "\n".join(job_scripts(TEST_WORKFLOW, "lint"))
        for hook_id in ("ruff", "ruff-format"):
            assert hook_id in ruff_hook_ids(), (
                f"`.pre-commit-config.yaml` has no `{hook_id}` hook for CI to run"
            )
            assert re.search(rf"pre-commit run {re.escape(hook_id)}\b", body), (
                f"300-test-codebase's lint job does not run `pre-commit run {hook_id}`; "
                "running ruff any other way reintroduces a second version pin"
            )
        assert "ruff-format" in ruff_hook_ids(), (
            "the `ruff-format` hook was removed; `ruff format` must keep gating "
            "(CORE #254), and running it outside pre-commit re-splits the pin"
        )
