"""An agent that announces its next step instead of taking it goes on at once.

A coding agent's work ends with the first message that calls no tool. Open
models sometimes end there with a plan or "I will now ...": the run stops with
nothing done and no error (reports of 2026-12-04 and 2026-12-17). When a final
message of an agent under way only announces work, the model is asked once more,
inside the same answer: what was written stays, the tool call follows it.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from decimal import Decimal
from time import monotonic
from typing import Any

from services.orchestrator import action_claims
from services.orchestrator.dev_chat import Output, RawChatInput

Frames = AsyncGenerator[dict[str, Any], None]
# The next round: from the request that continues and the answer it fills.
Start = Callable[[RawChatInput, Output], Frames]
Complete = Callable[[dict[str, Any], float], Awaitable[Any]]

READ_SECONDS = 4.0
READ_TOKENS = 60
READ_BUDGET_EUR = Decimal("0.005")
REQUEST_CHARACTERS = 5_000
MESSAGE_CHARACTERS = 6_000

ENDS = """An agent with tools works on a request; nobody answers it between its messages. Its message below has no tool call, so the work stops there. Say how it ends. Return JSON with one key "end":
- "announced": it says what it will do next, or leaves a plan or a next step that it could carry out itself with its tools, and the request is not finished.
- "finished": it gives the result, the answer or the report asked for, even with remarks, limits or optional ideas for later. A plan is the result when a plan is what was asked, whatever its last line says.
- "needs_person": it cannot go on without something only the person has: a choice, a permission, a secret, a file, an action of theirs.
- "blocked": it tried and says plainly what prevents it from finishing."""

GO_ON = (
    "[Atlas: your last message called no tool, so the work would stop there, and "
    "nobody will answer it. Take the step you announced now, with your tools, and go "
    "on until the request is done. If it is already done, or only the person can "
    "unblock it, say so in one sentence.]"
)


def enabled() -> bool:
    from services.orchestrator.experiments import switch

    return (
        switch("ATLAS_API_CONTINUE", os.environ.get("ATLAS_API_CONTINUE", "off"))
        .strip()
        .lower()
        == "on"
    )


def under_way(request: Any) -> bool:
    """An agent at work: its own tools, and one used since the last request."""
    if (
        not getattr(request, "tools", None)
        or request.tool_choice != "auto"
        or request.response_format.type != "text"
        or getattr(request, "n", 1) != 1
    ):
        return False
    for message in reversed(request.messages):
        if message.role == "tool":
            return True
        if message.role == "user":
            return False
    return False


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit * 2 // 3] + "\n[...]\n" + text[-(limit // 3) :]


def _request(messages: list[Any]) -> str:
    for message in reversed(messages):
        if message.role == "user" and isinstance(message.content, str):
            return _clip(message.content, REQUEST_CHARACTERS)
    return ""


async def announced(
    messages: list[Any], text: str, complete: Complete
) -> tuple[bool, str]:
    """Whether the final message only announces work; a failed reading says no."""
    record = {
        "request": _request(messages),
        "message": _clip(text, MESSAGE_CHARACTERS),
    }
    payload = action_claims._payload(
        [
            {"role": "system", "content": ENDS},
            {"role": "user", "content": json.dumps(record, ensure_ascii=False)},
        ],
        READ_TOKENS,
        READ_BUDGET_EUR,
    )
    try:
        reply = await complete(payload, READ_SECONDS)
        end = str(action_claims._object(reply).get("end"))
    except Exception as error:  # noqa: BLE001 - the answer leaves as it is
        return False, "unread_" + type(error).__name__
    return end == "announced", end if len(end) < 20 else "other"


def _continues(request: RawChatInput, text: str) -> RawChatInput:
    sent = request.model_dump(by_alias=True, exclude_none=True)
    return RawChatInput.model_validate(
        sent
        | {
            "messages": [
                *sent["messages"],
                {"role": "assistant", "content": text},
                {"role": "user", "content": GO_ON},
            ]
        }
    )


def _ended(chunk: dict[str, Any]) -> bool:
    return any(c.get("finish_reason") is not None for c in chunk.get("choices") or [])


def _summed(first: dict[str, Any] | None, then: dict[str, Any]) -> dict[str, Any]:
    if not first:
        return then
    total = dict(then)
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        total[key] = int(first.get(key) or 0) + int(then.get(key) or 0)
    return total


async def going_on(
    frames: Frames,
    output: Output,
    request: RawChatInput,
    start: Start,
    complete: Complete | None = None,
) -> Frames:
    """The answer's frames; after an announcement, those of the step it announced."""
    held: list[dict[str, Any]] = []
    async with aclosing(frames):
        async for chunk in frames:
            # What closes the answer waits until its end is read.
            if held or _ended(chunk):
                held.append(chunk)
            else:
                yield chunk
    text = output.text
    if (
        output.calls
        or output.reason != "stop"
        or output.stop_sequence
        or not text.strip()
        or any("error" in chunk for chunk in held)
    ):
        for chunk in held:
            yield chunk
        return
    started = monotonic()
    more, end = await announced(
        list(request.messages), text, complete or action_claims._complete
    )
    logging.getLogger("atlas.api").warning(
        json.dumps(
            {
                "event": "devapi_agent_end",
                "end": end,
                "seconds": round(monotonic() - started, 1),
            }
        )
    )
    if not more:
        for chunk in held:
            yield chunk
        return
    first = output.choices[0]
    reasoning, usage, cost = first.reasoning, output.usage, output.cost_micro_eur or 0
    follow = Output(
        str(output.base["id"]), _continues(request, text), output.requested_model
    )
    shown = False
    async with aclosing(start(follow.request, follow)) as rest:  # type: ignore[arg-type]
        async for chunk in rest:
            if "error" in chunk and not shown:
                # Nothing of the second round left: the first answer stands.
                for kept in held:
                    yield kept
                return
            if "error" in chunk or "hosted" in chunk:
                shown = True
                yield chunk
                continue
            if not shown:
                shown = True
                # The words of the closing frame, without its end.
                for kept in held:
                    for choice in kept.get("choices") or []:
                        if (choice.get("delta") or {}).get("content"):
                            yield dict(
                                output.base,
                                object="chat.completion.chunk",
                                choices=[dict(choice, finish_reason=None)],
                            )
            chunk = dict(chunk, id=output.base["id"], created=output.base["created"])
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                delta.pop("role", None)
                # Reasoning belongs before the words already shown.
                delta.pop("reasoning_content", None)
                if delta.get("content") and first.text == text:
                    delta["content"] = "\n\n" + delta["content"]
                first.text += delta.get("content") or ""
            first.calls, first.reason = follow.calls, follow.reason
            first.reasoning = reasoning
            output.citations.extend(
                c for c in follow.citations if c not in output.citations
            )
            output.served_by = follow.served_by or output.served_by
            output.substitution = follow.substitution or output.substitution
            if chunk.get("usage"):
                output.usage = chunk["usage"] = _summed(usage, chunk["usage"])
                output.cost_micro_eur = cost + (follow.cost_micro_eur or 0)
            yield chunk
