"""Server-side harness for the Atlas code model with agent-loop support.

The harness changes only what the routed model sees and returns. Public wire
formats stay the responsibility of the API conversion layers.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import api_routing
from packages.dev_request import Message
from services.orchestrator import action_claims


LOOP_THRESHOLD = 6
LOOP_WINDOW = 12
UNCHANGED_OUTCOME_THRESHOLD = 6
MAX_TOOL_OUTPUT_CHARACTERS = 2_000
MAX_HISTORY_OUTPUTS = 20
MAX_ANSWER_CHARACTERS = 20_000
CHECK_TOKENS = 1_500
REWRITE_TOKENS = 2_000
CHECK_BUDGET_EUR = Decimal("0.01")
REWRITE_BUDGET_EUR = Decimal("0.02")
CHECK_SECONDS = 20.0
REWRITE_SECONDS = 12.0

LOOP_NOTE = (
    "[Atlas harness: the tool call {name} with the same normalized arguments and "
    "the same output repeated {count} times. The next step must change approach "
    "or stop and report honestly what is known.]"
)

CHECK = (
    "You verify a final answer against the last command and test outputs in the "
    'conversation. Return JSON with one key "claims": an array of objects with '
    '"sentence" and "reason". Include only complete sentences that state a '
    "result the history contradicts or does not support. If there are none, "
    'return {"claims": []}.'
)

REWRITE = (
    "Rewrite only the numbered sentences from the final answer that the history "
    "contradicts or does not support. State what passed, failed, or was not run. "
    "Preserve the answer's language, meaning where supported, formatting, links, "
    'and every unnumbered sentence. Return JSON with one key "answer" containing '
    "the complete revised answer."
)


@dataclass(frozen=True)
class LoopSignal:
    name: str
    count: int


def enabled() -> bool:
    from services.orchestrator.experiments import switch

    return switch(
        "ATLAS_API_HARNESS", os.environ.get("ATLAS_API_HARNESS", "on").strip().lower()
    ) in {"1", "on"}


def active(model: str | None) -> bool:
    return model is not None and api_routing.harness_model(model) and enabled()


def _normalized_arguments(value: str | None) -> str:
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return " ".join((value or "").split())
    return json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _normalized_output(value: str | None) -> str:
    return " ".join((value or "").split())[:MAX_TOOL_OUTPUT_CHARACTERS]


def loop_signal(messages: list[Any]) -> LoopSignal | None:
    """Compute a repetition signal from the request history alone."""
    calls: list[tuple[str, str, str]] = []
    outputs: dict[str, str] = {}
    outcomes: list[str] = []
    for message in messages:
        if message.role == "assistant":
            for call in message.tool_calls:
                function = call.function
                calls.append(
                    (
                        function.name,
                        _normalized_arguments(function.arguments),
                        call.id,
                    )
                )
        elif message.role == "tool" and message.tool_call_id:
            output = _normalized_output(message.content)
            outputs[message.tool_call_id] = output
            outcomes.append(output)
    if not calls:
        return None
    name, arguments, call_id = calls[-1]
    count = sum(
        1
        for other_name, other_arguments, other_id in calls[-LOOP_WINDOW:]
        if other_name == name
        and other_arguments == arguments
        and outputs.get(other_id) == outputs.get(call_id)
    )
    if count >= LOOP_THRESHOLD:
        return LoopSignal(name, count)
    # The same outcome coming back, whatever call produced it (an edit followed
    # by the same failing test output, again and again), is no progress either.
    recent = [outcome for outcome in outcomes[-LOOP_WINDOW:] if outcome]
    if recent:
        same = sum(1 for outcome in recent if outcome == recent[-1])
        if same >= UNCHANGED_OUTCOME_THRESHOLD:
            return LoopSignal(name, same)
    return None


def add_loop_note(messages: list[Any]) -> tuple[list[Any], LoopSignal | None]:
    signal = loop_signal(messages)
    if signal is None:
        return messages, None
    note = Message(role="system", content=LOOP_NOTE.format(**signal.__dict__))
    logging.getLogger("atlas.api").warning(
        json.dumps(
            {
                "event": "api_harness loop note",
                "calls": signal.count,
                "window": LOOP_WINDOW,
            }
        )
    )
    return [*messages, note], signal


def _history(messages: list[Any]) -> list[dict[str, str]]:
    outputs: list[dict[str, str]] = []
    for message in reversed(messages):
        if message.role != "tool" or not message.content:
            continue
        outputs.append(
            {
                "tool_call_id": message.tool_call_id or "",
                "content": _normalized_output(message.content),
            }
        )
        if len(outputs) >= MAX_HISTORY_OUTPUTS:
            break
    return list(reversed(outputs))


def _payload(
    system: str, value: dict[str, Any], tokens: int, budget: Decimal
) -> dict[str, Any]:
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(value, ensure_ascii=True)},
    ]
    return action_claims._payload(messages, tokens, budget)


def _object(reply: Any) -> dict[str, Any]:
    return action_claims._object(reply)


def _claims(reply: Any) -> list[dict[str, str]]:
    return action_claims._claims(reply)


def _safe_revision(original: str, revised: Any) -> str | None:
    return action_claims._safe_revision(original, revised)


async def review_answer(
    answer: str,
    messages: list[Any],
    complete: Any,
) -> tuple[str, dict[str, Any]]:
    """Check a no-tool final answer; failures keep the original answer."""
    started = time.monotonic()
    report: dict[str, Any] = {
        "status": "checked",
        "claims": 0,
        "calls": 0,
        "cost_eur": Decimal(0),
        "failure": "",
    }
    if not answer.strip() or len(answer.encode()) > MAX_ANSWER_CHARACTERS:
        report["status"] = "skipped"
        return answer, report
    record = {"answer": answer, "history_outputs": _history(messages)}
    try:
        reply = await complete(
            _payload(CHECK, record, CHECK_TOKENS, CHECK_BUDGET_EUR),
            CHECK_SECONDS + 5,
        )
    except Exception as error:
        report.update(
            status="failed",
            failure=action_claims._failure_code(error),
            seconds=time.monotonic() - started,
        )
        cost = action_claims._failure_cost(error)
        if cost is not None:
            report["cost_eur"] += cost
        return answer, report
    report["calls"] = 1
    report["cost_eur"] += action_claims._cost(reply)
    claims = _claims(reply)
    report["claims"] = len(claims)
    if not claims:
        return answer, report
    numbered = "\n".join(
        f"[{number}] {claim['sentence']}\n    reason: {claim['reason']}"
        for number, claim in enumerate(claims, start=1)
    )
    try:
        reply = await complete(
            _payload(
                REWRITE,
                {"answer": answer, "sentences": numbered, **record},
                REWRITE_TOKENS,
                REWRITE_BUDGET_EUR,
            ),
            REWRITE_SECONDS + 5,
        )
    except Exception as error:
        report.update(
            status="failed",
            failure=action_claims._failure_code(error),
            seconds=time.monotonic() - started,
        )
        cost = action_claims._failure_cost(error)
        if cost is not None:
            report["cost_eur"] += cost
        return answer, report
    report["calls"] = 2
    report["cost_eur"] += action_claims._cost(reply)
    revised = _safe_revision(answer, _object(reply).get("answer"))
    report["seconds"] = time.monotonic() - started
    if revised is None:
        report.update(status="failed", failure="rejected_revision")
        return answer, report
    report["status"] = "rewritten"
    return revised, report


def log_review(report: dict[str, Any]) -> None:
    logging.getLogger("atlas.api").warning(
        json.dumps(
            {
                "event": "api_harness final report",
                "status": report["status"],
                "claims": report["claims"],
                "calls": report["calls"],
            }
        )
    )


def replace_streamed_text(chunks: list[dict[str, Any]], revised: str) -> None:
    """Put a revised final answer into held stream chunks, in place.

    The first text delta carries the whole revised answer and later text deltas
    are dropped, so the client receives the revision with the same event shapes.
    """
    first = True
    for chunk in chunks:
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") if isinstance(choice, dict) else None
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                if first:
                    delta["content"] = revised
                    first = False
                else:
                    delta.pop("content")
