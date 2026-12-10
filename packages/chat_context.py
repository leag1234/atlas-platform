"""Deterministic compaction of long public chat histories."""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
from typing import Any

from packages.evidence import estimated_tokens


MAX_MESSAGES = 2000
FOLD_CHARACTERS = 2000
DEFAULT_BUDGET = "0.5"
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


def compact_messages(
    messages: list[dict[str, Any]],
    model_window: int,
    *,
    token_counter: Callable[[str], int] = estimated_tokens,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Return a compacted history and metadata containing no message content."""
    if os.environ.get("ATLAS_CHAT_CONTEXT") != "on":
        return messages, {
            "input_messages": len(messages),
            "output_messages": len(messages),
            "input_tokens": sum(_message_tokens(message) for message in messages),
            "output_tokens": sum(_message_tokens(message) for message in messages),
            "folded": 0,
            "dropped": 0,
        }
    if model_window <= 0:
        raise ValueError("invalid_model_window")
    if not messages:
        return [], {
            "input_messages": 0,
            "output_messages": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "folded": 0,
            "dropped": 0,
        }

    recent_count = _recent_count(messages)
    boundary = max(0, len(messages) - recent_count)
    if boundary > 0 and _is_tool_result(messages[boundary]):
        boundary -= 1

    first_user = next(
        (
            index
            for index, message in enumerate(messages)
            if message.get("role") == "user"
        ),
        None,
    )
    result: list[dict[str, Any]] = []
    folded: set[int] = set()
    for index, message in enumerate(messages):
        if index >= boundary:
            result.append(message)
        elif index == first_user or len(_text(message)) <= FOLD_CHARACTERS:
            result.append(message)
        else:
            result.append(_fold(message, index))
            folded.add(index)

    try:
        fraction = float(os.environ.get("ATLAS_CHAT_CONTEXT_BUDGET", DEFAULT_BUDGET))
    except ValueError as exc:
        raise ValueError("invalid_chat_context_budget") from exc
    if not 0 < fraction <= 1:
        raise ValueError("invalid_chat_context_budget")
    budget = max(1, int(model_window * fraction))

    def total_tokens(history: list[dict[str, Any]]) -> int:
        return sum(token_counter(_text(message)) + 4 for message in history)

    dropped = 0
    while total_tokens(result) > budget:
        drop_index = next((index for index in folded if index < len(result)), None)
        if drop_index is None:
            break
        result.pop(drop_index)
        folded.remove(drop_index)
        folded = {index - 1 if index > drop_index else index for index in folded}
        dropped += 1

    input_tokens = sum(_message_tokens(message) for message in messages)
    output_tokens = total_tokens(result)
    if folded or dropped:
        _LOGGER.info(
            "chat_context_compacted",
            extra={
                "input_messages": len(messages),
                "output_messages": len(result),
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "folded": len(folded),
                "dropped": dropped,
            },
        )
    return result, {
        "input_messages": len(messages),
        "output_messages": len(result),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "folded": len(folded),
        "dropped": dropped,
    }
