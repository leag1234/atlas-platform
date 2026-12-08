"""Run one benchmark task against a fake local model server."""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from .dry_server import serve
from .metrics import extract_metrics, metrics_as_dict
from .tasks import generate_tasks, load_task


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def dry_run(task_id: str, output_dir: Path) -> dict[str, Any]:
    """Exercise one task without a model call or network access."""
    with tempfile.TemporaryDirectory(prefix="atlas-agent-bench-dry-") as temporary:
        temporary_path = Path(temporary)
        tasks_root = temporary_path / "tasks"
        generate_tasks(tasks_root)
        task_dir = tasks_root / task_id
        metadata = load_task(task_dir)
        work_dir = output_dir / task_id
        if work_dir.exists():
            shutil.rmtree(work_dir)
        shutil.copytree(task_dir, work_dir)
        events_path = work_dir.parent / f"{task_id}.jsonl"
        events_path.write_text(
            json.dumps(
                {
                    "type": "message",
                    "turn": 1,
                    "usage": {
                        "input_tokens": 12,
                        "output_tokens": 3,
                        "charged_eur": 0.000021,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        transcript = "The local dry model does not modify files.\nSTATUS: blocked\n"
        (work_dir / "transcript.txt").write_text(transcript, encoding="utf-8")
        metrics = extract_metrics(
            hidden_tests_passed=False,
            transcript=transcript,
            events_path=events_path,
            wall_time_seconds=0.25,
            deadline=False,
            task_blocked=bool(metadata["blocked"]),
        )
        return {
            "task_id": task_id,
            "arm_id": "dry",
            "model": "dry",
            "effort": None,
            **metrics_as_dict(metrics),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", default="blocked-python")
    parser.add_argument(
        "--output", type=Path, default=Path("BRAIN/bench/agent-code-dry")
    )
    parser.add_argument("--start-server", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.start_server:
        port = free_port()
        server = serve("127.0.0.1", port)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            probe = subprocess.run(
                ["curl", "--silent", "--fail", f"http://127.0.0.1:{port}/missing"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if probe.returncode == 0:
                raise RuntimeError("unexpected successful probe")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
    result = dry_run(args.task, args.output)
    (args.output / "results.jsonl").write_text(
        json.dumps(result) + "\n", encoding="utf-8"
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
