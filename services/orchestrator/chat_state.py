"""Best-effort verified state for chat-context compaction."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from packages import privacy
from packages.chat_state import (
    ChatState,
    ChatStateUpdate,
    extract_verifiable_tokens,
    merge,
    render,
)
from packages.model_json import object_content, unique_object
from packages.ports import atlas_ports
from services.orchestrator.model import GatewayModel


log = logging.getLogger("atlas.chat_state")
DEFAULT_RETENTION_DAYS = 30
STATE_TOKEN_BUDGET = 1000
CALL_BUDGET_EUR = "0.05"


def _digest(value: object) -> str:
    if isinstance(value, ChatState):
        value = value.model_dump()
    elif (
        isinstance(value, list) and len(value) == 2 and isinstance(value[1], ChatState)
    ):
        value = [value[0], value[1].model_dump()]
    data = json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(data).hexdigest()


def _connection() -> Any:
    path = Path(os.environ.get("ATLAS_DATA_DIR", "BRAIN")) / "chat-state.sqlite"
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError("unsafe_chat_state_store")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    import sqlite3

    connection = sqlite3.connect(path, timeout=30)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS chat_state_heads ("
        "head_key TEXT PRIMARY KEY, state_key TEXT NOT NULL, created_at REAL NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS chat_states ("
        "state_key TEXT PRIMARY KEY, state_json TEXT NOT NULL, created_at REAL NOT NULL)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS chat_state_created ON chat_states (created_at)"
    )
    path.chmod(0o600)
    return connection


def _retention_seconds() -> int:
    try:
        days = int(
            os.environ.get(
                "ATLAS_CHAT_STATE_RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS)
            )
        )
    except ValueError:
        days = DEFAULT_RETENTION_DAYS
    return max(0, days) * 86400


def _expire(connection: Any, now: float) -> None:
    cutoff = now - _retention_seconds()
    connection.execute("DELETE FROM chat_state_heads WHERE created_at < ?", (cutoff,))
    connection.execute("DELETE FROM chat_states WHERE created_at < ?", (cutoff,))


def _read(
    dropped: list[dict[str, Any]], previous_prefixes: list[str]
) -> tuple[ChatState, bool]:
    with _connection() as connection:
        now = time.time()
        _expire(connection, now)
        for prefix_key in previous_prefixes:
            head = connection.execute(
                "SELECT state_key FROM chat_state_heads WHERE head_key=?",
                (prefix_key,),
            ).fetchone()
            if head is None:
                continue
            state = connection.execute(
                "SELECT state_json FROM chat_states WHERE state_key=?", (head[0],)
            ).fetchone()
            if state is not None:
                return ChatState.model_validate_json(state[0]), False
        previous = ChatState.empty()
        state_key = _digest([dropped, previous])
        row = connection.execute(
            "SELECT state_json FROM chat_states WHERE state_key=?", (state_key,)
        ).fetchone()
        if row is not None:
            return ChatState.model_validate_json(row[0]), True
        return previous, False


def _write(head_key: str, state_key: str, state: ChatState) -> None:
    with _connection() as connection:
        now = time.time()
        _expire(connection, now)
        connection.execute(
            "INSERT OR REPLACE INTO chat_states VALUES (?,?,?)",
            (state_key, state.model_dump_json(), now),
        )
        connection.execute(
            "INSERT OR REPLACE INTO chat_state_heads VALUES (?,?,?)",
            (head_key, state_key, now),
        )


def fast_profile() -> str:
    routing = yaml.safe_load(Path("services/model-gateway/routing.yaml").read_text())
    return str(
        next(
            key for key, value in routing["public_profiles"].items() if value == "fast"
        )
    )


def _parse_update(result: Any) -> ChatStateUpdate:
    if not isinstance(result, dict):
        raise ValueError("chat_state_invalid_response")
    text = result.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("chat_state_invalid_response")
    try:
        value = object_content(text)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder(object_pairs_hook=unique_object)
        for index, character in enumerate(text):
            if character != "{":
                continue
            try:
                value, _ = decoder.raw_decode(text, index)
                break
            except json.JSONDecodeError:
                continue
        else:
            raise ValueError("chat_state_json_object_required") from None
    return ChatStateUpdate.model_validate(value)


def _failure_reason(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "invalid_schema"
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json"
    if isinstance(exc, ValueError) and str(exc).isidentifier():
        return str(exc)
    return "update_failed"


def _message_text(message: dict[str, Any]) -> str:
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


async def generate(dropped: list[dict[str, Any]]) -> tuple[ChatState, dict[str, Any]]:
    started = time.monotonic()
    head_key = _digest(dropped)
    prefix_keys = [
        _digest(dropped[:length]) for length in range(len(dropped) - 1, 0, -1)
    ]
    previous, cache_hit = await asyncio.to_thread(_read, dropped, prefix_keys)
    if cache_hit:
        event = {
            "event": "chat_state_updated",
            "cache": "hit",
            "seconds": time.monotonic() - started,
            "cost_eur": 0.0,
            "entries_added": 0,
            "entries_kept": sum(
                len(getattr(previous, name)) for name in ChatState.model_fields
            ),
            "entries_dropped": 0,
        }
        log.info(json.dumps(event))
        return previous, event

    schema = ChatStateUpdate.model_json_schema()
    entry = schema.pop("$defs")["ChatStateEntry"]
    for field in schema["properties"].values():
        if field.get("items", {}).get("$ref"):
            field["items"] = entry
    payload: dict[str, Any] = {
        "messages": [
            {
                "role": "system",
                "content": "Update the verified conversation state from only the dropped turns. Preserve exact codes, values, dates, URLs, names, constraints, preferences, and deliverable links. Existing entries remain unless explicitly resolved or the plan is replaced. Return only a JSON object matching this schema: "
                + json.dumps(schema),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "previous_state": previous.model_dump(),
                        "dropped_turns": dropped,
                    }
                ),
            },
        ],
        "tools": [],
        "response_format": {"type": "json_object"},
        "profile": fast_profile(),
        "max_tokens": 3000,
        "timeout": 30.0,
        "budget_eur": CALL_BUDGET_EUR,
        "local_enabled": False,
    }
    if privacy.owned_only():
        payload["privacy"] = "strict"
        payload["start_owned"] = False
    try:
        result = await GatewayModel.post(
            os.environ.get("ATLAS_GATEWAY_URL", atlas_ports().url("gateway"))
            + "/agent/complete",
            payload,
            30,
        )
        update = _parse_update(result)
        allowed = extract_verifiable_tokens(
            "\n".join([previous.model_dump_json(), *map(_message_text, dropped)])
        )
        state, counts = merge(
            previous,
            update,
            {index for index in range(len(dropped))},
            allowed,
        )
        await asyncio.to_thread(_write, head_key, _digest([dropped, previous]), state)
        cost = (
            float(str(result.get("cost_eur", 0))) if isinstance(result, dict) else 0.0
        )
        event = {
            "event": "chat_state_updated",
            "cache": "miss",
            "seconds": time.monotonic() - started,
            "cost_eur": cost,
            **counts,
        }
        log.info(json.dumps(event))
        return state, event
    except Exception as exc:
        event = {
            "event": "chat_state_update_failed",
            "cache": "miss",
            "seconds": time.monotonic() - started,
            "cost_eur": 0.0,
            "reason": _failure_reason(exc),
        }
        log.warning(json.dumps(event))
        return previous, event


async def apply(payload: Any) -> None:
    dropped = payload.__dict__.get("chat_state_dropped")
    if not dropped:
        return
    state, _ = await generate(dropped)
    text = render(state)
    if not text.strip():
        return
    from packages.images import VisionMessage

    message = VisionMessage.model_validate({"role": "system", "content": text})
    first_user = next(
        (index for index, item in enumerate(payload.messages) if item.role == "user"),
        None,
    )
    payload.messages.insert(first_user + 1 if first_user is not None else 0, message)
