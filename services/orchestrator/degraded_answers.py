"""The degraded-answer switch shared by the orchestrator."""

import os


def degraded_answers_enabled() -> bool:
    from services.orchestrator.experiments import switch

    value = switch(
        "ATLAS_DEGRADED_ANSWERS", os.environ.get("ATLAS_DEGRADED_ANSWERS", "on")
    )
    return value.lower() != "off"
