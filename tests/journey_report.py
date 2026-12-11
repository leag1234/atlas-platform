"""Resolve the journey report path consistently across gates."""

import os
from pathlib import Path


def journey_report() -> Path:
    return Path(os.environ.get("ATLAS_JOURNEY_REPORT", "BRAIN/eval/journeys.json"))
