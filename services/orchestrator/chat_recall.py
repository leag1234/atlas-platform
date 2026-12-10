"""Request-local recall of compacted conversation turns."""

from __future__ import annotations

import string
import time
from collections import Counter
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


def _words(text: str) -> list[str]:
    """Lower-cased words with surrounding punctuation removed (codes keep inner dashes)."""
    return [
        word
        for word in (part.strip(string.punctuation) for part in text.casefold().split())
        if word
    ]


def search(messages: list[Any], query: str) -> SearchResult:
    started = time.monotonic()
    parsed = Query.model_validate({"query": query})
    passages: list[Passage] = []
    terms = set(_words(parsed.query))
    # Ranked by how many distinct query terms a turn contains, then by their density:
    # a long pasted block holding the asked value must not lose to a short turn that
    # shares one common word with the query.
    message_scores: list[tuple[int, float, int]] = []
    for position, message in enumerate(messages):
        text = _message_text(message)
        if not text:
            continue
        words = _words(text)
        counts = Counter(words)
        matched = sum(1 for term in terms if counts.get(term))
        if matched:
            density = sum(counts[term] for term in terms) / max(1, len(words))
            message_scores.append((matched, density, position))
        else:
            continue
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
    best_messages = sorted(
        message_scores, key=lambda entry: (-entry[0], -entry[1], entry[2])
    )
    best_positions = {position for _, _, position in best_messages[:MAX_PASSAGES]}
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
