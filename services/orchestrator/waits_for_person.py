"""A Work turn may end by waiting for the person: a question, or a plan to agree to.

Trial of 2026-12-31: asked to propose a plan first, or to ask its questions
before the work, the writer did just that, was told twice to publish the file
of the request, and the turn ended failed ("no usable result was delivered")
under the right question. A turn had no way to say that the next word is the
person's: whatever the request named was due in the same turn.

The writer says it with one tool. From then on nothing is due in this turn: the
guards that hold a final answer let it through, no examination judges files
nobody asked for yet, and the turn is completed and marked as awaiting a reply.
A call of another tool afterwards takes it back: a turn that works again owes
its result as any other. A scheduled run has nobody to answer and is not
offered the tool.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

Examine = Callable[[str, list[str], float], Awaitable[tuple[str | None, Decimal]]]

NAME = "wait_for_person"
DESCRIPTION = (
    "End this turn by waiting for the user's reply; the work goes on in the next "
    "turn. Call it when the request asks you to propose a plan or to ask something "
    "before the work, or when only the user knows something without which the "
    "result would be useless to them. Do not call it for what you can decide, look "
    "up or suppose: do the work then, and say what you supposed."
)
NEXT_STEP = (
    "Write it now as your reply, complete and on its own: your questions, or the "
    "plan and what you need the user to agree to. The turn ends with it. No file is "
    "due in this turn: do not announce one, and do not start the work."
)
# Added to what a writer is told when it answers without the requested file.
OFFER = (
    f" If your answer is a question to the user or a plan they asked to see first, "
    f"call {NAME} instead."
)
ENDING = (
    f"A reply that is a question the user must answer before the work, or a plan they "
    f"must agree to, comes after a call of {NAME}. Any other turn does the work."
)


class Wait(BaseModel):
    model_config = ConfigDict(extra="forbid")

    waits_for: Literal["answer", "agreement"]


def declaration() -> dict[str, object]:
    return dict(
        type="function",
        function=dict(
            name=NAME, description=DESCRIPTION, parameters=Wait.model_json_schema()
        ),
    )


def called(tools: Any, name: str, arguments: str) -> dict[str, Any] | None:
    """Follow one tool call of the turn; the result of the waiting call itself."""
    if name != NAME:
        tools.waits_for = None
        return None
    try:
        tools.waits_for = Wait.model_validate_json(arguments or "{}").waits_for
    except ValueError:
        return {
            "error": "invalid_wait",
            "next_step": "waits_for is answer (a question) or agreement (a plan).",
        }
    return dict(waits_for=tools.waits_for, next_step=NEXT_STEP)


def declarations(tools: Any, model: Any) -> Callable[[], list[dict[str, object]]]:
    """The turn's tools for the next round; none may be called once the turn
    waits, so the round is the reply itself. Told in words only, atlas-mistral
    repeated the call until another model took the turn over (6 of 7 waiting
    turns, trial of 2026-12-31)."""

    def declared() -> list[dict[str, object]]:
        model.answer_only = waiting(tools)
        return list(tools.selection.declarations())

    return declared


def waiting(tools: Any) -> bool:
    return getattr(tools, "waits_for", None) in {"answer", "agreement"}


def offered(tools: Any) -> bool:
    return getattr(getattr(tools, "selection", None), "waiting_enabled", False) is True


def context(tools: Any) -> dict[str, str]:
    """Said with the turn's context: a writer that answers at once with its
    questions reads no tool list first (trial of 2026-12-31: 2 of 4 called it)."""
    return dict(ending=ENDING) if offered(tools) else {}


def unless(tools: Any, examine: Examine) -> Examine:
    """The examination of a final answer, but for a turn that waits."""

    async def step(
        answer: str, executed: list[str], seconds: float
    ) -> tuple[str | None, Decimal]:
        if waiting(tools):
            return None, Decimal(0)
        return await examine(answer, executed, seconds)

    return step
