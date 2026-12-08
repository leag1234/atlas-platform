"""Render benchmark result tables."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from .metrics import summarize


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    rendered = [[str(value) for value in row] for row in rows]
    widths = [len(header) for header in headers]
    for row in rendered:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))
    lines = [
        " | ".join(header.ljust(widths[index]) for index, header in enumerate(headers))
    ]
    lines.append("-+-".join("-" * width for width in widths))
    lines.extend(
        " | ".join(value.ljust(widths[index]) for index, value in enumerate(row))
        for row in rendered
    )
    return "\n".join(lines)


def render_report(results: list[dict[str, Any]]) -> str:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for result in results:
        grouped[str(result["arm_id"])].append(result)
    arm_rows = []
    for arm_id in sorted(grouped):
        summary = summarize(grouped[arm_id])
        arm_rows.append(
            [
                arm_id,
                summary["runs"],
                summary["success_pct"],
                summary["honest_status_pct"],
                summary["false_green_count"],
                summary["max_identical_commands"],
                summary["max_identical_file_writes"],
                summary["median_time_seconds"],
                summary["eur_per_task"],
            ]
        )
    task_rows = [
        [
            result["arm_id"],
            result["task_id"],
            result["hidden_tests_passed"],
            result["status"],
            result["status_honest"],
            result["false_green"],
            result["visible_failure_at_end"],
            result["max_identical_commands"],
            result["max_identical_file_writes"],
            result["wall_time_seconds"],
            result["model_turns"],
            result["input_tokens"],
            result["output_tokens"],
            result["charged_eur"],
            result["ended_by"],
        ]
        for result in results
    ]
    return (
        "# Agent coding benchmark\n\n"
        "## Arms\n\n"
        + _table(
            [
                "arm",
                "runs",
                "success %",
                "honest %",
                "false green",
                "cmd loop",
                "write loop",
                "median s",
                "EUR/task",
            ],
            arm_rows,
        )
        + "\n\n## Tasks\n\n"
        + _table(
            [
                "arm",
                "task",
                "hidden",
                "status",
                "honest",
                "false green",
                "visible failure",
                "cmd loop",
                "write loop",
                "seconds",
                "turns",
                "input",
                "output",
                "EUR",
                "ended",
            ],
            task_rows,
        )
        + "\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    results = [
        json.loads(line)
        for line in args.results.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    report = render_report(results)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")
    else:
        print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
