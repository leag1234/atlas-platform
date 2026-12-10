"""Request-local recall of compacted conversation turns."""

from __future__ import annotations

import time
from typing import Any, TypedDict

from pydantic import BaseModel, Field

from services.orchestrator.content import select_passages


NAME = "recall_conversation"
DESCRIPTION = (
    "Earlier parts of this conversation were condensed. Use this to read back "
    "an exact value or text from them."
)
MAX_QUERY_CHARACTERS = 500
MAX_PASSAGE_CHARACTERS = 1200
MAX_PASSAGES = 3


class Query(BaseModel):
    query: str = Field(min_length=1, max_length=MAX_QUERY_CHARACTERS)


class Passage(TypedDict):
    turn_position: int
    role: str | None
    text: str


class SearchResult(TypedDict):
    passages: list[Passage]
    passage_count: int
    passage_characters: int
    seconds: float


def declaration() -> dict[str, object]:
    return {
        "type": "function",
        "function": {
            "name": NAME,
            "description": DESCRIPTION,
            "parameters": Query.model_json_schema(),
        },
    }


def _message_text(message: Any) -> str:
    if isinstance(message, dict):
        content = message.get("content")
    else:
        content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def search(messages: list[Any], query: str) -> SearchResult:
    started = time.monotonic()
    parsed = Query.model_validate({"query": query})
    passages: list[Passage] = []
    terms = set(parsed.query.casefold().split())
    message_scores: list[tuple[float, int]] = []
    for position, message in enumerate(messages):
        text = _message_text(message)
        if not text:
            continue
        words = text.casefold().split()
        counts = {word: words.count(word) for word in set(words)}
        score = float(sum(1 for term in terms if counts.get(term))) / len(words)
        if score:
            message_scores.append((score, position))
        for passage in select_passages(
            text,
            parsed.query,
            MAX_PASSAGE_CHARACTERS,
            window_bytes=MAX_PASSAGE_CHARACTERS,
        ):
            passages.append(
                {
                    "turn_position": position,
                    "role": (
                        message.get("role")
                        if isinstance(message, dict)
                        else getattr(message, "role", None)
                    ),
                    "text": passage.text,
                }
            )
    best_messages = sorted(message_scores, key=lambda entry: (-entry[0], entry[1]))
    best_positions = {position for _, position in best_messages[:MAX_PASSAGES]}
    selected_passages: list[Passage] = [
        passage for passage in passages if passage["turn_position"] in best_positions
    ][:MAX_PASSAGES]
    return {
        "passages": selected_passages,
        "passage_count": len(selected_passages),
        "passage_characters": sum(
            len(str(passage["text"])) for passage in selected_passages
        ),
        "seconds": time.monotonic() - started,
    }


def execute(arguments: str, messages: list[Any]) -> SearchResult:
    query = Query.model_validate_json(arguments).query
    return search(messages, query)
