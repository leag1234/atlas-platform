"""The list of changes a workspace export gives, from the text of a diff: for the
tests that describe a turn's changes as one."""

from __future__ import annotations

import re
from typing import Any


def listed(patch: str) -> list[dict[str, Any]]:
    found = []
    for chunk in re.split(r"(?m)^(?=diff --git )", patch):
        match = re.match(r"diff --git a/(.+?) b/(.+)", chunk)
        if match is None:
            continue
        repository = "new file mode 160000" in chunk
        found.append(
            {
                "path": match.group(2) + ("/" if repository else ""),
                "status": "A" if "new file mode" in chunk else "M",
                "binary": "GIT binary patch" in chunk,
            }
        )
    return found
