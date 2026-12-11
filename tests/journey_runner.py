"""Run journeys once per unchanged CI input set; every verifier still checks them."""

import os as _os

# Journeys never start a GPU: a placeholder image worker address keeps the image
# tool registered exactly as in the recordings (nothing listens there).
_os.environ.setdefault("ATLAS_IMAGE_GPU_IP", "127.0.0.9")
_os.environ.setdefault("ATLAS_IMAGE_GPU_EUR_H", "0.7875")

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass


REPORT = Path("BRAIN/eval/journeys.json")
CACHE = Path("BRAIN/eval/journeys-ci-cache.json")


@dataclass(frozen=True)
class Gate:
    name: str
    port_base: int
    report: Path


@dataclass(frozen=True)
class GateGroup:
    name: str
    port_base: int
    gates: tuple[Gate, ...]


GATE_GROUPS = (
    # m24_gate reads BRAIN/eval/m23.json written by m23_gate, and m25_gate reads
    # what m24_gate wrote: the three run in one sequence.
    GateGroup(
        "m23_m24_m25",
        1000,
        (
            Gate("m23_gate", 1000, Path("BRAIN/eval/journeys-m23.json")),
            Gate("m24_gate", 1000, Path("BRAIN/eval/journeys-m24.json")),
            Gate("m25_gate", 1000, Path("BRAIN/eval/journeys-m24.json")),
        ),
    ),
    GateGroup(
        "m21_gate",
        2000,
        (Gate("m21_gate", 2000, Path("BRAIN/eval/journeys-m21.json")),),
    ),
    GateGroup(
        "m22_gate",
        3000,
        (Gate("m22_gate", 3000, Path("BRAIN/eval/journeys-m22.json")),),
    ),
    GateGroup(
        "m20_gate",
        4000,
        (Gate("m20_gate", 4000, Path("BRAIN/eval/journeys-m20.json")),),
    ),
    GateGroup(
        "journey_server",
        5000,
        (Gate("journey_server", 5000, Path("BRAIN/eval/journeys-server.json")),),
    ),
)
GATES = tuple(gate for group in GATE_GROUPS for gate in group.gates)


def valid_report(report: object) -> bool:
    if not isinstance(report, dict) or report.get("mode") != "replay":
        return False
    numbers = set()
    for name, value in report.items():
        match = re.match(r"^J(\d+)_", name)
        if match and 1 <= int(match[1]) <= 53:
            accepted = name == "J34_spacex_search_first" and value is False
            if value is not True and not accepted:
                return False
            numbers.add(int(match[1]))
    return numbers == set(range(1, 54))


def fingerprint(root: Path, run_id: str) -> str:
    paths = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        text=True,
    ).splitlines()
    digest = hashlib.sha256(run_id.encode())
    for name in sorted(set(paths)):
        path = root / name
        digest.update(name.encode() + b"\0")
        digest.update(path.read_bytes() if path.is_file() else b"deleted")
    return digest.hexdigest()


def run(root: Path, run_id: str | None, execute: Callable[[], None]) -> None:
    key = fingerprint(root, run_id) if run_id else None
    cache, target = root / CACHE, root / REPORT
    if key and cache.exists():
        try:
            saved = json.loads(cache.read_text())
        except (ValueError, OSError):
            saved = None
        if (
            isinstance(saved, dict)
            and saved.get("key") == key
            and valid_report(saved.get("report"))
        ):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(saved["report"], ensure_ascii=False, indent=2))
            print(
                "Reusing complete journey evidence for unchanged inputs in this CI run."
            )
            return
    cache.unlink(missing_ok=True)
    execute()
    report = json.loads(target.read_text())
    if run_id and not valid_report(report):
        raise RuntimeError("incomplete_ci_journey_evidence")
    if key and fingerprint(root, run_id or "") == key:
        cache.write_text(json.dumps({"key": key, "report": report}, ensure_ascii=False))


def merge_reports(paths: list[Path]) -> dict[str, object]:
    """The per-gate reports in the original gate order (a later gate wins on a shared key).
    A gate that writes no report (m23_gate checks files, not journeys) adds nothing; the
    merged report is still checked whole by valid_report in CI."""
    merged: dict[str, object] = {}
    for path in paths:
        if path.exists():
            merged.update(json.loads(path.read_text()))
    return merged


def run_gate(gate: Gate) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["ATLAS_JOURNEY_REPORT"] = str(gate.report)
    environment["ATLAS_PORT_BASE"] = str(gate.port_base)
    completed = subprocess.run(
        [sys.executable, "tests/" + gate.name + ".py"],
        env=environment,
        stderr=subprocess.PIPE,
        text=True,
    )
    sys.stderr.write(completed.stderr)
    return completed


def run_gate_group(group: GateGroup) -> list[subprocess.CompletedProcess[str]]:
    return [run_gate(gate) for gate in group.gates]


def main() -> None:
    acquisition = any(
        os.environ.get(name)
        for name in (
            "JOURNEYS_LIVE",
            "JOURNEYS_REFRESH",
            "JOURNEYS_RESUME",
            "M20_LIVE",
            "M20_REFRESH",
            "M20_RESUME",
            "M21_LIVE",
            "M21_RESUME",
            "M22_LIVE",
            "M22_RESUME",
        )
    )
    run_id = None
    if (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("GITHUB_RUN_ID")
        and not acquisition
    ):
        environment = {
            key: value
            for key, value in os.environ.items()
            if key.startswith(("ATLAS_", "M20_", "M21_", "M22_", "JOURNEYS_"))
            and not any(
                secret in key for secret in ("KEY", "TOKEN", "SECRET", "PASSWORD")
            )
        }
        run_id = json.dumps(
            [
                os.environ["GITHUB_RUN_ID"],
                os.environ.get("GITHUB_RUN_ATTEMPT"),
                sys.version,
                environment,
            ],
            sort_keys=True,
        )

    def execute() -> None:
        for gate in GATES:
            gate.report.unlink(missing_ok=True)
        with ThreadPoolExecutor(max_workers=4) as executor:
            completed_groups = list(executor.map(run_gate_group, GATE_GROUPS))
        for group, results in zip(GATE_GROUPS, completed_groups, strict=True):
            for gate, result in zip(group.gates, results, strict=True):
                if result.returncode:
                    break
            else:
                continue
            # verify-m17 discards stderr: name the failing gate and its last
            # lines on stdout, or a CI failure says only "test-journeys failed".
            print(
                f"journey gate {gate.name} failed (exit {result.returncode}):\n"
                + result.stderr[-6000:],
                flush=True,
            )
            raise subprocess.CalledProcessError(result.returncode, result.args)
        merged = merge_reports([gate.report for gate in GATES])
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps(merged, ensure_ascii=False, indent=2))

    run(Path.cwd(), run_id, execute)


if __name__ == "__main__":
    main()
