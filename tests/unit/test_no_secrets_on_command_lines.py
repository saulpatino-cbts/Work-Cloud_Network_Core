"""No credential is passed to a command as an argument, in any workflow (CORE #220).

``CLAUDE.md``: "Secrets travel as GitHub secrets -> OIDC / Key Vault / Secrets Manager ->
container secrets. Never on a command line, never in a ``workflow_dispatch`` input, never
committed." Nothing enforced the first clause, and ``370-registry-cleanup.yml`` broke it in
four places: the Docker Hub personal access token inside an inline ``curl -d "{…}"`` body,
and the short-lived Hub JWT in three ``-H "Authorization: Bearer ${TOKEN}"`` arguments.
``200-build-images.yml`` broke it once more, with the GitHub App installation token in the
``repository_dispatch`` call. (Issue #220 says five and four; ``grep -c 'H "Authorization'``
on the pre-change file says three. The counts here are the measured ones.)

WHAT THIS GUARD ENFORCES, and what it does not. It enforces that no ``run:`` body passes a
credential through one of the five shapes listed below. It is a static scanner, not a
proof: taint tracking does not cross a ``$(…)`` substitution or a called script, and a
command-line form nobody has written yet is not covered. Do not read a green run as "no
credential can reach argv"; read it as "none of these five shapes is present".

What the rule actually buys, stated precisely so nobody over-claims it: a value in ``argv``
sits in ``/proc/<pid>/cmdline``, which is world-readable on the runner image, for the whole
life of the process. It is therefore visible to every uid on the host and is what a ``ps``
snapshot, a process-auditing agent, a crash dump or a diagnostic collector captures. It is
**not** a defence against a hostile step in the same job: that step runs as the same uid and
can read the environment block just as easily. Log masking is irrelevant either way — the
exposure is the process table, not the log.

Scope: ``.github/workflows/*.y{a,}ml`` and ``.github/actions/**/action.y{a,}ml``, every
``run:`` body, this repository only. The guard is offline, standard library plus PyYAML,
and layout-insensitive (it parses the YAML rather than grepping the file), so reindenting
a step cannot silently disable it.

Five prohibitions and four pins:

* ``${{ secrets.* }}`` never appears inside a ``run:`` body — GitHub substitutes it
  textually into the script file before the shell starts, so the value is on disk and in
  ``argv`` the moment it is used as an argument.
* no ``Authorization`` / ``Proxy-Authorization`` header is passed as an inline ``-H`` value.
* no credential-bearing flag (``--password``, ``--registry-password``, ``--account-key``,
  ``--token``, ``--key``, …) carries a credential-shaped value. ``-u`` and ``-p`` count
  only on commands where they mean a credential.
* no inline ``curl`` request body (``-d`` and friends) interpolates a credential-shaped
  variable.
* no URL carries a credential in its userinfo.
* the fixed shapes in ``370`` and ``200`` are pinned positively, so a revert fails even if
  one of the prohibitions above were later weakened.

All three option spellings are understood — separated (``-H "x"``), attached (``-H"x"``)
and ``=`` (``--header="x"``) — and a shell variable assigned a credential is tainted, so
the indirection forms do not slip past. ``TestTheGuardItself`` runs every prohibition
against purpose-built bad and good fixtures, including eight bypasses an independent
review of the first version of this file produced. A guard that cannot fail is not a
guard, and this repository has had guards that passed vacuously.

``TestTheHereStringIsolatesEachCall`` adds the behavioural half: moving a header onto
stdin makes curl drain stdin, which would eat the input of the ``while read`` loop the
orphan-referrer DELETE runs in. That test executes the loop shape against a stand-in that
really reads stdin, and carries a negative control so it cannot pass for the wrong reason.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.unit.shell_support import assert_bash_available, needs_bash

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: A variable name that plausibly holds a credential. Deliberately narrow and explicit:
#: a broad `_KEY` match would fire on `IMAGE_KEY` and `CACHE_KEY`, which are not secrets,
#: and a guard that cries wolf gets exemptions bolted onto it until it means nothing.
CREDENTIAL_NAME_RE = re.compile(
    r"(?:TOKEN|SECRET|PASSWORD|PASSWD|APIKEY|API_KEY|PRIVATE_KEY|ACCOUNT_KEY"
    r"|CREDENTIAL|SIGNING_KEY|(?<![A-Z])PAT(?![A-Z]))",
    re.IGNORECASE,
)

#: `$NAME`, `${NAME}` or `${{ secrets.NAME }}`.
VARIABLE_REF_RE = re.compile(
    r"\$\{\{\s*secrets\.([A-Za-z_][\w]*)|\$\{([A-Za-z_][\w]*)|\$([A-Za-z_][\w]*)"
)

#: `${{ secrets.X }}` anywhere.
SECRETS_CONTEXT_RE = re.compile(r"\$\{\{\s*secrets\.[A-Za-z_][\w]*\s*\}\}")

#: The path inside ANY `${{ … }}` expression, not just `secrets.*` (CORE #225).
#: `VARIABLE_REF_RE` cannot see these: its `${NAME}` alternative needs a letter after
#: `${`, and `${{` gives it a brace. So every non-`secrets` context was invisible to all
#: four value rules, and the one that matters is live here —
#: `200-build-images.yml` holds `GH_TOKEN: ${{ steps.app-token.outputs.token }}`, the
#: GitHub App installation token that CORE #220 took off argv. Inlining that expression
#: instead of binding it to `env:` puts it straight back into the script file, and
#: before this it was a green build. `github.token` is caught for free: the path
#: contains `token`, so `CREDENTIAL_NAME_RE` matches it.
EXPRESSION_REF_RE = re.compile(r"\$\{\{\s*([A-Za-z_][\w.\-\[\]'\"]*)")

#: `${{ x }}` -> `${{x}}`. A GitHub expression may carry spaces, which splits the word
#: it sits in; `https://x-access-token:${{ github.token }}@host/r` is ONE argv element
#: but three shell-ish words, so the URL rule could not see the userinfo at all.
#: Collapsing the inner whitespace first keeps the URL whole without a real lexer.
EXPRESSION_SPACING_RE = re.compile(r"\$\{\{\s*([^}]*?)\s*\}\}")

#: Flags whose value is a credential by definition, whatever command they appear on.
CREDENTIAL_FLAGS = (
    "--password",
    "--registry-password",
    "--account-key",
    "--account-password",
    "--token",
    "--auth-token",
    "--api-key",
    "--apikey",
    "--secret",
    "--secrets",
    "--client-secret",
    "--key",
    "--user",
    # CORE #225. Each is a documented one-flag way to put a credential in argv on a
    # tool this repository actually runs, and each was uncovered:
    # curl's own single-flag replacement for `-H "Authorization: Bearer …"`,
    # <https://curl.se/docs/manpage.html>.
    "--oauth2-bearer",
    # `cosign sign --identity-token <string>`, sigstore/cosign doc/cosign_sign.md. The
    # plausible credential flag in a keyless pipeline, and the one 200 would reach for.
    "--identity-token",
    "--registry-token",
    "--proxy-user",
)

#: npm's config-as-argv spelling, e.g.
#: `npm publish "--//registry.npmjs.org/:_authToken=$NPM_TOKEN"`. Anchored to the `--`
#: argv form on purpose: the same `key=value` written into an `.npmrc` through a heredoc
#: is not an argument, and firing on it would be wolf-crying.
NPM_ARGV_CREDENTIAL_RE = re.compile(r"^--.*(?::_authToken|:_auth|:_password)=(?P<value>.+)$")

#: `-u` and `-p` are credential flags only on these commands. Unqualified they fire on
#: `mkdir -p "$SECRETS_DIR"`, `sort -u "$TOKEN_LIST"` and `date -u`, and a guard that
#: cries wolf gets exemptions bolted onto it until it means nothing — the same discipline
#: the name vocabulary above already applies.
SHORT_CREDENTIAL_FLAGS = ("-u", "-p")
#: `cosign` and `uv` are this repository's own tooling and both document `-u`/`-p` as
#: credential flags, so they belong on this list beside `docker`. cosign's own example is
#: `cosign login reg.example.com -u AzureDiamond -p hunter2`
#: (<https://github.com/sigstore/cosign/blob/main/doc/cosign_login.md>, read 2026-12-12),
#: and `uv publish` takes `-u, --username` / `-p, --password` (`uv publish --help`,
#: uv 0.12.0). 200-build-images.yml runs cosign on every published digest and the Python
#: images install with uv, so both are a live shape here rather than a hypothetical one.
SHORT_FLAG_COMMANDS = (
    "curl",
    "docker",
    "mysql",
    "psql",
    "mongosh",
    "redis-cli",
    "cosign",
    "uv",
)

#: `-t` is a credential on `uv publish` (`-t, --token <TOKEN>`) and nowhere else here, so
#: it is scoped rather than added to the list above: `-t` is `--tag` on `docker build`
#: (300-test-codebase.yml builds `-t cna:ci-test`) and `--timeout` on cosign. Scoping is
#: the same discipline `SHORT_FLAG_COMMANDS` already applies to `-u` and `-p`; an
#: unscoped `-t` would be the kind of wolf-crying that gets a guard exempted into
#: meaninglessness.
TOKEN_SHORT_FLAGS = ("-t",)
TOKEN_SHORT_FLAG_COMMANDS = ("uv",)

#: One shell word: unquoted characters and quoted segments, concatenated as the shell
#: concatenates them. A plain `\S+` would read `-H"Authorization:` as one unrecognised
#: word and miss the attached-option form entirely, which is a working curl invocation.
WORD_RE = re.compile(r"""(?:[^\s"']|"(?:\\.|[^"\\])*"|'[^']*')+""")

#: Userinfo in a URL: `https://x-access-token:$GH_TOKEN@host/…`.
URL_USERINFO_RE = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s\"']*:\$\{?\{?\s*[A-Za-z_]")

#: Flags that carry a request body. `@`-prefixed values read from a file or stdin.
DATA_FLAGS = ("--data-urlencode", "--data-binary", "--data-ascii", "--data-raw", "--data", "-d")

#: Accepted indirection forms — the value is never an argument.
STDIN_VALUE = "@-"
SAFE_FLAG_SUFFIXES = ("-stdin",)


def workflow_files() -> list[Path]:
    """Every workflow, plus any composite action's steps.

    Both suffixes and the composite-action tree are included because a guard whose value
    is exhaustiveness must not have a silent hole: a `.yaml` workflow, or a `run:` inside
    `.github/actions/*/action.yml`, executes exactly like the files that exist today.
    """
    roots = [WORKFLOW_DIR, REPO_ROOT / ".github" / "actions"]
    found: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for suffix in ("*.yml", "*.yaml"):
            found.extend(root.rglob(suffix))
    return sorted(set(found))


def strip_shell_comments(body: str) -> str:
    """Drop whole-line shell comments.

    Only whole-line comments: a trailing `# …` cannot be removed safely without a real
    lexer (`curl "https://host/#frag"`), and leaving them in can only make the guard
    stricter, never looser.
    """
    return "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))


def _steps_of(document: dict) -> list[tuple[str, list]]:
    """`(job name, steps)` for a workflow, or one entry for a composite action."""
    if isinstance(document.get("jobs"), dict):
        return [(name, (job or {}).get("steps") or []) for name, job in document["jobs"].items()]
    runs = document.get("runs")
    if isinstance(runs, dict) and isinstance(runs.get("steps"), list):
        return [("runs", runs["steps"])]
    return []


def run_bodies(path: Path) -> list[tuple[str, str]]:
    """`(step label, run body)` for every step in one workflow or composite action."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        return []
    found: list[tuple[str, str]] = []
    for group, steps in _steps_of(document):
        for index, step in enumerate(steps):
            body = (step or {}).get("run")
            if isinstance(body, str):
                label = f"{path.name}:{group}:{step.get('name') or f'step[{index}]'}"
                found.append((label, body))
    return found


def all_run_bodies() -> list[tuple[str, str]]:
    return [pair for path in workflow_files() for pair in run_bodies(path)]


# ---------------------------------------------------------------------------
# The prohibitions, each a pure function from a run body to located findings
# ---------------------------------------------------------------------------


def _tokenize(body: str) -> list[str]:
    """Split a run body into shell-ish words, keeping quotes attached.

    Not a shell parser — it does not need to be. It only has to keep a flag and the word
    after it together, which is all three argv rules inspect.

    Backslash escapes inside a double-quoted word are honoured, and that is load-bearing
    rather than tidiness: the exact shape CORE #220 removed was
    ``-d "{\\"identifier\\": …, \\"secret\\": \\"${DOCKERHUB_PERSONAL_TOKEN}\\"}"``. A naive
    ``"[^"]*"`` ends the token at the first ``\\"`` and the guard sees ``-d '{\\'`` — no
    credential, no finding. :func:`TestTheGuardItself.test_rejects_the_exact_shapes_this_change_removed`
    pins that this does not happen.
    """
    return WORD_RE.findall(body)


def _unquote(word: str) -> str:
    if len(word) >= 2 and word[0] == word[-1] and word[0] in "\"'":
        return word[1:-1]
    return word


def _short_option_cluster(word: str, flags: tuple[str, ...]) -> tuple[str, str] | None:
    """`(flag, attached value)` if `word` is a bundled short-option cluster (CORE #225).

    `curl -sH "Authorization: …"` and `curl -su "user:$TOKEN"` are working invocations —
    a bundled option that takes an argument takes the next word — and neither equals nor
    starts with the flag, so the pairing below could not see them. Collapsing `-s -H` to
    `-sH` is a one-character tidy-up that reverted the whole CORE #220 fix with a green
    build. Only all-letter clusters of three characters or more are considered, so the
    attached form (`-p$TOKEN`) stays with its own branch and `-u`/`-p` alone are
    unaffected.
    """
    if not re.fullmatch(r"-[A-Za-z]{2,}", word):
        return None
    for position, letter in enumerate(word[1:], start=1):
        if f"-{letter}" in flags:
            return f"-{letter}", word[position + 1 :]
    return None


def _flag_values(body: str, flags: tuple[str, ...]) -> list[tuple[str, str, str]]:
    """`(flag, raw value, printable)` for every argument given to one of `flags`.

    Handles the three spellings that are all valid and all reach `argv` identically:
    separated (``-H "x"``), attached (``-H"x"``, ``-px``) and the ``=`` form
    (``--header="x"``). All three were confirmed against curl 8.23.0 with
    ``--libcurl``; an independent review of an earlier version of this guard found the
    attached and ``=`` forms slipping through, because a naive whitespace split sees
    ``-H"Authorization:`` as one unrecognised word.

    A lone ``\\`` line-continuation token is skipped before pairing, because both
    ``370`` and ``200`` write their curl calls across continued lines and the pair
    would otherwise be ``("-H", "\\")``.
    """
    words = [w for w in _tokenize(strip_shell_comments(body)) if w != "\\"]
    found: list[tuple[str, str, str]] = []
    for index, word in enumerate(words):
        cluster = _short_option_cluster(word, flags)
        if cluster is not None:
            flag, attached = cluster
            value = attached or (words[index + 1] if index + 1 < len(words) else "")
            found.append((flag, _unquote(value), f"{flag} {value}".strip()))
            continue
        for flag in flags:
            value: str | None = None
            if word == flag:
                value = words[index + 1] if index + 1 < len(words) else ""
            elif word.startswith(f"{flag}=") and flag.startswith("--"):
                value = word[len(flag) + 1 :]
            elif len(flag) == 2 and word.startswith(flag) and len(word) > 2:
                value = word[2:]
            if value is None:
                continue
            found.append((flag, _unquote(value), f"{flag} {value}".strip()))
            break
    return found


def _command_words(body: str) -> set[str]:
    """Every command-looking word in the body, for gating the short flags.

    A leading path is stripped (CORE #225), so `/usr/local/bin/uv publish -t "$TOKEN"`
    and `./uv publish …` still gate the short flags on. A command held in a shell
    variable (`"$UV" publish …`) remains uncovered — the name is not in the text — and
    the gate is body-wide rather than command-position, so any body mentioning a gating
    command enables the short flags for every command in it. Both are recorded limits,
    not oversights: the first needs taint the scanner does not have, the second errs
    strict.
    """
    words = set()
    for word in _tokenize(strip_shell_comments(body)):
        name = _unquote(word).rsplit("/", 1)[-1]
        if re.fullmatch(r"[a-z][\w.-]*", name):
            words.add(name)
    return words


def find_secrets_context(body: str) -> list[str]:
    """`${{ secrets.X }}` inside a run body."""
    return [m.group(0) for m in SECRETS_CONTEXT_RE.finditer(strip_shell_comments(body))]


def _credential_variables(body: str) -> set[str]:
    """Shell variables assigned something credential-shaped, so later uses count too.

    ``AUTH="Authorization: Bearer ${TOKEN}"; curl -H "$AUTH" "$URL"`` is the most
    natural way a maintainer reintroduces this defect once the URL and headers get
    long, and without this pass neither the Authorization rule (no literal next to
    ``-H``) nor the name rule (``$AUTH`` is not credential-shaped) can see it.
    """
    tainted: set[str] = set()
    for _ in range(3):  # resolve a short chain of assignments; converges immediately
        before = len(tainted)
        for match in re.finditer(
            r"^\s*([A-Za-z_][\w]*)=(.*)$", strip_shell_comments(body), re.MULTILINE
        ):
            name, value = match.group(1), match.group(2)
            if CREDENTIAL_NAME_RE.search(name):
                tainted.add(name)
            elif re.search(r"(?i)(proxy-)?authorization\s*:", value):
                tainted.add(name)
            elif _references_credential(value, tainted):
                tainted.add(name)
        if len(tainted) == before:
            break
    return tainted


def find_authorization_header_arguments(body: str) -> list[str]:
    """An `Authorization:` header reaching argv, through `-H` or through any other word.

    The `-H` / `--header` pass is the original rule. The second pass (CORE #225) catches
    the same header smuggled through a flag this guard does not list, the live example
    being git's own mechanism:
    ``git -c http.extraHeader="Authorization: Basic $GH_TOKEN" push``, which is how
    `actions/checkout` injects auth and therefore the form a maintainer copies. A
    here-string (``<<<"Authorization: …"``) is the mandated SAFE form and is excluded by
    name, not by luck.
    """
    tainted = _credential_variables(body)
    findings = []
    for _flag, raw, printable in _flag_values(body, ("-H", "--header")):
        if raw == STDIN_VALUE or raw.startswith("@"):
            continue
        if re.match(r"(?i)\s*(proxy-)?authorization\s*:", raw) or _references_credential(
            raw, tainted
        ):
            findings.append(printable)
    for word in _tokenize(strip_shell_comments(body)):
        if word.startswith("<<"):
            continue
        raw = _unquote(word)
        if not re.search(r"(?i)(proxy-)?authorization\s*:", raw):
            continue
        if _references_credential(raw, tainted) and raw not in findings:
            findings.append(raw)
    return findings


def find_credential_flag_arguments(body: str) -> list[str]:
    """A credential-shaped value handed to a credential-bearing flag."""
    tainted = _credential_variables(body)
    flags = CREDENTIAL_FLAGS
    commands = _command_words(body)
    if commands & set(SHORT_FLAG_COMMANDS):
        flags = flags + SHORT_CREDENTIAL_FLAGS
    if commands & set(TOKEN_SHORT_FLAG_COMMANDS):
        flags = flags + TOKEN_SHORT_FLAGS
    findings = []
    for flag, raw, printable in _flag_values(body, flags):
        if any(flag.endswith(suffix) for suffix in SAFE_FLAG_SUFFIXES):
            continue
        if raw == STDIN_VALUE or raw.startswith("@"):
            continue
        if SECRETS_CONTEXT_RE.search(raw) or _references_credential(raw, tainted):
            findings.append(printable)
    # npm's config-as-argv spelling, which carries its credential inside the word rather
    # than after a flag, so the pairing above cannot see it (CORE #225).
    for word in _tokenize(strip_shell_comments(body)):
        match = NPM_ARGV_CREDENTIAL_RE.match(_unquote(word))
        if match and match.group("value").strip():
            findings.append(_unquote(word))
    return findings


def find_credential_request_bodies(body: str) -> list[str]:
    """An inline `curl` request body that interpolates a credential-shaped variable."""
    tainted = _credential_variables(body)
    findings = []
    for _flag, raw, printable in _flag_values(body, DATA_FLAGS):
        if raw == STDIN_VALUE or raw.startswith("@"):
            continue
        if SECRETS_CONTEXT_RE.search(raw) or _references_credential(raw, tainted):
            findings.append(printable)
    return findings


def _collapse_expressions(text: str) -> str:
    return EXPRESSION_SPACING_RE.sub(r"${{\1}}", text)


def find_credentials_in_urls(body: str) -> list[str]:
    """A credential in a URL's userinfo, e.g. `https://x-access-token:$GH_TOKEN@host/r`.

    The whole URL is one `argv` element, so this is the same exposure by another route.
    """
    tainted = _credential_variables(body)
    findings = []
    for word in _tokenize(_collapse_expressions(strip_shell_comments(body))):
        raw = _unquote(word)
        if URL_USERINFO_RE.search(raw) and (
            SECRETS_CONTEXT_RE.search(raw) or _references_credential(raw, tainted)
        ):
            findings.append(raw)
    return findings


def _references_credential(text: str, tainted: frozenset[str] | set[str] = frozenset()) -> bool:
    for match in VARIABLE_REF_RE.finditer(text):
        name = next(group for group in match.groups() if group)
        if CREDENTIAL_NAME_RE.search(name) or name in tainted:
            return True
    # Any `${{ … }}` expression, not only `secrets.*` (CORE #225).
    return any(
        CREDENTIAL_NAME_RE.search(match.group(1)) for match in EXPRESSION_REF_RE.finditer(text)
    )


PROHIBITIONS = {
    "a ${{ secrets.* }} interpolation inside a run body": find_secrets_context,
    "an Authorization header as an inline -H argument": find_authorization_header_arguments,
    "a credential-shaped value after a credential flag": find_credential_flag_arguments,
    "a credential-shaped variable inside an inline request body": find_credential_request_bodies,
    "a credential in a URL's userinfo": find_credentials_in_urls,
}


# ---------------------------------------------------------------------------
# The repository must obey every prohibition
# ---------------------------------------------------------------------------


class TestEveryWorkflow:
    def test_there_are_workflows_and_run_bodies_to_scan(self) -> None:
        """A scanner that scans nothing passes vacuously."""
        assert len(workflow_files()) >= 6, workflow_files()
        bodies = all_run_bodies()
        assert len(bodies) >= 20, len(bodies)
        scanned = {label.split(":", 1)[0] for label, _ in bodies}
        assert "370-registry-cleanup.yml" in scanned
        assert "200-build-images.yml" in scanned

    @pytest.mark.parametrize("label,body", all_run_bodies(), ids=[p[0] for p in all_run_bodies()])
    @pytest.mark.parametrize("description", list(PROHIBITIONS))
    def test_run_body_keeps_credentials_off_the_command_line(
        self, description: str, label: str, body: str
    ) -> None:
        findings = PROHIBITIONS[description](body)
        assert not findings, (
            f"{label} contains {description}: {findings}. "
            "Pass the value through stdin instead (`-H @-`, `-d @-`, `--password-stdin`) "
            "or an environment variable the tool documents. See CORE #220 and CLAUDE.md."
        )


# ---------------------------------------------------------------------------
# Positive pins: the fixed shapes must stay fixed
# ---------------------------------------------------------------------------


def _step_body(workflow: str, needle: str) -> str:
    for _label, body in run_bodies(WORKFLOW_DIR / workflow):
        if needle in body:
            return body
    raise AssertionError(f"no step in {workflow} contains {needle!r}")


class TestTheFixedShapesArePinned:
    def test_370_builds_the_auth_body_with_jq_reading_the_environment(self) -> None:
        body = _step_body("370-registry-cleanup.yml", "hub.docker.com/v2/auth/token")
        # jq reads `env.*`, so neither the username nor the PAT is a jq argument either —
        # `--arg secret "$TOKEN"` would have put the value straight back into argv.
        assert "env.DOCKERHUB_PERSONAL_TOKEN" in body
        assert "env.DOCKERHUB_PERSONAL_USERNAME" in body
        assert "--arg" not in body.split("auth/token")[0].rsplit("jq -nc", 1)[-1]
        assert "-d @-" in body

    def test_370_reads_every_bearer_header_from_stdin(self) -> None:
        body = _step_body("370-registry-cleanup.yml", "hub.docker.com/v2/auth/token")
        source = strip_shell_comments(body)
        # Three authenticated GET/DELETE calls take their header from stdin: the paged
        # listing in `fetch_all_tags`, the image-tag DELETE and the orphan-referrer
        # DELETE. (The auth POST is the fourth credential site and uses `-d @-`.)
        assert source.count("-H @-") == 3, source.count("-H @-")
        assert source.count('<<<"Authorization: Bearer ${TOKEN}"') == 3
        assert 'Bearer ${TOKEN}"' not in source.replace('<<<"Authorization: Bearer ${TOKEN}"', "")

    def test_370_keeps_the_response_code_split_byte_identical(self) -> None:
        """The existing guards depend on `-w "\\n%{http_code}"` + `sed '$d'` (issue step 3)."""
        body = _step_body("370-registry-cleanup.yml", "hub.docker.com/v2/auth/token")
        assert body.count(r'-w "\n%{http_code}"') == 2
        assert 'AUTH_STATUS=$(tail -n1 <<<"$AUTH_RESPONSE")' in body
        assert "AUTH_BODY=$(sed '$d' <<<\"$AUTH_RESPONSE\")" in body
        assert 'page_status=$(tail -n1 <<<"$page")' in body
        assert "page_body=$(sed '$d' <<<\"$page\")" in body

    def test_200_reads_the_dispatch_token_from_stdin(self) -> None:
        body = _step_body("200-build-images.yml", "/dispatches")
        source = strip_shell_comments(body)
        assert "-H @-" in source
        assert '<<<"Authorization: Bearer $GH_TOKEN"' in source


# ---------------------------------------------------------------------------
# The guard itself must be able to fail
# ---------------------------------------------------------------------------

BAD_SECRETS_CONTEXT = [
    'curl -H "Authorization: Bearer ${{ secrets.GH_TOKEN }}" "$URL"',
    'echo "${{ secrets.DOCKERHUB_PERSONAL_TOKEN }}" | docker login --password-stdin',
]

BAD_AUTHORIZATION_HEADERS = [
    'curl -s -H "Authorization: Bearer ${TOKEN}" "$URL"',
    "curl -s -H 'Authorization: Basic abc' \"$URL\"",
    'curl --header "authorization: Bearer $TOKEN" "$URL"',
    'curl -H "Proxy-Authorization: Bearer $TOKEN" "$URL"',
    # Found by an independent review of this guard. The first two are working curl
    # invocations (confirmed against curl 8.23.0 with --libcurl) that an earlier
    # version of this file did not see; the third is the shape a maintainer reaches
    # for once the header list gets long; the fourth is this repository's own house
    # style for continued lines.
    'curl -sS -H"Authorization: Bearer $TOKEN" "$URL"',
    'curl -sS --header="Authorization: Bearer $TOKEN" "$URL"',
    # CORE #225, from an adversarial review of the #220 version. Bundled short options
    # are a working curl invocation and `370`'s house style is `curl -s … -H @-`, so
    # collapsing `-s -H` to `-sH` is a one-character tidy-up that reverted the fix.
    'curl -sH "Authorization: Bearer ${TOKEN}" "$URL"',
    # git's own mechanism, and the form `actions/checkout` uses, so the one a
    # maintainer copies. The header never goes near `-H`.
    'git -c http.extraHeader="Authorization: Basic $GH_TOKEN" push origin main',
    'AUTH="Authorization: Bearer ${TOKEN}"\ncurl -H "$AUTH" "$URL"',
    'curl -sS -X DELETE \\\n  -H \\\n  "Authorization: Bearer ${TOKEN}" \\\n  "$URL"',
]

BAD_URL_CREDENTIALS = [
    "git clone https://x-access-token:$GH_TOKEN@github.com/owner/repo.git",
    "git clone https://x-access-token:${{ github.token }}@github.com/owner/repo.git",
    'curl "https://user:${DOCKERHUB_PERSONAL_TOKEN}@hub.docker.com/v2/"',
]

BAD_CREDENTIAL_FLAGS = [
    'docker login -u "$USER" -p "$DOCKERHUB_TOKEN" docker.io',
    'az containerapp job create --secrets "db-url=$DB_PASSWORD"',
    'az storage container create --account-key "$ACCOUNT_KEY"',
    'curl -u "user:$DOCKERHUB_PERSONAL_TOKEN" "$URL"',
    'gh auth login --token "$GH_TOKEN"',
    'something --client-secret "${{ secrets.AZURE_CLIENT_SECRET }}"',
    # Attached short option, also found by the independent review.
    "docker login -p$DOCKERHUB_TOKEN -u me docker.io",
    'cosign sign --key "$SIGNING_KEY" img@sha256:aa',
    # CORE #225, from an adversarial review of the #220 version. Every `${{ … }}`
    # expression except `secrets.*` was invisible to all four value rules, and
    # 200-build-images.yml holds `GH_TOKEN: ${{ steps.app-token.outputs.token }}` — the
    # GitHub App installation token #220 took off argv. Inlining it was a green build.
    'gh auth login --token "${{ steps.app-token.outputs.token }}"',
    'curl -su "user:$DOCKERHUB_PERSONAL_TOKEN" "$URL"',
    # curl's documented one-flag replacement for an Authorization header.
    'curl --oauth2-bearer "$GH_TOKEN" "$URL"',
    'cosign sign --identity-token "$OIDC_TOKEN" img@sha256:aa',
    'npm publish "--//registry.npmjs.org/:_authToken=$NPM_TOKEN"',
    # A command reached by path still gates the short flags (CORE #225).
    '/usr/local/bin/uv publish -t "$PYPI_TOKEN"',
    './uv publish -p "$PYPI_PASSWORD"',
    # This repository's own tooling, short-flag spellings (CORE #225). cosign's own
    # documented example is `cosign login reg.example.com -u AzureDiamond -p hunter2`,
    # and `uv publish` takes `-u`/`-p`/`-t`. Neither command was on SHORT_FLAG_COMMANDS
    # before #225, so every one of these passed.
    'cosign login docker.io -u "$DOCKERHUB_NAMESPACE" -p "$DOCKERHUB_PERSONAL_TOKEN"',
    'uv publish -u __token__ -p "$PYPI_PASSWORD"',
    'uv publish -t "$PYPI_TOKEN"',
    'uv publish --token "$PYPI_TOKEN"',
]

BAD_REQUEST_BODIES = [
    'curl -X POST -d "{\\"secret\\": \\"${DOCKERHUB_PERSONAL_TOKEN}\\"}" "$URL"',
    'curl --data "password=$DB_PASSWORD" "$URL"',
    'curl --data-raw "{\\"t\\":\\"$API_KEY\\"}" "$URL"',
]

GOOD_BODIES = [
    'curl -s -H @- "$URL" <<<"Authorization: Bearer ${TOKEN}"',
    "jq -nc '{secret: env.DOCKERHUB_PERSONAL_TOKEN}' | curl -X POST -d @- \"$URL\"",
    'echo "$DOCKERHUB_TOKEN" | docker login --username "$USER" --password-stdin',
    'curl -d "$PAYLOAD" -H "Accept: application/json" "$URL"',
    'curl -H "X-GitHub-Api-Version: 2022-11-28" "$URL"',
    'if [ -z "$SCOUT_PAT" ]; then echo "::error::missing"; exit 1; fi',
    'az containerapp job create --yaml "$MIGRATE_YAML"',
    'curl -d @/tmp/body.json "$URL"',
    '# curl -H "Authorization: Bearer $TOKEN" — only a comment, never executed',
    'curl -u "$USERNAME:$USER_EMAIL" "$URL"',
    # `-u` and `-p` must stay quiet away from the commands where they mean a
    # credential. An independent review produced all three from this repository's own
    # idioms; a guard that fires on these gets exemptions bolted onto it until it
    # means nothing.
    'mkdir -p "$SECRETS_DIR"',
    'sort -u "$TOKEN_LIST" > out',
    'cmp -u "$SECRETS_BASELINE" new',
    "date -u +%s",
    'echo "$DOCKERHUB_TOKEN" | docker login -u "$DOCKERHUB_USERNAME" --password-stdin',
    "git clone https://github.com/owner/repo.git",
    # `-t` is scoped to `uv` (CORE #225): on `docker build` it is `--tag`, and this is
    # the exact line 300-test-codebase.yml runs.
    'docker build --build-arg "PUBLISH_CACHE_BUST=$RUN" -t cna:ci-test .',
    "cosign verify --certificate-identity $ID --certificate-oidc-issuer $ISS img@sha256:aa",
    'echo "$PYPI_TOKEN" | uv publish --username __token__ --password-stdin',
    # The widened `${{ … }}` rule must stay quiet on the expressions this repository
    # really interpolates: none of them is a credential (CORE #225).
    'docker build --build-arg "PUBLISH_CACHE_BUST=${{ github.run_id }}" -t cna:ci .',
    'echo "ref=${{ github.ref }} sha=${{ github.sha }}"',
    'test -n "${{ vars.DOCKERHUB_NAMESPACE }}"',
    # Bundled clusters whose letters mean nothing credential-ish must stay quiet.
    'curl -sS "$URL" -o out.json',
    "grep -rn pipefail .github/workflows",
    # The npm rule is anchored to the argv form; an .npmrc heredoc is not an argument.
    "cat > .npmrc <<EOF\n//registry.npmjs.org/:_authToken=$NPM_TOKEN\nEOF",
]


class TestTheGuardItself:
    @pytest.mark.parametrize("body", BAD_SECRETS_CONTEXT)
    def test_rejects_a_secrets_context_in_a_run_body(self, body: str) -> None:
        assert find_secrets_context(body)

    @pytest.mark.parametrize("body", BAD_AUTHORIZATION_HEADERS)
    def test_rejects_an_inline_authorization_header(self, body: str) -> None:
        assert find_authorization_header_arguments(body)

    @pytest.mark.parametrize("body", BAD_CREDENTIAL_FLAGS)
    def test_rejects_a_credential_flag_value(self, body: str) -> None:
        assert find_credential_flag_arguments(body) or find_secrets_context(body)

    @pytest.mark.parametrize("body", BAD_REQUEST_BODIES)
    def test_rejects_an_inline_request_body_carrying_a_credential(self, body: str) -> None:
        assert find_credential_request_bodies(body)

    @pytest.mark.parametrize("body", BAD_URL_CREDENTIALS)
    def test_rejects_a_credential_in_a_url(self, body: str) -> None:
        assert find_credentials_in_urls(body)

    @pytest.mark.parametrize("body", GOOD_BODIES)
    def test_accepts_the_stdin_and_indirection_forms(self, body: str) -> None:
        for description, rule in PROHIBITIONS.items():
            assert not rule(body), f"{description} fired on an acceptable body: {body}"

    def test_rejects_the_exact_shapes_this_change_removed(self) -> None:
        """The five call sites named in CORE #220, as they stood before the fix."""
        before_auth = (
            'AUTH_RESPONSE=$(curl -s -w "\\n%{http_code}" -H "Content-Type: application/json" '
            '-X POST -d "{\\"identifier\\": \\"${DOCKERHUB_PERSONAL_USERNAME}\\", '
            '\\"secret\\": \\"${DOCKERHUB_PERSONAL_TOKEN}\\"}" https://hub.docker.com/v2/auth/token)'
        )
        before_listing = (
            'page=$(curl -s -w "\\n%{http_code}" -H "Authorization: Bearer ${TOKEN}" "$url")'
        )
        assert find_credential_request_bodies(before_auth)
        assert find_authorization_header_arguments(before_listing)

    def test_comment_stripping_does_not_hide_a_real_command(self) -> None:
        body = 'echo ok  # curl -H "Authorization: Bearer $TOKEN"\ncurl -H "Authorization: Bearer $TOKEN" "$URL"'
        # The trailing comment is deliberately NOT stripped (that would need a lexer),
        # so this body is rejected twice over rather than missed.
        assert len(find_authorization_header_arguments(body)) >= 1

    def test_the_variable_indirection_pass_converges(self) -> None:
        body = 'A="$DOCKERHUB_PERSONAL_TOKEN"\nB="$A"\ncurl -H "Authorization: Bearer $B" "$URL"'
        assert _credential_variables(body) >= {"A", "B"}

    def test_the_tokenizer_keeps_a_quoted_value_with_its_flag(self) -> None:
        assert _tokenize('curl -H "a b" x') == ["curl", "-H", '"a b"', "x"]
        assert _unquote('"a b"') == "a b"

    def test_a_safe_form_later_on_the_line_does_not_excuse_an_earlier_credential(
        self,
    ) -> None:
        """The fail-open the Azure appliance's original guard had (Azure #90).

        There the safe-value exemption was searched across the REST of the command
        rather than the flag's own value, so one `keyvaultref:` anywhere later excused
        every plaintext credential flag before it. This guard pairs each flag with its
        own next word (:func:`_flag_values`), so it is immune by construction — but
        "immune by construction" is an assertion about code that the next refactor can
        quietly falsify. These three shapes pin the behaviour itself, so a change back
        to a whole-remainder search fails here rather than in production.
        """
        both = 'docker login --password "$DOCKERHUB_TOKEN" --password-stdin docker.io'
        assert find_credential_flag_arguments(both), both

        later_stdin = 'curl -u "user:$DOCKERHUB_PERSONAL_TOKEN" -H @- "$URL" <<<"Accept: a"'
        assert find_credential_flag_arguments(later_stdin), later_stdin

        later_file = 'curl --data "password=$DB_PASSWORD" -d @/tmp/extra.json "$URL"'
        assert find_credential_request_bodies(later_file), later_file

    def test_an_uppercase_key_env_paste_is_a_finding(self) -> None:
        """Writing a secret into `$GITHUB_ENV` or a shell variable is still a paste.

        The value is substituted into the script file before the shell starts, which is
        exactly the exposure the first prohibition exists for, so it is caught whether or
        not it ever becomes an argument.
        """
        heredoc = (
            'cat >> "$GITHUB_ENV" <<EOF\n'
            "DOCKERHUB_PERSONAL_TOKEN=${{ secrets.DOCKERHUB_PERSONAL_TOKEN }}\n"
            "EOF"
        )
        assert find_secrets_context(heredoc), heredoc
        assert find_secrets_context('GH_TOKEN="${{ secrets.GH_APP_PRIVATE_KEY }}"')

    def test_the_short_flag_gate_still_needs_its_command(self) -> None:
        """Adding `cosign`/`uv` must not make `-u`/`-p`/`-t` fire everywhere."""
        assert not find_credential_flag_arguments('sort -u "$TOKEN_LIST" > out')
        assert not find_credential_flag_arguments('tar -t -f "$SECRET_ARCHIVE"')

    def test_a_non_secrets_expression_is_judged_by_its_path(self) -> None:
        """CORE #225: `${{ }}` is not only `secrets.*`, and the rule must stay narrow."""
        assert _references_credential("${{ steps.app-token.outputs.token }}")
        assert _references_credential("${{ github.token }}")
        assert not _references_credential("${{ github.run_id }}")
        assert not _references_credential("${{ vars.DOCKERHUB_NAMESPACE }}")
        assert not _references_credential("${{ hashFiles('pyproject.toml') }}")

    def test_a_bundled_cluster_is_expanded_to_the_flag_it_contains(self) -> None:
        assert _short_option_cluster("-sH", ("-H",)) == ("-H", "")
        assert _short_option_cluster("-su", ("-u", "-p")) == ("-u", "")
        assert _short_option_cluster("-sS", ("-u", "-p")) is None
        # The attached form keeps its own branch; a cluster must not swallow it.
        assert _short_option_cluster("-p$TOKEN", ("-p",)) is None


# ---------------------------------------------------------------------------
# The behavioural half: moving a header to stdin must not eat a loop's input
# ---------------------------------------------------------------------------


class TestTheHereStringIsolatesEachCall:
    """`-H @-` makes curl read ALL of stdin, which is the hazard the fix creates.

    `370`'s orphan-referrer DELETE lives inside `while read -r tag; … done < <(comm …)`.
    Without a per-call stdin redirection, curl would drain the whole `comm` output on the
    first iteration and the loop would delete exactly one tag — a silent, partial prune.
    The structural tests above can only count the here-strings; this one executes the
    shape against a stand-in that really does read stdin, which is what proves the
    isolation. (`tests/unit/test_registry_cleanup_orphans.py`'s fake curl never reads
    stdin, so it cannot see this class of bug.)

    Needs only bash — no `jq` — so it runs wherever a usable shell exists, and under CI
    `needs_bash` does not skip.
    """

    SCRIPT = """
    set -euo pipefail
    TOKEN="jwt-value"
    # A stand-in for curl that behaves as `-H @-` does: it drains stdin.
    fake_curl() { cat >/dev/null; echo "called"; }
    count=0
    while read -r tag; do
      [ -n "$tag" ] || continue
      count=$((count + 1))
      fake_curl %s >/dev/null
    done < <(printf 'tag-a\\ntag-b\\ntag-c\\n')
    echo "iterations=$count"
    """

    @needs_bash
    def test_the_loop_completes_every_iteration_with_the_here_string(self) -> None:
        bash = assert_bash_available()
        script = self.SCRIPT % '-H @- <<<"Authorization: Bearer ${TOKEN}"'
        result = subprocess.run(
            [bash, "-c", script], capture_output=True, text=True, timeout=60, check=False
        )
        assert result.returncode == 0, result.stderr
        assert "iterations=3" in result.stdout, result.stdout

    @needs_bash
    def test_without_the_here_string_the_loop_is_eaten(self) -> None:
        """The negative control. If this ever reports 3, the test above proves nothing."""
        bash = assert_bash_available()
        script = self.SCRIPT % "-H @-"
        result = subprocess.run(
            [bash, "-c", script], capture_output=True, text=True, timeout=60, check=False
        )
        assert result.returncode == 0, result.stderr
        assert "iterations=1" in result.stdout, result.stdout
