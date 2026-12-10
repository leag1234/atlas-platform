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
from packages.evidence import estimated_tokens
from packages.ports import atlas_ports
from services.orchestrator.model import GatewayCallError, GatewayModel


log = logging.getLogger("atlas.chat_state")
DEFAULT_RETENTION_DAYS = 30
STATE_TOKEN_BUDGET = 1000
CALL_BUDGET_EUR = "0.05"
DEFAULT_INPUT_TOKENS = 4000
DEFAULT_MAX_CALLS = 4


def _digest(value: object) -> str:
    if isinstance(value, ChatState):
        value = value.model_dump()
    elif isinstance(value, list):
        value = [
            item.model_dump() if isinstance(item, ChatState) else item for item in value
        ]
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


def _read(state_key: str, prefix_keys: list[str]) -> tuple[ChatState, bool]:
    with _connection() as connection:
        now = time.time()
        _expire(connection, now)
        for head_key in [state_key, *prefix_keys]:
            head = connection.execute(
                "SELECT state_key FROM chat_state_heads WHERE head_key=?",
                (head_key,),
            ).fetchone()
            if head is None:
                continue
            state = connection.execute(
                "SELECT state_json FROM chat_states WHERE state_key=?", (head[0],)
            ).fetchone()
            if state is not None:
                return ChatState.model_validate_json(state[0]), True
        return ChatState.empty(), False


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
    if isinstance(exc, GatewayCallError):
        return f"gateway_{exc.code}"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "update_failed"


def log_failure(exc: Exception) -> None:
    log.warning(
        json.dumps(
            {
                "event": "chat_state_update_failed",
                "reason": _failure_reason(exc),
            }
        )
    )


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


