"""Deterministic compaction of long public chat histories."""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
import os
from typing import Any

from packages.evidence import estimated_tokens


MAX_MESSAGES = 2000
# The internal agent request accepts 100 messages; the pipeline adds its own system and
# context messages to the history (measured 2026-12-10: 100 sent became 101), so the
# history keeps a margin for them.
DOWNSTREAM_MAX_MESSAGES = 100 - 8
FOLD_CHARACTERS = 2000
DEFAULT_BUDGET = "0.5"
DEFAULT_TOKENS = "24000"
_LOGGER = logging.getLogger("atlas.chat_context")


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def _message_tokens(message: dict[str, Any]) -> int:
    return estimated_tokens(_text(message)) + 4


def _tool_pair(message: dict[str, Any]) -> bool:
    return message.get("role") == "tool" or (
        message.get("role") == "assistant"
        and isinstance(message.get("tool_calls"), list)
        and bool(message["tool_calls"])
    )


def _is_tool_result(message: dict[str, Any]) -> bool:
    return message.get("role") == "tool"


def _recent_count(messages: list[dict[str, Any]]) -> int:
    keep = max(1, min(100, int(os.environ.get("ATLAS_CONTEXT_RECENT_TURNS", "8"))))
    budget = max(1, int(os.environ.get("ATLAS_CONTEXT_RECENT_TOKENS", "20000")))
    count = 0
    used = 0
    for index, message in enumerate(reversed(messages)):
        size = _message_tokens(message)
        if index >= keep or used + size > budget:
            break
        count += 1
        used += size
    return count


def _fold(message: dict[str, Any], position: int) -> dict[str, Any]:
    text = _text(message)
    first_line = text.splitlines()[0] if text.splitlines() else ""
    stub = f"[earlier message {position} folded: {first_line}; {len(text)} characters]"
    return {**message, "content": stub}


def _units(messages: list[dict[str, Any]], end: int) -> list[list[int]]:
    """Indices before ``end`` grouped so that an assistant tool call stays with its results."""
    units: list[list[int]] = []
    for index in range(end):
        if _is_tool_result(messages[index]) and units:
            units[-1].append(index)
        else:
            units.append([index])
    return units


def token_budget(model_window: int) -> int:
    """Tokens a turn may send: a fraction of the model window, capped by an absolute
    budget that keeps the per-turn cost reservation of an ordinary chat turn."""
    try:
        fraction = float(os.environ.get("ATLAS_CHAT_CONTEXT_BUDGET", DEFAULT_BUDGET))
        cap = int(os.environ.get("ATLAS_CHAT_CONTEXT_TOKENS", DEFAULT_TOKENS))
    except ValueError as exc:
        raise ValueError("invalid_chat_context_budget") from exc
    if not 0 < fraction <= 1 or cap <= 0:
        raise ValueError("invalid_chat_context_budget")
    return max(1, min(int(model_window * fraction), cap))


def compact_messages(
    messages: list[dict[str, Any]],
    model_window: int,
    *,
    token_counter: Callable[[str], int] = estimated_tokens,
    token_budget_override: int | None = None,
    downstream_max_messages: int = DOWNSTREAM_MAX_MESSAGES,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return the history to send and metadata containing no message content.

    The caller decides whether compaction applies (switch). Outside the recent window,
    long messages are folded to a stub; if the history is still above the token budget
    or the downstream message bound, the oldest turns outside the recent window are
    dropped, an assistant tool call together with its results, always keeping the
    first user message."""
    if model_window <= 0:
        raise ValueError("invalid_model_window")

    def size(message: dict[str, Any]) -> int:
        return token_counter(_text(message)) + 4

    input_tokens = sum(size(message) for message in messages)
    boundary = max(0, len(messages) - _recent_count(messages))
    while 0 < boundary < len(messages) and _is_tool_result(messages[boundary]):
        boundary -= 1
    first_user = next(
        (i for i, message in enumerate(messages) if message.get("role") == "user"), None
    )
    sent = list(messages)
    folded = 0
    for index in range(boundary):
        if index != first_user and len(_text(messages[index])) > FOLD_CHARACTERS:
            sent[index] = _fold(messages[index], index)
            folded += 1
    budget = (
        token_budget_override
        if token_budget_override is not None
        else token_budget(model_window)
    )
    if budget <= 0:
        raise ValueError("invalid_chat_context_budget")
    total = sum(size(message) for message in sent)
    removed: set[int] = set()
    for unit in _units(messages, boundary):
        if total <= budget and len(messages) - len(removed) <= downstream_max_messages:
            break
        if first_user in unit:
            continue
        removed.update(unit)
        total -= sum(size(sent[index]) for index in unit)
    result = [message for index, message in enumerate(sent) if index not in removed]
    dropped_indices = sorted(removed)
    meta = {
        "input_messages": len(messages),
        "output_messages": len(result),
        "input_tokens": input_tokens,
        "output_tokens": total,
        "folded": folded,
        "dropped": len(removed),
        "dropped_indices": dropped_indices,
        "budget": budget,
    }
    if folded or removed:
        _LOGGER.warning(
            json.dumps(
                {
                    "event": "chat_context_compacted",
                    **meta,
                    "dropped_indices": len(dropped_indices),
                }
            )
        )
    return result, meta
