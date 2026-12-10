"""Pure-code checkers for long-context benchmark answers."""

from __future__ import annotations

from typing import Any


def check_answer(answer: str, checker: dict[str, Any]) -> dict[str, bool]:
    """Check exact recall, computed values, constraints and document edits."""
    lines = answer.splitlines()
    return {
        "exact_values": all(
            value in answer for value in checker.get("exact_values", [])
        ),
        "computed_values": all(
            value in answer for value in checker.get("computed_values", [])
        ),
        "language_marker": checker.get("language_marker", "") in answer,
        "line_count": len(lines) <= checker.get("max_lines", 10**9),
        "closing_token": bool(lines)
        and lines[-1].strip() == checker.get("closing_token", ""),
        "document_edit": all(
            value in answer for value in checker.get("document_edit", [])
        ),
    }


def all_passed(results: dict[str, bool]) -> bool:
    return all(results.values())
