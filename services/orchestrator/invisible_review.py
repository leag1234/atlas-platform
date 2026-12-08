"""Presentation mode for review findings.

Invisible review keeps findings out of the person-visible answer. A check may
correct the answer through its bounded revision call, or leave it unchanged;
it never appends a service note or inserts a marker.
"""

import os
import logging

LOGGER = logging.getLogger(__name__)


def enabled() -> bool:
    from services.orchestrator.experiments import switch

    value = switch(
        "ATLAS_INVISIBLE_REVIEW",
        os.environ.get("ATLAS_INVISIBLE_REVIEW", "on").strip().lower(),
    )
    return value != "off"


def record(check: str, found: int, outcome: str) -> None:
    """Record a suppressed finding without recording any answer text."""
    if enabled() and found:
        LOGGER.warning(
            "invisible_review %s",
            {"check": check, "found": found, "outcome": outcome},
        )
