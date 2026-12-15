"""Docker containers started by tests, reclaimed when their test process is gone.

A class cleanup never runs when the test process is killed, so each container is
labelled with the process that owns it and the next run stops the orphans.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

OWNER_LABEL = "atlas.owner=test"
PROCESS_LABEL = "atlas.test.process"

Docker = Callable[[list[str]], str]


def run_docker(arguments: list[str]) -> str:
    return subprocess.run(
        ["docker", *arguments], check=True, capture_output=True, text=True
    ).stdout


def process_identity(pid: int) -> str | None:
    """Return pid and start time, so that a reused pid is another process."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    # The command name may contain spaces: fields are counted after its parenthesis.
    return f"{pid}-{stat.rsplit(')', 1)[1].split()[19]}"


def owner_labels() -> list[str]:
    identity = process_identity(os.getpid())
    if identity is None:  # No /proc on this host: never label, so never reap.
        return []
    return ["--label", OWNER_LABEL, "--label", f"{PROCESS_LABEL}={identity}"]


def reap_orphans(
    docker: Docker = run_docker,
    identify: Callable[[int], str | None] = process_identity,
) -> list[str]:
    """Remove the test containers whose owner process no longer exists."""
    listing = docker(
        [
            "ps",
            "-a",
            "--filter",
            f"label={OWNER_LABEL}",
            "--format",
            '{{.ID}} {{.Label "' + PROCESS_LABEL + '"}}',
        ]
    )
    removed = []
    for line in listing.splitlines():
        container, _, identity = line.partition(" ")
        pid = identity.partition("-")[0]
        if not pid.isdigit() or identify(int(pid)) == identity:
            continue
        try:
            docker(["rm", "-f", "-v", container])
        except subprocess.CalledProcessError:
            continue  # Another test run is already removing it.
        removed.append(container)
    return removed
