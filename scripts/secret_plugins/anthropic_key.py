"""detect-secrets plugin: Anthropic API key shapes (board CORE #230).

Why this file exists at all: `detect-secrets` 1.5.0 ships an `OpenAIDetector`
but no Anthropic detector — `detect-secrets scan --list-all-plugins` on 1.5.0
lists 27 plugins and none of them matches `sk-ant-*`. Per `CLAUDE.md` the
admin-entered Anthropic and OpenAI keys are the *only* secrets this platform
accepts through its own UI, so the one key shape most likely to be pasted into
this repository by accident was the one shape the gate could not see. An
`sk-ant-…` string is not hex, so `HexHighEntropyString` never fires on it;
before this plugin, detection rested entirely on `KeywordDetector` happening to
find a keyword on the same line.

The patterns are the two gitleaks rules, transcribed:
`sk-ant-api03-[a-zA-Z0-9_\\-]{93}AA` and
`sk-ant-admin01-[a-zA-Z0-9_\\-]{93}AA`
— https://github.com/gitleaks/gitleaks/blob/master/cmd/generate/config/rules/anthropic.go
(read 2026-12-12). gitleaks wraps each one in `GenerateUniqueTokenRegex`, which
adds its own boundary handling; the bodies are reproduced here unwrapped, with
an explicit `(?![A-Za-z0-9_-])` trailing boundary so a longer random run cannot
be chopped down to a match.

`sk-ant-sid01-` (browser session keys) is deliberately **not** matched: gitleaks
does not define a rule for it, its length is not documented anywhere citable,
and a guessed quantifier is a rule that silently matches nothing. If a
session-key shape is ever needed, add it with a source.

Registered through `.secrets.baseline`'s `plugins_used` as
`{"name": "AnthropicKeyDetector", "path": "file://scripts/secret_plugins/anthropic_key.py"}`,
which is how `detect-secrets` 1.5.0 records a custom plugin, so the pre-commit
hook and `scripts/ci/scan_git_history_secrets.py` both pick it up from the one
baseline rather than from a second argument list that could drift.
"""

from __future__ import annotations

import re

from detect_secrets.plugins.base import RegexBasedDetector

# The label a finding is reported under. Held in a module constant because the
# attribute name is fixed by the plugin API and `secret_type = "<string>"` is
# itself read as a hardcoded credential — by ruff's S105 and by the
# KeywordDetector in this very plugin set. The name has to stay; the literal
# does not have to sit next to it, and reshaping the line beats suppressing the
# rule or recording a false positive in `.secrets.baseline`.
_FINDING_LABEL = "Anthropic API Key"


class AnthropicKeyDetector(RegexBasedDetector):
    """Scans for Anthropic API and Admin API keys."""

    secret_type = _FINDING_LABEL

    denylist = (
        re.compile(r"sk-ant-api03-[A-Za-z0-9_\-]{93}AA(?![A-Za-z0-9_\-])"),
        re.compile(r"sk-ant-admin01-[A-Za-z0-9_\-]{93}AA(?![A-Za-z0-9_\-])"),
    )