def _positive_int_setting(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def _split_message(message: dict[str, Any], maximum: int) -> list[dict[str, Any]]:
    text = _message_text(message)
    if estimated_tokens(text) <= maximum:
        return [message]
    characters = max(1, len(text) * maximum // max(1, estimated_tokens(text) + 4))
    pieces: list[dict[str, Any]] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + characters)
        pieces.append({**message, "content": text[start:end]})
        start = end
    return pieces


def bounded_pieces(
    dropped: list[dict[str, Any]], maximum: int | None = None
) -> list[list[dict[str, Any]]]:
    """Oldest-first pieces using the same estimate as chat-context compaction."""
    limit = (
        maximum
        if maximum is not None
        else _positive_int_setting(
            "ATLAS_CHAT_STATE_INPUT_TOKENS", DEFAULT_INPUT_TOKENS
        )
    )
    limit = max(1, limit)
    pieces: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    used = 0
    for message in dropped:
        for part in _split_message(message, limit):
            size = estimated_tokens(_message_text(part)) + 4
            if current and used + size > limit:
                pieces.append(current)
                current, used = [], 0
            current.append(part)
            used += size
    if current:
        pieces.append(current)
    return pieces


async def generate(dropped: list[dict[str, Any]]) -> tuple[ChatState, dict[str, Any]]:
    started = time.monotonic()
    schema = ChatStateUpdate.model_json_schema()
    entry = schema.pop("$defs")["ChatStateEntry"]
    for field in schema["properties"].values():
        if field.get("items", {}).get("$ref"):
            field["items"] = entry
    base_payload: dict[str, Any] = {
        "messages": [
            {
                "role": "system",
                "content": "Update the verified conversation state from only the dropped turns. Preserve exact codes, values, dates, URLs, names, constraints, preferences, and deliverable links. Existing entries remain unless explicitly resolved or the plan is replaced. Return only a JSON object matching this schema: "
                + json.dumps(schema),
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
        base_payload["privacy"] = "strict"
        base_payload["start_owned"] = False

    pieces = bounded_pieces(dropped)
    call_limit = _positive_int_setting("ATLAS_CHAT_STATE_MAX_CALLS", DEFAULT_MAX_CALLS)
    cost = 0.0
    entries_added = 0
    entries_dropped = 0
    processed = 0
    failure: Exception | None = None
    failure_reason = "update_failed"
    previous = ChatState.empty()
    gateway_calls = 0

    for index, piece in enumerate(pieces[:call_limit]):
        consumed = dropped[: sum(len(item) for item in pieces[: index + 1])]
        prefix_keys = [
            _digest(dropped[: sum(len(item) for item in pieces[:length])])
            for length in range(index, 0, -1)
        ]
        head_key = _digest(consumed)
        try:
            cached_state, cache_hit = await asyncio.to_thread(_read, head_key, [])
        except Exception as exc:
            cache_hit = False
            cached_state = previous
            log.warning(
                json.dumps(
                    {
                        "event": "chat_state_cache_failed",
                        "reason": _failure_reason(exc),
                        "operation": "read",
                    }
                )
            )
        if cache_hit:
            previous = cached_state
            processed += 1
            continue
        if prefix_keys:
            try:
                resumed_state, resumed = await asyncio.to_thread(_read, "", prefix_keys)
            except Exception as exc:
                resumed = False
                log.warning(
                    json.dumps(
                        {
                            "event": "chat_state_cache_failed",
                            "reason": _failure_reason(exc),
                            "operation": "read",
                        }
                    )
                )
            if resumed:
                previous = resumed_state
        payload = {
            **base_payload,
            "messages": [
                base_payload["messages"][0],
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "previous_state": previous.model_dump(),
                            "dropped_turns": piece,
                        }
                    ),
                },
            ],
        }
        try:
            gateway_calls += 1
            result = await GatewayModel.post(
                os.environ.get("ATLAS_GATEWAY_URL", atlas_ports().url("gateway"))
                + "/agent/complete",
                payload,
                30,
            )
            update = _parse_update(result)
            allowed = extract_verifiable_tokens(
                "\n".join([previous.model_dump_json(), *map(_message_text, piece)])
            )
            state, counts = merge(
                previous,
                update,
                {index for index in range(len(piece))},
                allowed,
            )
            state_key = _digest([consumed, state])
            try:
                await asyncio.to_thread(_write, head_key, state_key, state)
            except Exception as exc:
                log.warning(
                    json.dumps(
                        {
                            "event": "chat_state_cache_failed",
                            "reason": _failure_reason(exc),
                            "operation": "write",
                        }
                    )
                )
            previous = state
            cost += (
                float(str(result.get("cost_eur", 0)))
                if isinstance(result, dict)
                else 0.0
            )
            entries_added += counts["entries_added"]
            entries_dropped += counts["entries_dropped"]
            processed += 1
        except Exception as exc:
            failure = exc
            failure_reason = _failure_reason(exc)
            break

    pending = len(pieces) - processed
    if failure is not None:
        event = {
            "event": "chat_state_update_failed",
            "cache": "hit" if gateway_calls == 0 else "miss",
            "seconds": time.monotonic() - started,
            "cost_eur": cost,
            "reason": failure_reason,
            "pieces_processed": processed,
            "pieces_pending": pending,
        }
        log.warning(json.dumps(event))
        return previous, event
    event = {
        "event": "chat_state_updated",
        "cache": "hit" if gateway_calls == 0 else "miss",
        "seconds": time.monotonic() - started,
        "cost_eur": cost,
        "entries_added": entries_added,
        "entries_kept": sum(
            len(getattr(previous, name)) for name in ChatState.model_fields
        ),
        "entries_dropped": entries_dropped,
        "pieces_processed": processed,
        "pieces_pending": pending,
    }
    # A warning, like the other content-free chat events, so the operator journal shows it.
    log.warning(json.dumps(event))
    return previous, event


async def apply(payload: Any) -> None:
    try:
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
            (
                index
                for index, item in enumerate(payload.messages)
                if item.role == "user"
            ),
            None,
        )
        payload.messages.insert(
            first_user + 1 if first_user is not None else 0, message
        )
    except Exception as exc:
        log_failure(exc)
