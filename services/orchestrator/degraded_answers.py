"""The degraded-answer switch shared by the orchestrator."""

import os


def degraded_answers_enabled() -> bool:
    return os.environ.get("ATLAS_DEGRADED_ANSWERS", "on").lower() != "off"
