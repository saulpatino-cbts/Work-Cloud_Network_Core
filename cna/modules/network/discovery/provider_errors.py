"""Fixed categories for cloud-provider errors recorded in discovery output.

Raw AWS / Azure error text (``Error.Message``, ``str(HttpResponseError)``) can
carry account and subscription ids, ARNs, resource ids, policy fragments and
request ids. It must never reach a stored or displayed field — a topology's
``block_reason`` or ``collection_error``, or the job progress log the web tier
shows. Those fields carry one of the categories below plus static remediation
text; the raw text goes to the server-side logger only (CORE #312, the rule
CORE #193 applied to assume-role refusals).

Each provider module classifies its own errors into these categories and owns
its remediation text; this module holds what the two share.
"""

from __future__ import annotations

#: The credential itself was rejected (Azure 401 / ClientAuthenticationError):
#: fix the credential, not a role assignment.
AUTH_FAILED = "auth_failed"
#: The provider refused the call (IAM / RBAC denial).
ACCESS_DENIED = "access_denied"
#: The AWS region is not enabled for the account.
OPT_IN_REQUIRED = "opt_in_required"
#: The provider throttled the calls past the retry budget.
THROTTLED = "throttled"
#: Anything else; the detail is in the server-side log.
OTHER = "other"

#: Most actionable first: when several collectors fail for different reasons,
#: the summary names the first category in this order that occurred.
CATEGORY_PRECEDENCE: tuple[str, ...] = (
    AUTH_FAILED,
    ACCESS_DENIED,
    OPT_IN_REQUIRED,
    THROTTLED,
    OTHER,
)

#: Line breaks in provider text, and the escapes that replace them in log lines.
_LOG_LINE_BREAK_ESCAPES: dict[str, str] = {"\r": "\\r", "\n": "\\n"}


def primary_category(categories: list[str]) -> str:
    """The most actionable of ``categories`` (``OTHER`` when none is known)."""
    for category in CATEGORY_PRECEDENCE:
        if category in categories:
            return category
    return OTHER


def log_safe(raw: object) -> str:
    """``raw`` as one log line: CR and LF escaped so provider text cannot forge entries."""
    text = str(raw)
    for line_break, escape in _LOG_LINE_BREAK_ESCAPES.items():
        text = text.replace(line_break, escape)
    return text


def format_block_reason(category: str, remediation: str) -> str:
    """The stored reason: a fixed category and static remediation, nothing else."""
    return f"{category}: {remediation}"
