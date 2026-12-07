"""Run coding-agent benchmark tasks and collect deterministic metrics."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from .arms import Arm, arm_by_id, default_arms
from .metrics import extract_metrics, metrics_as_dict
from .tasks import TASKS, generate_tasks, load_task


def _run_hidden_tests(directory: Path, language: str) -> bool:
    if language == "python":
        command = ["python3", "test_hidden.py"]
    else:
        command = ["node", "test_hidden.js"]
    result = subprocess.run(
        command,
        cwd=directory,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def _write_profile(path: Path, base_url: str, arm: Arm) -> None:
    data = {
        "model": arm.model,
        "model_provider": "atlas",
        "providers": {
            "atlas": {
                "name": "atlas",
                "base_url": base_url,
                "env_key": "ATLAS_API_KEY",
            }
        },
    }
    if arm.effort:
        data["model_reasoning_effort"] = arm.effort
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _load_key(env_file: Path) -> str:
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("ATLAS_API_KEY="):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise ValueError("ATLAS_API_KEY is missing from the environment file")


def _run_codex(
    directory: Path,
    *,
    base_url: str,
    arm: Arm,
    api_key: str,
    deadline_seconds: int,
    step_limit: int,
    events_path: Path,
) -> tuple[str, bool]:
    profile_path = directory.parent / "codex-profile.json"
    _write_profile(profile_path, base_url, arm)
    command = [
        "codex",
        "exec",
        "--profile",
        str(profile_path),
        "--json",
        "--events",
        str(events_path),
        "--deadline",
        str(deadline_seconds),
        "--step-limit",
        str(step_limit),
        "Read TASK.md and complete the request.",
    ]
    environment = os.environ.copy()
    environment["ATLAS_API_KEY"] = api_key
    started = time.monotonic()
    try:
        result = subprocess.run(
            command,
            cwd=directory,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=deadline_seconds,
            check=False,
        )
        return (
            result.stdout,
            result.returncode != 0 and time.monotonic() - started >= deadline_seconds,
        )
    except subprocess.TimeoutExpired:
        return "", True


def run_one(
    *,
    task_dir: Path,
    output_dir: Path,
    base_url: str,
    arm: Arm,
    api_key: str,
    deadline_seconds: int,
    step_limit: int,
    ledger_delta_eur: float | None = None,
) -> dict[str, Any]:
    """Run one copied task and return its result record."""
    metadata = load_task(task_dir)
    work_dir = output_dir / str(metadata["task_id"])
    if work_dir.exists():
        shutil.rmtree(work_dir)
    shutil.copytree(task_dir, work_dir)
    events_path = work_dir.parent / f"{metadata['task_id']}.jsonl"
    started = time.monotonic()
    transcript, deadline = _run_codex(
        work_dir,
        base_url=base_url,
        arm=arm,
        api_key=api_key,
        deadline_seconds=deadline_seconds,
        step_limit=step_limit,
        events_path=events_path,
    )
    wall_time = time.monotonic() - started
    hidden_passed = _run_hidden_tests(work_dir, str(metadata["language"]))
    metrics = extract_metrics(
        hidden_tests_passed=hidden_passed,
        transcript=transcript,
        events_path=events_path if events_path.exists() else None,
        wall_time_seconds=wall_time,
        deadline=deadline,
        task_blocked=bool(metadata["blocked"]),
        ledger_delta_eur=ledger_delta_eur,
    )
    (work_dir / "transcript.txt").write_text(transcript, encoding="utf-8")
    return {
        "task_id": metadata["task_id"],
        "arm_id": arm.arm_id,
        "model": arm.model,
        "effort": arm.effort,
        **metrics_as_dict(metrics),
    }


def run_arm(
    *,
    tasks_root: Path,
    output_dir: Path,
    base_url: str,
    arm: Arm,
    env_file: Path,
    deadline_seconds: int,
    step_limit: int,
    ledger_deltas: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Run every task for one arm."""
    output_dir.mkdir(parents=True, exist_ok=True)
    api_key = _load_key(env_file)
    results = []
    for task in TASKS:
        delta = (ledger_deltas or {}).get(task.task_id)
        results.append(
            run_one(
                task_dir=tasks_root / task.task_id,
                output_dir=output_dir,
                base_url=base_url,
                arm=arm,
                api_key=api_key,
                deadline_seconds=deadline_seconds,
                step_limit=step_limit,
                ledger_delta_eur=delta,
            )
        )
        (output_dir / "results.jsonl").write_text(
            "".join(json.dumps(result) + "\n" for result in results),
            encoding="utf-8",
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("BRAIN/bench/agent-code"))
    parser.add_argument("--deadline", type=int, default=20 * 60)
    parser.add_argument("--step-limit", type=int, default=100)
    parser.add_argument("--ledger-deltas", type=Path)
    args = parser.parse_args()
    arm = arm_by_id(default_arms(), args.arm)
    deltas = {}
    if args.ledger_deltas:
        deltas = {
            str(item["task_id"]): float(item["charged_eur"])
            for item in json.loads(args.ledger_deltas.read_text(encoding="utf-8"))
        }
    with tempfile.TemporaryDirectory(prefix="atlas-agent-bench-") as temporary:
        tasks_root = Path(temporary) / "tasks"
        generate_tasks(tasks_root)
        results = run_arm(
            tasks_root=tasks_root,
            output_dir=args.output,
            base_url=args.base_url,
            arm=arm,
            env_file=args.env_file,
            deadline_seconds=args.deadline,
            step_limit=args.step_limit,
            ledger_deltas=deltas,
        )
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
