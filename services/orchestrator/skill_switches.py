"""Per-skill experiment switches (layer_switch pattern).

Each built-in skill can be hidden behind an environment switch so the
supervisor can measure with and without it. The switch defaults to on;
the request header turns it off for measurement accounts only.
"""

from __future__ import annotations

import os
from typing import Any

GRAPHIC_SKILL = "graphic-exploration"
GRAPHIC_SWITCH = "ATLAS_SKILL_GRAPHIC"
# Header a measurement account sends to turn the skill off for its requests.
GRAPHIC_HEADER = "x-atlas-skill-graphic"


def graphic_enabled(request: Any = None) -> bool:
    """Whether the graphic-exploration skill is offered on this request.

    Default on. The header turns it off for measurement accounts only; an
    unset or unrecognized header value leaves the default.
    """
    if os.environ.get(GRAPHIC_SWITCH, "on") == "off":
        return False
    if request is not None:
        get = getattr(request, "headers", None)
        value = getattr(get, "get", None)
        if callable(value) and str(value(GRAPHIC_HEADER, "")).strip().lower() == "off":
            return False
    return True
