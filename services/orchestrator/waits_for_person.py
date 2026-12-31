"""A Work turn may end by waiting for the person: a question, or a plan to agree to.

Trial of 2026-12-31: asked to propose a plan first, or to ask its questions
before the work, the writer did just that, was told twice to publish the file
of the request, and the turn ended failed ("no usable result was delivered")
under the right question. A turn had no way to say that the next word is the
person's: whatever the request named was due in the same turn.

The writer says it with one tool, whose message is the reply: the turn ends
there. Nothing is due in it: the guards that hold a final answer let it through,
no examination judges files nobody asked for yet, and the turn is completed and
marked as awaiting a reply. Another tool called after it in the same round takes
it back: a turn that works owes its result as any other. The reply is not asked
for in a round of its own: told to write it, the default writer repeated the call
until another model took the turn over (6 of 7 waiting turns, same day).

It is for a person who asked to be consulted before the work, and only then.
Offered also for "what only the user knows", it turned an ordinary request (a
short report, with its subject and title) into a list of questions, where the
forty checks before it had delivered the file (staging, same day). What the
person did not say is supposed, or left as a marked blank, and said.

A scheduled run has nobody to answer and is not offered the tool.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Examine = Callable[[str, list[str], float], Awaitable[tuple[str | None, Decimal]]]

NAME = "wait_for_person"
MESSAGE_CHARACTERS = 20_000
DESCRIPTION = (
    "Reply to the user and end this turn there, waiting for their answer; the work "
    "goes on in the next turn. Only for a user who asked to be consulted before the "
    "work: to see a plan first, to be asked questions first, to agree before "
    "something is done. message is all the user reads: your questions, or the plan "
    "and what they must agree to, complete, in their language, in Markdown; no file "
    "is announced in it. For any other request do the work now: decide, look up or "
    "suppose what the user did not say, leave what only they know as a marked blank "
    "in the result, and say both in your reply."
)
# Added to what a writer is told when it answers without the requested file.
OFFER = (
    f" If the user asked to see a plan or to be asked questions before the work, "
    f"call {NAME} with it instead."
)
ENDING = (
    f"What the user asked to see, or to be asked, before the work is given with "
    f"{NAME}. Any other turn does the work: what only the user knows is a marked "
    f"blank in the result, never a question instead of it."
)


class Wait(BaseModel):
    model_config = ConfigDict(extra="forbid")

    waits_for: Literal["answer", "agreement"]
    message: str = Field(min_length=1, max_length=MESSAGE_CHARACTERS, pattern=r"\S")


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
        tools.waits_for = tools.waits_message = None
        return None
    try:
        wait = Wait.model_validate_json(arguments or "{}")
    except ValueError:
        return {
            "error": "invalid_wait",
            "next_step": "Call it again with waits_for (answer for a question, "
            "agreement for a plan) and message, the whole reply to the user.",
        }
    tools.waits_for, tools.waits_message = wait.waits_for, wait.message.strip()
    return dict(waits_for=wait.waits_for)


def reply(tools: Any) -> str | None:
    """The reply the turn ends with, once its calls are done, or None."""
    return tools.waits_message if waiting(tools) else None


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
