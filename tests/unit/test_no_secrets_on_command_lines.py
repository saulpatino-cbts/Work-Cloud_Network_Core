"""No credential reaches a command line in any workflow (CORE #220).

``CLAUDE.md``: "Secrets travel as GitHub secrets -> OIDC / Key Vault / Secrets Manager ->
container secrets. Never on a command line, never in a ``workflow_dispatch`` input, never
committed." Nothing enforced the first clause, and ``370-registry-cleanup.yml`` broke it in
five places: the Docker Hub personal access token inside an inline ``curl -d "{…}"`` body,
and the short-lived Hub JWT in four ``-H "Authorization: Bearer ${TOKEN}"`` arguments.
``200-build-images.yml`` broke it once more, with the GitHub App installation token in the
``repository_dispatch`` call.

What the rule actually buys, stated precisely so nobody over-claims it: a value in ``argv``
sits in ``/proc/<pid>/cmdline``, which is world-readable on the runner image, for the whole
life of the process. It is therefore visible to every uid on the host and is what a ``ps``
snapshot, a process-auditing agent, a crash dump or a diagnostic collector captures. It is
**not** a defence against a hostile step in the same job: that step runs as the same uid and
can read the environment block just as easily. Log masking is irrelevant either way — the
exposure is the process table, not the log.

Scope: every file in ``.github/workflows``, every ``run:`` body, this repository only. The
guard is offline, standard library plus PyYAML, and layout-insensitive (it parses the YAML
rather than grepping the file), so reindenting a step cannot silently disable it.

Four prohibitions and three pins:

* ``${{ secrets.* }}`` never appears inside a ``run:`` body — GitHub substitutes it
  textually into the script file before the shell starts, so the value is on disk and in
  ``argv`` the moment it is used as an argument.
* no ``Authorization`` / ``Proxy-Authorization`` header is passed as an inline ``-H`` value.
* no credential-bearing flag (``--password``, ``--registry-password``, ``--account-key``,
  ``--token``, ``-u``, …) carries a credential-shaped value.
* no inline ``curl`` request body (``-d`` and friends) interpolates a credential-shaped
  variable.
* the fixed shapes in ``370`` and ``200`` are pinned positively, so a revert fails even if
  one of the prohibitions above were later weakened.

``TestTheGuardItself`` runs every prohibition against purpose-built bad and good fixtures.
A guard that cannot fail is not a guard, and this repository has had guards that passed
vacuously.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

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

#: Flags whose value is a credential by definition. `-p`/`-u` are included because
#: `docker login -p "$TOKEN"` and `curl -u "user:$TOKEN"` are the classic forms.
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
    "--user",
    "-u",
    "-p",
)

#: Flags that carry a request body. `@`-prefixed values read from a file or stdin.
DATA_FLAGS = ("--data-urlencode", "--data-binary", "--data-ascii", "--data-raw", "--data", "-d")

#: Accepted indirection forms — the value is never an argument.
STDIN_VALUE = "@-"
SAFE_FLAG_SUFFIXES = ("-stdin",)


def workflow_files() -> list[Path]:
    return sorted(p for p in WORKFLOW_DIR.glob("*.yml"))


def strip_shell_comments(body: str) -> str:
    """Drop whole-line shell comments.

    Only whole-line comments: a trailing `# …` cannot be removed safely without a real
    lexer (`curl "https://host/#frag"`), and leaving them in can only make the guard
    stricter, never looser.
    """
    return "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))


def run_bodies(path: Path) -> list[tuple[str, str]]:
    """`(step label, run body)` for every step in one workflow."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    found: list[tuple[str, str]] = []
    for job_name, job in (document.get("jobs") or {}).items():
        for index, step in enumerate(job.get("steps") or []):
            body = step.get("run")
            if isinstance(body, str):
                label = f"{path.name}:{job_name}:{step.get('name') or f'step[{index}]'}"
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
    return re.findall(r"\"(?:\\.|[^\"\\])*\"|'[^']*'|\S+", body)


def _unquote(word: str) -> str:
    if len(word) >= 2 and word[0] == word[-1] and word[0] in "\"'":
        return word[1:-1]
    return word


def find_secrets_context(body: str) -> list[str]:
    """`${{ secrets.X }}` inside a run body."""
    return [m.group(0) for m in SECRETS_CONTEXT_RE.finditer(strip_shell_comments(body))]


def find_authorization_header_arguments(body: str) -> list[str]:
    """An `Authorization:` header passed as an inline `-H` / `--header` value."""
    findings = []
    words = _tokenize(strip_shell_comments(body))
    for flag, value in zip(words, words[1:], strict=False):
        if flag not in ("-H", "--header"):
            continue
        raw = _unquote(value)
        if raw == STDIN_VALUE or raw.startswith("@"):
            continue
        if re.match(r"(?i)\s*(proxy-)?authorization\s*:", raw):
            findings.append(f"{flag} {value}")
    return findings


def find_credential_flag_arguments(body: str) -> list[str]:
    """A credential-shaped value handed to a credential-bearing flag."""
    findings = []
    words = _tokenize(strip_shell_comments(body))
    for flag, value in zip(words, words[1:], strict=False):
        if flag not in CREDENTIAL_FLAGS:
            continue
        if any(flag.endswith(suffix) for suffix in SAFE_FLAG_SUFFIXES):
            continue
        raw = _unquote(value)
        if raw == STDIN_VALUE or raw.startswith("@"):
            continue
        if SECRETS_CONTEXT_RE.search(raw) or _references_credential(raw):
            findings.append(f"{flag} {value}")
    return findings


def find_credential_request_bodies(body: str) -> list[str]:
    """An inline `curl` request body that interpolates a credential-shaped variable."""
    findings = []
    words = _tokenize(strip_shell_comments(body))
    for flag, value in zip(words, words[1:], strict=False):
        if flag not in DATA_FLAGS:
            continue
        raw = _unquote(value)
        if raw == STDIN_VALUE or raw.startswith("@"):
            continue
        if SECRETS_CONTEXT_RE.search(raw) or _references_credential(raw):
            findings.append(f"{flag} {value}")
    return findings


def _references_credential(text: str) -> bool:
    for match in VARIABLE_REF_RE.finditer(text):
        name = next(group for group in match.groups() if group)
        if CREDENTIAL_NAME_RE.search(name):
            return True
    return False


PROHIBITIONS = {
    "a ${{ secrets.* }} interpolation inside a run body": find_secrets_context,
    "an Authorization header as an inline -H argument": find_authorization_header_arguments,
    "a credential-shaped value after a credential flag": find_credential_flag_arguments,
    "a credential-shaped variable inside an inline request body": find_credential_request_bodies,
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
        # Four authenticated calls: the paged listing, the image-tag DELETE and the
        # orphan-referrer DELETE each take their header from stdin.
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
]

BAD_CREDENTIAL_FLAGS = [
    'docker login -u "$USER" -p "$DOCKERHUB_TOKEN" docker.io',
    'az containerapp job create --secrets "db-url=$DB_PASSWORD"',
    'az storage container create --account-key "$ACCOUNT_KEY"',
    'curl -u "user:$DOCKERHUB_PERSONAL_TOKEN" "$URL"',
    'gh auth login --token "$GH_TOKEN"',
    'something --client-secret "${{ secrets.AZURE_CLIENT_SECRET }}"',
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

    def test_the_tokenizer_keeps_a_quoted_value_with_its_flag(self) -> None:
        assert _tokenize('curl -H "a b" x') == ["curl", "-H", '"a b"', "x"]
        assert _unquote('"a b"') == "a b"
