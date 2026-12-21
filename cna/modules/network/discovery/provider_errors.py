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

import re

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

_CATEGORY_ALTERNATION = "|".join(CATEGORY_PRECEDENCE)
#: A stored ``block_reason`` written by :func:`format_block_reason`: only the
#: leading category is trusted; whatever follows it is never re-used as text.
_BLOCK_REASON_CATEGORY_RE = re.compile(rf"^({_CATEGORY_ALTERNATION}): ")

#: Title of the finding ``apps/cna-api`` records for a blocked subscription.
BLOCKED_FINDING_TITLE_PREFIX = "Discovery blocked for subscription"
#: Where a blocked finding's description names its category: ``Reason category:
#: <category>.`` from current runs, ``Reason: <category>: …`` from earlier CORE
#: #312 runs. Anything else is free provider text from a run before CORE #312.
_BLOCKED_DESCRIPTION_CATEGORY_RE = re.compile(
    rf"Reason category: ({_CATEGORY_ALTERNATION})\.|Reason: ({_CATEGORY_ALTERNATION}): "
)
#: Prompt-safe description of a blocked finding; ``{reason}`` is the category
#: or :data:`BLOCKED_FINDING_UNKNOWN_REASON`, never stored text.
BLOCKED_FINDING_PROMPT_DESCRIPTION = (
    "Discovery was blocked for this subscription ({reason}). "
    "Network topology is unknown for this subscription."
)
BLOCKED_FINDING_UNKNOWN_REASON = "see the discovery logs"
#: Blocked-subscription finding text ``apps/cna-api`` writes (CORE #312).
#: ``{cause}`` comes from :data:`BLOCKED_FINDING_CAUSES`, keyed by the stored
#: reason's category; nothing is copied from the stored reason itself.
BLOCKED_FINDING_DESCRIPTION = (
    "Discovery could not read subscription {sub_id}. Reason category: {category}. "
    "{cause} Network topology is unknown for this subscription."
)
BLOCKED_FINDING_CAUSES: dict[str, str] = {
    AUTH_FAILED: "Azure rejected the discovery credential.",
    ACCESS_DENIED: "The discovery identity lacks permission to read the subscription.",
    THROTTLED: "Azure Resource Manager throttled discovery.",
    OTHER: "An unexpected Azure API error occurred; see the discovery logs.",
}
#: A reason with no category: missing, or free text from a run before CORE #312.
#: A run before CORE #312 filled ``{reason}`` with that raw text; since then it
#: is :data:`BLOCKED_FINDING_MISSING_REASON` or :data:`BLOCKED_FINDING_UNKNOWN_REASON`.
BLOCKED_FINDING_LEGACY_DESCRIPTION = (
    "The service principal lacks permissions to discover subscription {sub_id}. "
    "Reason: {reason}. Network topology is unknown for this subscription."
)
BLOCKED_FINDING_MISSING_REASON = "insufficient permissions"
#: What ``{sub_id}`` matches when a stored description is compared with the
#: templates above (the id is the subscription's own, not provider text).
_SUB_ID_FIELD = "{sub_id}"
_SUB_ID_PATTERN = r"[\w.-]+"


def _description_pattern(template: str, **fields: str) -> str:
    """``template`` filled with ``fields`` and escaped, its ``{sub_id}`` a pattern."""
    head, tail = template.split(_SUB_ID_FIELD)
    return re.escape(head) + _SUB_ID_PATTERN + re.escape(tail.format(**fields))


#: Exactly the descriptions ``apps/cna-api`` writes for a blocked subscription
#: since CORE #316: each template rebuilt from its fixed fields, so it is shown
#: as is. Anything else, including raw provider text a run before CORE #312
#: put after ``Reason:``, never matches (CORE #319).
_CURRENT_BLOCKED_DESCRIPTION_RE = re.compile(
    "|".join(
        [
            _description_pattern(BLOCKED_FINDING_DESCRIPTION, category=category, cause=cause)
            for category, cause in BLOCKED_FINDING_CAUSES.items()
        ]
        + [
            _description_pattern(BLOCKED_FINDING_LEGACY_DESCRIPTION, reason=reason)
            for reason in (BLOCKED_FINDING_MISSING_REASON, BLOCKED_FINDING_UNKNOWN_REASON)
        ]
    )
)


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


def block_reason_category(reason: object) -> str | None:
    """The leading category of a stored ``block_reason``; ``None`` for free text."""
    if not isinstance(reason, str):
        return None
    match = _BLOCK_REASON_CATEGORY_RE.match(reason)
    return match.group(1) if match else None


def prompt_safe_finding_description(title: object, description: object) -> str:
    """``description`` fit for an AI prompt.

    A blocked-subscription finding is rebuilt from fixed text and at most its
    category, so free provider text a pre-CORE #312 run copied into it never
    reaches the model. Every other description is returned unchanged.
    """
    text = "" if description is None else str(description)
    if not str(title or "").startswith(BLOCKED_FINDING_TITLE_PREFIX):
        return text
    match = _BLOCKED_DESCRIPTION_CATEGORY_RE.search(text)
    category = next((group for group in match.groups() if group), None) if match else None
    return BLOCKED_FINDING_PROMPT_DESCRIPTION.format(
        reason=category or BLOCKED_FINDING_UNKNOWN_REASON
    )


def display_safe_finding_description(title: object, description: object) -> str:
    """``description`` fit for a report, export or page (CORE #319).

    A blocked-subscription finding written since CORE #316 is fixed text and is
    shown unchanged. One stored by an earlier run can carry raw provider text
    (account and subscription ids, ARNs, request ids, resource paths), so it is
    rebuilt from fixed text and at most its category, as for a prompt. Every
    other finding's text is returned unchanged.
    """
    text = "" if description is None else str(description)
    if not str(title or "").startswith(BLOCKED_FINDING_TITLE_PREFIX):
        return text
    if _CURRENT_BLOCKED_DESCRIPTION_RE.fullmatch(text):
        return text
    return prompt_safe_finding_description(title, text)
