"""Pick the unit-test modules of one CI part, balanced by their recorded durations.

The protected workflow splits the unit tests into parallel parts (ATLAS_CI_PART="i/n").
Every tests/test*.py module belongs to exactly one part: modules are sorted from the
longest to the shortest recorded duration (tests/ci_durations.json, seconds measured on
one machine; a module without a record counts as the median) and each goes to the part
with the least time so far. Ties break on the module name, so every part computes the
same split. Refresh the durations with tools/ci_shard.py --measure when parts drift.

Usage: tools/ci_shard.py i/n   prints the module names of part i (1-based), one per line
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DURATIONS = ROOT / "tests" / "ci_durations.json"


def modules() -> list[str]:
    return sorted(path.stem for path in (ROOT / "tests").glob("test*.py"))


def split(names: list[str], durations: dict[str, float], parts: int) -> list[list[str]]:
    known = [durations[name] for name in names if name in durations]
    default = statistics.median(known) if known else 1.0
    cost = {name: float(durations.get(name, default)) for name in names}
    bins: list[list[str]] = [[] for _ in range(parts)]
    load = [0.0] * parts
    for name in sorted(names, key=lambda item: (-cost[item], item)):
        index = min(range(parts), key=lambda part: (load[part], part))
        bins[index].append(name)
        load[index] += cost[name]
    return [sorted(group) for group in bins]


def part(spec: str) -> list[str]:
    index, _, total = spec.partition("/")
    number, parts = int(index), int(total)
    if not 1 <= number <= parts:
        raise SystemExit(f"invalid part {spec}")
    durations = json.loads(DURATIONS.read_text()) if DURATIONS.exists() else {}
    return split(modules(), durations, parts)[number - 1]


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    print("\n".join(part(sys.argv[1])))
