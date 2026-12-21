"""Finding text for report templates, with stored provider text redacted (CORE #319).

A blocked-subscription finding stored by a discovery run before CORE #312 can
carry raw AWS / Azure error text. Every template that renders a finding's
description or observed fact passes it through the :data:`FINDING_DISPLAY_FILTER`
filter, so the protection does not depend on where the finding came from.
"""

from __future__ import annotations

from jinja2 import Environment

from cna.modules.network.discovery.provider_errors import display_safe_finding_description

#: Jinja filter name: ``{{ text | finding_display(f.title) }}``.
FINDING_DISPLAY_FILTER = "finding_display"


def finding_display(text: object, title: object) -> str:
    """``text`` of the finding titled ``title``, fit for a report or export."""
    return display_safe_finding_description(title, text)


def register_finding_display(env: Environment) -> Environment:
    """Add :data:`FINDING_DISPLAY_FILTER` to ``env``; returns ``env``."""
    env.filters[FINDING_DISPLAY_FILTER] = finding_display
    return env
