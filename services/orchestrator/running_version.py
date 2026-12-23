"""The version of Atlas this instance runs, for the account menu (owner 2026-12-23).

Automated testers read in the interface which build they are testing. The
product version comes from static/atlas-version.json; the build is the release
tag the deployment checked out (stable-YYYYMMDD-NNN), else the short commit.
"""

from __future__ import annotations

import functools
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _git(*args: str) -> str:
    try:
        done = subprocess.run(
            ["git", "-C", str(ROOT), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


@functools.cache
def running() -> dict[str, str]:
    """{"version", "build", "commit"}: empty strings for what is unknown."""
    try:
        data = json.loads(
            (ROOT / "services/orchestrator/static/atlas-version.json").read_text()
        )
        version = str(data.get("version") or "") if isinstance(data, dict) else ""
    except (OSError, ValueError):
        version = ""
    commit = _git("rev-parse", "--short=8", "HEAD")
    tags = sorted(tag for tag in _git("tag", "--points-at", "HEAD").split() if tag)
    return {"version": version, "build": tags[-1] if tags else commit, "commit": commit}
