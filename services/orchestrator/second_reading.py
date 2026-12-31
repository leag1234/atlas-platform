"""One bounded second reading of a routing decision."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any

log = logging.getLogger(__name__)

MAX_TOKENS = 32
PREVIOUS_REPLY_CHARACTERS = 1000


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= PREVIOUS_REPLY_CHARACTERS else text[:999] + "…"


def messages(
    last_message: str, previous_reply: str, question: str
) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                "Answer the question about the LAST message. Use only that "
                "message and, when given, the previous assistant reply; ignore "
                "earlier context. Reply with one JSON object only: "
                '{"confirmed": true} or {"confirmed": false}.'
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "previous_assistant_reply": _clip(previous_reply),
                    "last_message": last_message,
                    "question": question,
                },
                ensure_ascii=False,
            ),
        },
    ]


def question(kind: str) -> str:
    return {
        "file": "Does this last message ask you to produce or change a file now (a report that it is wrong counts)?",
        "app": "Does this last message ask you to create, change or fix an app now (a report that it does not work counts)?",
        "run": "Does this last message ask you to run code or a multi-step task now?",
        # "remote" is also a service of the person's: asked about a machine only, a
        # draft to save in their mailbox was cleared (2026-12-31).
        "remote": (
            "Does this last message ask you to do something on a computer or server, "
            "or in a service or folder of the person's own (their mail, calendar, "
            "files, notes, tasks or another account of theirs)?"
        ),
        "drawing": "Does this last message ask you to create, change or fix a picture now (a report that it is wrong counts)?",
    }[kind]


async def read(
    last_message: str,
    previous_reply: str,
    question: str,
    payload: dict[str, Any],
    gateway: Any,
    seconds: float,
    key: str = "confirmed",
) -> tuple[str, Decimal, float]:
    """Return confirmed, cleared, or failed; a failure keeps the decision."""
    started = time.monotonic()
    cost = Decimal(0)
    outcome = "failed"
    request_payload = dict(payload)
    request_payload["messages"] = messages(last_message, previous_reply, question)
    request_payload["max_tokens"] = MAX_TOKENS
    try:
        async with asyncio.timeout(seconds):
            result = await gateway(request_payload, seconds)
        try:
            cost = Decimal(str(result.get("cost_eur") or 0))
        except InvalidOperation:
            cost = Decimal(0)
        raw = str(result.get("text") or "")
        value = json.loads(raw[raw.find("{") : raw.rfind("}") + 1])
        confirmed = value[key]
        if not isinstance(confirmed, bool):
            raise ValueError("second_reading_invalid_value")
        outcome = "confirmed" if confirmed else "cleared"
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - any failure keeps the first decision
        outcome = "failed"
    return outcome, cost, (time.monotonic() - started) * 1000


def log_outcome(kind: str, outcome: str, milliseconds: float, cost: Decimal) -> None:
    log.warning(
        "second_reading kind=%s outcome=%s ms=%.0f cost_eur=%s",
        kind,
        outcome,
        milliseconds,
        cost,
    )
