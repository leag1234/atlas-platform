"""Verified conversation state for compacted chat histories."""

from __future__ import annotations

import string
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from packages.context_usage import encoded, tokens


Text = Annotated[str, Field(min_length=1, max_length=2000)]
Identifier = Annotated[str, Field(min_length=1, max_length=100)]
Position = Annotated[int, Field(ge=0)]


class ChatStateEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: Identifier
    text: Text
    source_position: Position


Entries = Annotated[list[ChatStateEntry], Field(max_length=64)]


class ChatState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    decisions: Entries
    established_facts: Entries
    open_questions: Entries
    files_read: Entries
    files_produced: Entries
    current_plan: Entries
    constraints: Entries
    preferences: Entries
    deliverables: Entries

    @model_validator(mode="after")
    def bounded(self) -> ChatState:
        for name in type(self).model_fields:
            entries = getattr(self, name)
            if len({entry.id for entry in entries}) != len(entries):
                raise ValueError("duplicate_chat_state_entry")
        if tokens(encoded(self.model_dump())) > 6000:
            raise ValueError("chat_state_too_large")
        return self

    @classmethod
    def empty(cls) -> ChatState:
        return cls(**{name: [] for name in cls.model_fields})


class ChatStateUpdate(ChatState):
    resolved_questions: Annotated[list[Identifier], Field(max_length=64)]
    replace_plan: bool

    @model_validator(mode="after")
    def bounded(self) -> ChatStateUpdate:
        ChatState.model_validate(self.model_dump(include=set(ChatState.model_fields)))
        return self


WORD = set(string.ascii_letters + string.digits + "_")
URL_PREFIX = ("http://", "https://")


def extract_verifiable_tokens(text: str) -> set[str]:
    """Extract structural facts without interpreting natural language."""
    found: set[str] = set()
    words: list[str] = []
    current: list[str] = []
    previous_letter = False
    for character in text:
        if character in WORD:
            current.append(character)
            previous_letter = character.isalpha()
            continue
        if current:
            words.append("".join(current))
            current = []
        if character.isspace() and previous_letter:
            previous_letter = False
            continue
        if not character.isspace():
            previous_letter = False
    if current:
        words.append("".join(current))
    for word in words:
        if word.startswith(URL_PREFIX):
            found.add(word)
        if any(character.isdigit() for character in word):
            found.add(word)
    for index, word in enumerate(words[:-1]):
        if (
            len(word) >= 4
            and word[0].isupper()
            and word[1].islower()
            and len(words[index + 1]) >= 4
            and words[index + 1][0].isupper()
            and words[index + 1][1].islower()
        ):
            found.add(word + " " + words[index + 1])
    return found


def verify_entries(
    entries: list[ChatStateEntry], allowed: set[str]
) -> tuple[list[ChatStateEntry], int]:
    verified: list[ChatStateEntry] = []
    dropped = 0
    for entry in entries:
        if extract_verifiable_tokens(entry.text) <= allowed:
            verified.append(entry)
        else:
            dropped += 1
    return verified, dropped


def merge(
    previous: ChatState,
    update: ChatStateUpdate,
    source_positions: set[int],
    allowed_tokens: set[str],
) -> tuple[ChatState, dict[str, int]]:
    result: dict[str, Any] = {}
    dropped = 0
    for name in ChatState.model_fields:
        incoming = [
            entry
            for entry in getattr(update, name)
            if entry.source_position in source_positions
        ]
        dropped += len(getattr(update, name)) - len(incoming)
        verified, count = verify_entries(incoming, allowed_tokens)
        dropped += count
        old = {entry.id: entry for entry in getattr(previous, name)}
        if name == "current_plan" and update.replace_plan:
            old = {}
        if name == "open_questions":
            if not set(update.resolved_questions) <= old.keys():
                raise ValueError("unknown_resolved_question")
            old = {
                key: value
                for key, value in old.items()
                if key not in update.resolved_questions
            }
        old.update({entry.id: entry for entry in verified})
        result[name] = [entry.model_dump() for entry in old.values()]
    return ChatState.model_validate(result), {
        "entries_added": sum(
            len(getattr(update, name)) for name in ChatState.model_fields
        ),
        "entries_kept": sum(
            len(getattr(previous, name)) for name in ChatState.model_fields
        ),
        "entries_dropped": dropped,
    }


def render(state: ChatState) -> str:
    lines = ["Condensed record of earlier turns (verified conversation state):"]
    for name in ChatState.model_fields:
        entries = getattr(state, name)
        if entries:
            title = name.replace("_", " ")
            lines.append(f"{title}:")
            lines.extend(
                f"- {entry.text} [message {entry.source_position}]" for entry in entries
            )
    return "\n".join(lines)
