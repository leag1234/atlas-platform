"""POC-P6: reserve worst-case usage before starting cancellable I/O."""

from services.orchestrator.closing import (
    CLOSABLE_STOPS,
    LIMIT_CLOSED,
    REPEAT_LIMIT,
    SEARCH_TOOLS,
    STEP_LIMIT_CODE,
    WRITING_RESERVE_SECONDS,
    closing_instruction,
    limit_code,
    repeated_call_result,
    step_closing_instruction,
    step_limit_result,
    stop_closing_instruction,
    time_closing_instruction,
    TRANSIENT_ERRORS,
)
from services.orchestrator.code_verification import VerificationStatus
from services.orchestrator.degraded_answers import degraded_answers_enabled
from services.orchestrator.deadline import recovery_seconds
from services.orchestrator.number_provenance import Gap
from services.orchestrator.tool_failures import (
    SAME_FAILURE_STOP,
    STOP_REASON,
    RepeatedFailures,
    declared_tools,
    offered_now,
    round_affordable,
)

from packages.profiles import CHAT_SECONDS, accepted_profile, chat_seconds
from packages.limits import LimitError
from packages.privacy import (
    STATUS,
    StrictPrivacyUnavailable,
    describe,
    owned_only,
    refusal,
)
from packages.owned_server import OwnedServerUnavailable
from packages.user_errors import STOP_CATEGORIES

import asyncio
import json
import logging
import os
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Literal, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from packages.validation import describe_validation

from services.guardrails.input_filter import validate_input


# Work tools that may run longer than a step: drawing the pictures of a
# document takes about 25 s per picture (work_pictures.py), bounded by the
# turn's own time.
LONG_TOOL_SECONDS = {"make_pictures": 900.0}


def turn_time(tools: object, left: float, writing: float) -> None:
    """Record on the Work tools the turn's end and the last writing call's time.

    The end is kept on the monotonic clock whatever clock the loop runs on
    (tests inject their own). Tools that take no attribute are left alone.
    """
    try:
        setattr(tools, "turn_deadline", time.monotonic() + max(0.0, left))
        setattr(tools, "writing_seconds", max(0.0, writing))
    except AttributeError:
        pass


def turn_budget(
    tools: object, cost_left: Decimal, round_cost: Decimal, calls_left: int | None
) -> None:
    """Record on the Work tools what the turn can still spend after a round.

    The cost left under the turn's limit, what the last model round cost and
    the model calls left (None without a limit): a requested file still
    pending is asked for again only while another round fits
    (work_delivery.DeliverableGuard). Tools that take no attribute are left
    alone.
    """
    try:
        setattr(tools, "turn_cost_left", cost_left)
        setattr(tools, "round_cost", round_cost)
        setattr(tools, "model_calls_left", calls_left)
    except AttributeError:
        pass


def error_word(code: object) -> str | None:
    """The first word of a tool error message that is not itself a code.

    Staging -179: a work_tool line read "error": "other" and the turn it came
    from could not be told (a self-check refusal, a path conflict, a render
    failure). One lower-case word says which, without quoting content.
    A report that opens with its count ("1 validation error for X") is read
    past the count and its separators: it logged "unknown" (production 383).
    A message opening with anything else (a quoted name) still logs
    "unknown", never the content.
    """
    if not isinstance(code, str) or re.fullmatch(r"[a-z_]{1,40}", code):
        return None
    match = re.match(r"[\s\d.,:;#()-]*([A-Za-z_]{3,40})", code)
    return match.group(1).lower() if match else "unknown"


# Work: the same plan sent this many times in a row ends the tool phase.
PLAN_REPEATS = 4
PLAN_FINAL = (
    "The plan is final: update_plan changes nothing more, and a check step "
    "is marked done by the code, never by update_plan. Do not call "
    "update_plan again: write the final answer to the person now, in plain "
    "text, without any tool call."
)
# The answer of a Work turn stopped on a repeated plan after its file was
# published (its links are added by the code).
PLAN_DELIVERED = {
    "en": "Here is the file.",
    "fr": "Voici le fichier.",
    "de": "Hier ist die Datei.",
    "es": "Aqu\u00ed est\u00e1 el archivo.",
    "it": "Ecco il file.",
}


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question: str = Field(min_length=1, pattern=r"\S")
    lang: Literal["fr", "de", "es", "it", "en"]
    # The prose language when the user writes in a language outside the five.
    prose_lang: str | None = Field(default=None, pattern=r"^[a-z]{2,3}(?:-[a-z]{2})?$")

    _safe_question = field_validator("question")(validate_input)


@dataclass(frozen=True)
class Limits:
    tokens: int | None = 16384
    profile: str | None = None
    tool_calls: int = 10
    wall_clock: float = 120
    cost: Decimal = Decimal("0.05")
    has_attachments: bool = False
    produces_files: bool = False
    code_mode: bool = False
    model_calls: int | None = None

    def __post_init__(self) -> None:
        if self.code_mode:
            from services.orchestrator.code_workspace import work_enabled

            if not work_enabled() or not (
                self.tokens is None
                and self.profile is not None
                and accepted_profile(self.profile)
                and 0 <= self.tool_calls <= 1000
                and 0 <= self.wall_clock <= 86400
                and self.cost.is_finite()
                and 0 <= self.cost <= 100
                and self.model_calls is not None
                and 0 <= self.model_calls <= 1001
            ):
                raise ValueError("invalid_code_limits")
            return
        if self.profile is not None and not accepted_profile(self.profile):
            raise ValueError("invalid_limits")
        if not (
            (
                (self.tokens is None and self.profile is not None)
                or (
                    self.tokens is not None
                    and 0 <= self.tokens <= (262144 if self.profile else 16384)
                )
            )
            and 0 <= self.tool_calls <= 10
            and (
                0
                <= self.wall_clock
                <= (
                    300
                    if (self.has_attachments or self.produces_files) and self.profile
                    # A chat turn: the limit of the endpoint that answers it.
                    else chat_seconds(owned_only())
                )
            )
            and (
                0
                <= self.cost
                <= Decimal(
                    "0.30"
                    if (self.has_attachments or self.produces_files)
                    and self.profile is not None
                    else "0.10"
                    if self.profile is not None
                    else "0.05"
                )
            )
        ):
            raise ValueError("invalid_limits")


@dataclass(frozen=True)
class Reservation:
    tokens: int
    cost: Decimal

    def __post_init__(self) -> None:
        if self.tokens < 0 or not self.cost.is_finite() or self.cost < 0:
            raise ValueError("invalid_reservation")


@dataclass(frozen=True)
class Call:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class Turn:
    text: str
    calls: tuple[Call, ...] = ()
    usage: Reservation | None = None


@dataclass
class Result:
    text: str = ""
    state: str = "model"
    reason: str = ""
    tokens: int = 0
    cost: Decimal = Decimal(0)
    tool_calls: int = 0
    trace: list[dict[str, object]] = field(default_factory=list)


@dataclass
class CodeResult(Result):
    verification: VerificationStatus = field(default_factory=VerificationStatus)
    model_calls: int = 0
    limit_stop: dict[str, object] = field(default_factory=dict)


Message = dict[str, object]


@dataclass
class Carried:
    """What stays of a Work turn when another writer goes on with it
    (takeover.py): the loop runs again on it, within the same deadline, cost
    and counts, from the person's request instead of the first conversation."""

    result: Result
    deadline: float | None = None
    counts: Counter[str] = field(default_factory=Counter)
    retrieved: set[str] = field(default_factory=set)
    tool_urls: set[str] = field(default_factory=set)
    # The messages the turn started with (the same objects: session_context.py
    # knows the question by identity), and those given while it ran.
    opening: list[Message] = field(default_factory=list)
    given: list[Message] = field(default_factory=list)
    # The last request of the turn itself the writer had to answer.
    asked: str = ""
    closing_given: bool = False
    # What the next writer is told (takeover.briefing).
    brief: list[Message] = field(default_factory=list)


class Model(Protocol):
    def estimate(self, messages: list[Message]) -> Reservation: ...
    async def complete(self, messages: list[Message], timeout: float) -> Turn: ...


class Tools(Protocol):
    def estimate(self, call: Call) -> Reservation: ...
    async def execute(self, call: Call, timeout: float) -> Message: ...


class ResultReferences(Protocol):
    async def retain(
        self, call: Call, output: Message, messages: list[Message]
    ) -> None: ...
    async def reopen(self, call: Call) -> Message: ...


class Stop(Exception):
    pass


# The answer call after research keeps at most this share of the time left
# for what follows it.
RECOVERY_SHARE = 0.25


def answer_share(left: float, recovery: float) -> float | None:
    """The seconds a chat answer call written after research may take.

    Staging -115: a trip's answer call ran 107 s, to the deadline, and the
    person read "took too long" although the pages read gave the trains;
    nothing was left for the checks or for writing the answer from those
    pages. A turn with a recovery (``deadline.answer_recovery``) keeps its
    seconds, at most a quarter of the time left; None without one.
    """
    keep = min(recovery, left * RECOVERY_SHARE)
    return left - keep if keep > 0 else None


class PublicFailure(RuntimeError):
    """A typed boundary failure whose user-facing detail must survive the loop."""


# The reason of a turn stopped by a call that Atlas itself refused (http_gateway.py
# answers invalid_input before any provider is asked).
OWN_REFUSAL = "own_refusal"


class GatewayError(PublicFailure):
    def __init__(
        self,
        code: str,
        status: int,
        detail: str = "",
        retries: int = 0,
        measurements: dict[str, object] | None = None,
    ) -> None:
        self.code, self.status, self.detail = code, status, detail
        self.retries = retries
        self.measurements = measurements or {}
        super().__init__(code)


# The answer of a turn waiting for the person's approval of a command, in the
# conversation's register (packages.addressing).
APPROVAL_WAITING = {
    "fr": "en attente de votre approbation pour exécuter {command} sur {target}",
    "en": "waiting for your approval to run {command} on {target}",
    "de": "wartet auf Ihre Freigabe, um {command} auf {target} auszuführen",
    "es": "esperando tu aprobación para ejecutar {command} en {target}",
    "it": "in attesa della tua approvazione per eseguire {command} su {target}",
}


class StrictPrivacyRefusal(GatewayError, StrictPrivacyUnavailable):
    """The gateway refused a capability at the request's privacy level (Strict without
    an owned target, or Enhanced while content cannot be pseudonymised).

    A GatewayError, so every turn path reports it by name instead of as an outage;
    still a privacy refusal (a ValueError) for the existing privacy checks. The code
    and message follow this request's own level.
    """

    def __init__(self, capability: str = "inference") -> None:
        named = refusal(capability)
        self.capability, self.level = capability, named.level
        GatewayError.__init__(
            self, named.code, STATUS, describe(capability, named.level)
        )


class OwnedServerAnswer(GatewayError):
    """The on-demand owned server is starting, or its starter refused to start it
    (budget cap or start limit, named with the measured values: D5). Never an outage:
    the code, the status and ``retry_after`` reach the client as the gateway sent them.
    """

    def __init__(self, answer: OwnedServerUnavailable) -> None:
        self.answer = answer
        self.retry_after = answer.retry_after
        GatewayError.__init__(
            self,
            answer.code,
            answer.status,
            answer.message,
            measurements=answer.fields(),
        )


async def run(
    query: Query,
    model: Model,
    tools: Tools,
    system: str,
    limits: Limits = Limits(),
    clock: Callable[[], float] = time.monotonic,
    history: list[Message] | None = None,
    retry_web: bool = False,
    retry_protocol: bool = True,
    terminal_tools: frozenset[str] = frozenset(),
    initial_calls: tuple[Call, ...] = (),
    references: ResultReferences | None = None,
    skill_messages: list[Message] | None = None,
    final_messages: list[Message] | None = None,
    include_intermediate: bool = True,
    final_only: bool = False,
    before_final: Callable[[list[str]], str | None] | None = None,
    after_tools: Callable[[list[tuple[str, Message]]], str | None] | None = None,
    initial_tool_results: dict[str, Message] | None = None,
    context_messages: Callable[[], list[Message]] | None = None,
    examine: Callable[[str, list[str], float], Awaitable[tuple[str | None, Decimal]]]
    | None = None,
    carried: Carried | None = None,
) -> Result:
    if carried is None:
        carried = Carried(CodeResult() if limits.code_mode else Result())
    result = carried.result
    if carried.deadline is None:
        carried.deadline = clock() + limits.wall_clock
    deadline = carried.deadline
    from services.orchestrator import computation_claims

    if (turn_deeds := computation_claims.current.get()) is not None:
        turn_deeds.offered |= offered_tools(model)
    carried.opening = carried.opening or [
        {"role": "system", "content": system},
        *(history or []),
        {
            "role": "user",
            "content": json.dumps(
                {
                    **(
                        {"scope": Path("prompts/current-question.txt").read_text()}
                        if limits.profile
                        else {}
                    ),
                    **query.model_dump(exclude={"prose_lang"}),
                    # The lang field sets the prose language (prompts/current-question.txt):
                    # it names the user's own language, also outside the five.
                    "lang": query.prose_lang or query.lang,
                },
                ensure_ascii=False,
            ),
        },
    ]
    messages = list(carried.opening)
    counts = carried.counts
    recent: list[tuple[str, str]] = []
    nudged: set[tuple[str, str]] = set()
    # Chat: the output of each call that ran, by tool and arguments, for the same
    # call made again (closing.repeated_call_result), and the calls run twice.
    outputs: dict[tuple[str, str], Message] = {}
    rerun: set[tuple[str, str]] = set()
    repeated_tool = ""
    quota_recovered = False
    # Chat only: the first search refused for a limit, and whether the model
    # was told that its next call closes the turn (see closing.py).
    closes_on_limit = bool(limits.profile) and not limits.code_mode
    last_call_started = 0.0
    # Work: what the last round cost and the calls it made, and whether the
    # writer was told that a limit is near (turn_end.py). An examination made
    # since the last call is no part of a round's time.
    round_cost, round_calls, told_to_conclude = Decimal(0), 0, False
    examining = 0.0
    # Once research has started, a chat turn keeps this much time for writing
    # its answer; never more than a third of a short turn. An endpoint that
    # writes more slowly (the owned server, packages/profiles.chat_seconds)
    # keeps a reserve in proportion to its longer chat limit.
    writing_reserve = min(
        float(
            os.environ.get(
                "ATLAS_CHAT_WRITING_RESERVE_SECONDS", WRITING_RESERVE_SECONDS
            )
        )
        * chat_seconds(owned_only())
        / CHAT_SECONDS,
        limits.wall_clock / 3,
    )
    limit_refusal: Message | None = None
    closed = False
    protocol_recovered = False
    links_recovered = False
    handoff_checked = False
    numbers_checked = False
    # One empty reply from the model is asked again, once (see below).
    empty_retried = False
    # The answer sent back by the review: kept if the extra round cannot finish.
    reviewed_answer: str | None = None
    # The answer the number check sent back, its gap count and the publications
    # made so far: kept if the revision is worse and no file changed since.
    number_review: tuple[str, int, int] | None = None
    retrieved, tool_urls = carried.retrieved, carried.tool_urls
    answer_parts: list[str] = []
    last_plan: tuple[str, Message] | None = None
    previous_call: tuple[str, str] | None = None
    # The same plan sent again and again (Work): its repeats in a row, and
    # whether the closing instruction of a published file was given.
    plan_repeats = 0
    closing_given = carried.closing_given
    skills_inserted = 0
    if carried.brief:
        # The next writer reads what the first one was given on the way, then
        # what stopped it, last.
        if skill_messages is not None:
            messages.extend(dict(m) for m in skill_messages)
            skills_inserted = len(skill_messages)
        messages.extend([*carried.given, *carried.brief])
    # Work only: the same tool failing the same way, whatever its arguments.
    failures = RepeatedFailures() if limits.code_mode else None

    def record_limit(values: dict[str, object]) -> None:
        if isinstance(result, CodeResult):
            result.limit_stop = values

    def remaining() -> float:
        seconds = deadline - clock()
        if seconds <= 0:
            record_limit(
                {
                    "kind": "wall_clock",
                    "measured": clock() - (deadline - limits.wall_clock),
                    "limit": limits.wall_clock,
                    "unit": "seconds",
                }
            )
            raise Stop("wall_clock")
        return seconds

    def reserve(usage: Reservation) -> None:
        remaining()
        if limits.tokens is not None and result.tokens + usage.tokens > limits.tokens:
            raise Stop("tokens")
        if result.cost + usage.cost > limits.cost:
            record_limit(
                {
                    "kind": "cost",
                    "measured": str(result.cost + usage.cost),
                    "limit": str(limits.cost),
                    "unit": "EUR",
                }
            )
            raise Stop("cost")
        result.tokens += usage.tokens
        result.cost += usage.cost

    async def invoke(
        operation: Awaitable[Turn] | Awaitable[Message], limit: float | None = None
    ) -> Turn | Message:
        bounded = limit is not None and limit < remaining()
        try:
            async with asyncio.timeout(limit if bounded else remaining()):
                value = await operation
            remaining()
            return value
        except TimeoutError:
            if bounded and deadline - clock() > 0:
                # The answer call ran past its share: the time kept for the
                # checks and the recovery is still there (see answer_limit).
                logging.getLogger(__name__).warning(
                    json.dumps(
                        {
                            "event": "answer_call_cut",
                            "seconds": round(float(limit or 0), 1),
                            "remaining_seconds": round(deadline - clock(), 1),
                        }
                    )
                )
                raise Stop("answer_time") from None
            record_limit(
                {
                    "kind": "wall_clock",
                    "measured": clock() - (deadline - limits.wall_clock),
                    "limit": limits.wall_clock,
                    "unit": "seconds",
                }
            )
            raise Stop("wall_clock") from None

    async def closing_answer(reason: str) -> str | None:
        """One model call without tools after a stop of research, or None."""
        from services.orchestrator.narration import (
            protocol_material,
            raw_tool_call,
            unfinished_announcement,
        )

        answer_missing_calls(messages)
        messages.append(
            {
                "role": "user",
                "content": stop_closing_instruction(
                    reason,
                    {
                        "searches": counts["web_search"],
                        "fetches": counts["web_fetch"],
                        "tools": result.tool_calls,
                    },
                    query.prose_lang or query.lang,
                ),
            }
        )
        try:
            reserved = model.estimate(messages)
            reserve(reserved)
            received = await invoke(model.complete(messages, remaining()))
        except PublicFailure as exc:
            # A refusal of the level or the owned server keeps its own answer.
            if type(exc) is not GatewayError:
                raise
            return None
        except (Stop, LimitError, ValidationError, ValueError, RuntimeError, OSError):
            return None
        if not isinstance(received, Turn) or received.calls:
            return None
        if received.usage is not None:
            if (
                received.usage.tokens > reserved.tokens
                or received.usage.cost > reserved.cost
            ):
                return None
            result.tokens -= reserved.tokens - received.usage.tokens
            result.cost -= reserved.cost - received.usage.cost
        text = received.text if final_only else "".join([*answer_parts, received.text])
        if (
            not received.text.strip()
            or protocol_material(text)
            or unfinished_announcement(text)
            or raw_tool_call(text, offered_tools(model)) is not None
        ):
            return None
        return text

    async def number_gaps(answer: str) -> list[Gap]:
        """Work, revise mode: the answer's proven number gaps and the request's
        given values missing from the delivered files, else none."""
        from services.orchestrator import answer_numbers, number_provenance

        tracker = number_provenance.current.get()
        if tracker is not None and tracker.request is None:
            # Kept for the log in every mode (number_provenance.record).
            tracker.request = query.question
        if (
            tracker is None
            or tracker.revised
            or number_provenance.mode() != number_provenance.REVISE
            or deadline - clock() < number_provenance.MIN_REMAINING_SECONDS
        ):
            return []
        await answer_numbers.load(
            tools, tracker, min(answer_numbers.LOAD_SECONDS, deadline - clock() - 20)
        )
        conversation = [str(m.get("content", "")) for m in history or []]
        gaps = answer_numbers.checked(tracker, answer, [*conversation, query.question])
        missing = answer_numbers.missing(tracker)
        if gaps or missing:
            tracker.revised, tracker.first_gaps = True, len(gaps)
            tracker.first_missing = len(missing)
        return [*gaps, *missing[: number_provenance.MAX_GAPS]]

    async def close_after_stop(reason: str) -> bool:
        """Chat: a stop of the tool loop ends with an answer, never its summary.

        The model writes the answer from what it has, offered no tool, when the
        stop leaves time and budget for that call: the turn is then done. When
        it cannot, or that call fails, the turn stays stopped with its summary
        for the record and the API error, and the stream writes the sentence
        the person reads (chat_stream, user_errors.stop_answer; staging -139).
        """
        logging.getLogger(__name__).warning(
            json.dumps(
                {
                    "event": "tool_loop_stop",
                    "reason": reason,
                    "tool": repeated_tool or None,
                    "tools_executed": result.tool_calls,
                    "tool_limit": limits.tool_calls,
                    "searches": counts["web_search"],
                    "fetches": counts["web_fetch"],
                    "elapsed_seconds": round(
                        max(0, clock() - (deadline - limits.wall_clock)), 1
                    ),
                    "cost_reserved": str(result.cost),
                }
            )
        )
        text = (
            await closing_answer(reason)
            if (
                reason in CLOSABLE_STOPS
                or (degraded_answers_enabled() and reason == STOP_REASON)
            )
            and not closed
            else None
        )
        logging.getLogger(__name__).warning(
            json.dumps(
                {
                    "event": "tool_loop_closing",
                    "reason": reason,
                    "answered": text is not None,
                }
            )
        )
        if text is None:
            return False
        result.text, result.state = text, "done"
        return True

    try:
        while True:
            if limits.code_mode:
                from services.orchestrator import waits_for_person

                waits = waits_for_person.reply(tools)
                if waits is not None:
                    # The turn ends on what it asks the person: no other round.
                    from services.orchestrator.source_truth import without_unretrieved

                    result.text = without_unretrieved(waits, retrieved | tool_urls)
                    result.state = "done"
                    setattr(result, "tool_urls", tool_urls)
                    return result
            # Only the catalog loader supplies this separate instruction channel.
            # Insert after every tool in a batch has its response, and keep the
            # messages in this run's context without persisting them as history.
            if skill_messages is not None:
                messages.extend(dict(m) for m in skill_messages[skills_inserted:])
                skills_inserted = len(skill_messages)
            # Context of the turn that exists only now (the examiner's exam, the
            # state the previous turn left: examiner_govern.py), each given once.
            if context_messages is not None:
                told = [dict(m) for m in context_messages()]
                carried.given.extend(told)
                messages.extend(told)
            # What the person sent while this answer was being written, before the
            # next step (owner 2026-12-22): taken into account now, the work goes on.
            from services.orchestrator.cancellation import take_notes

            for added in take_notes():
                messages.append(
                    {
                        "role": "user",
                        "content": "Message sent by the user while you were working "
                        "(take it into account from now on; continue the work, "
                        "do not restart it):\n\n" + added,
                    }
                )
                carried.given.append(messages[-1])
            planned = bool(initial_calls)
            if initial_calls:
                turn = Turn("", initial_calls, Reservation(0, Decimal(0)))
                initial_calls = ()
            else:
                result.state = "model"
                if (
                    isinstance(result, CodeResult)
                    and limits.model_calls is not None
                    and result.model_calls >= limits.model_calls
                ):
                    record_limit(
                        {
                            "kind": "model_calls",
                            "measured": result.model_calls,
                            "limit": limits.model_calls,
                            "unit": "calls",
                        }
                    )
                    raise Stop("model_calls")
                if limit_refusal is not None and not closed:
                    # After every pending tool result, and before the one model
                    # call that follows: it is offered no tool and writes the
                    # answer. Reserved and timed below like any other call.
                    # The instruction is the last message the model reads: it
                    # was followed to the letter there, and only in part as a
                    # system message placed before the repeated question.
                    closed = True
                    LIMIT_CLOSED.set(str(limit_refusal["error"]))
                    messages.append(
                        {
                            "role": "user",
                            "content": closing_instruction(
                                str(limit_refusal["error"]),
                                query.prose_lang or query.lang,
                            ),
                        }
                    )
                    logging.getLogger(__name__).info(
                        json.dumps(
                            {
                                "event": "search_limit_closing",
                                "limit": limit_refusal["error"],
                                "tools_executed": result.tool_calls,
                            }
                        )
                    )
                # One research cycle: a model call and the tools it asked for.
                cycle = clock() - last_call_started if last_call_started else 0.0
                if (
                    closes_on_limit
                    and not closed
                    and result.tool_calls
                    and remaining() - cycle < writing_reserve
                ):
                    # Research stops while the answer can still be written: one
                    # more cycle would eat into the writing reserve. The next
                    # call is offered no tool (see closing.py).
                    closed = True
                    messages.append(
                        {
                            "role": "user",
                            "content": time_closing_instruction(
                                query.prose_lang or query.lang
                            ),
                        }
                    )
                    logging.getLogger(__name__).warning(
                        json.dumps(
                            {
                                "event": "research_time_closing",
                                "remaining_seconds": round(remaining(), 1),
                                "tools_executed": result.tool_calls,
                            }
                        )
                    )
                if limits.code_mode and result.tool_calls and not told_to_conclude:
                    from services.orchestrator import turn_end

                    conclude = turn_end.told(
                        [
                            turn_end.cost(
                                result.cost,
                                model.estimate(messages).cost,
                                limits.cost,
                                round_cost,
                            ),
                            turn_end.Meter(
                                "time",
                                limits.wall_clock - remaining(),
                                limits.wall_clock,
                                cycle - examining,
                            ),
                            turn_end.Meter(
                                "step",
                                result.tool_calls,
                                limits.tool_calls,
                                round_calls,
                            ),
                            *(
                                [
                                    turn_end.Meter(
                                        "step",
                                        result.model_calls,
                                        limits.model_calls,
                                        1,
                                    )
                                ]
                                if limits.model_calls is not None
                                and isinstance(result, CodeResult)
                                else []
                            ),
                        ]
                    )
                    if conclude is not None:
                        told_to_conclude = True
                        messages.append({"role": "user", "content": conclude})
                prepare_context = getattr(type(model), "prepare_context", None)
                if prepare_context is not None:
                    await prepare_context(model, messages)
                if final_messages is not None:
                    messages.extend(dict(message) for message in final_messages)
                reserved = model.estimate(messages)
                reserve(reserved)
                if isinstance(result, CodeResult):
                    result.model_calls += 1
                call_started = last_call_started = clock()
                examining = 0.0
                answer_limit = (
                    answer_share(remaining(), recovery_seconds())
                    if not limits.code_mode and result.tool_calls
                    else None
                )
                try:
                    received = await invoke(
                        model.complete(
                            messages,
                            # A call that writes a requested file gets 240 s: the gateway
                            # gives a first attempt half of it, and a whole researched
                            # document needs more than 60 s (cut twice on staging,
                            # 2026-11-10; the retry then had no budget left).
                            min(
                                240 if getattr(model, "produces_files", False) else 120,
                                remaining(),
                            )
                            if limits.code_mode
                            else remaining()
                            if answer_limit is None
                            else answer_limit,
                        ),
                        answer_limit,
                    )
                except GatewayError as exc:
                    # The model sometimes reasons, then stops with neither text
                    # nor a tool call: the person read "the model service
                    # stopped" (staging 2026-12-23, 1 turn in 10). Asked once
                    # more, it answers; a second empty reply ends as before.
                    if (
                        exc.code != "empty_completion"
                        or empty_retried
                        or remaining() < 20
                    ):
                        raise
                    empty_retried = True
                    logging.getLogger(__name__).warning(
                        json.dumps({"event": "empty_reply_asked_again"})
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": "Your last reply came back empty. Write your "
                            "answer now; call a tool only if one is still needed.",
                        }
                    )
                    continue
                if not isinstance(received, Turn):
                    raise ValueError("invalid_model_response")
                turn = received
                if limits.code_mode:
                    # One line per Work model call: the time spent after a
                    # file was published could not be told from the tools
                    # (staging 2026-11-13). Duration and call count only.
                    logging.getLogger(__name__).warning(
                        json.dumps(
                            {
                                "event": "work_model_round",
                                "seconds": round(clock() - call_started, 1),
                                "calls": len(turn.calls),
                                "remaining_seconds": round(deadline - clock(), 1),
                            }
                        )
                    )
                    # What a publication needs to know before it refuses its
                    # file for a repair: the time the turn has left and what
                    # writing the file took (project_document_tools.repair_fits).
                    turn_time(tools, deadline - clock(), clock() - call_started)
                else:
                    logging.getLogger(__name__).warning(
                        json.dumps(
                            {
                                "event": "chat_model_round",
                                "seconds": round(clock() - call_started, 1),
                                "calls": len(turn.calls),
                                "remaining_seconds": round(deadline - clock(), 1),
                            }
                        )
                    )
                if turn.usage is not None:
                    if (
                        turn.usage.tokens > reserved.tokens
                        or turn.usage.cost > reserved.cost
                    ):
                        raise ValueError("provider_usage_exceeds_reservation")
                    result.tokens -= reserved.tokens - turn.usage.tokens
                    result.cost -= reserved.cost - turn.usage.cost
                if limits.code_mode:
                    round_cost = (
                        reserved.cost if turn.usage is None else turn.usage.cost
                    )
                    round_calls = len(turn.calls)
                    turn_budget(
                        tools,
                        limits.cost - result.cost,
                        reserved.cost if turn.usage is None else turn.usage.cost,
                        None
                        if limits.model_calls is None
                        or not isinstance(result, CodeResult)
                        else limits.model_calls - result.model_calls,
                    )
            from services.orchestrator.narration import (
                protocol_material,
                unfinished_announcement,
            )

            if turn.calls and protocol_material(turn.text):
                turn = Turn("", turn.calls, turn.usage)
            if not turn.calls:
                if not turn.text.strip():
                    raise ValueError("empty_model_response")
                from services.orchestrator.narration import raw_tool_call

                complete_text = (
                    turn.text if final_only else "".join([*answer_parts, turn.text])
                )
                declared = getattr(model, "tools", None)
                offered = {
                    str(function["name"])
                    for tool in (declared if isinstance(declared, list) else [])
                    if isinstance(tool, dict)
                    and isinstance(function := tool.get("function"), dict)
                    and isinstance(function.get("name"), str)
                }
                raw = raw_tool_call(complete_text, offered)
                if raw is not None:
                    name, arguments = raw
                    turn = Turn(
                        "",
                        (Call(f"raw-tool-{result.tool_calls + 1}", name, arguments),),
                        turn.usage,
                    )
                elif protocol_material(complete_text) or unfinished_announcement(
                    complete_text
                ):
                    if protocol_recovered or not retry_protocol:
                        raise Stop("protocol_completion_limit")
                    protocol_recovered = True
                    if protocol_material(complete_text) or final_only:
                        continuation_request = "Return only the bounded final answer. Do not include internal request scope, tool history, or tool-call JSON."
                    else:
                        # An announcement ("I will search ...") is not a result: the
                        # one continuation either does it with an offered tool or
                        # answers; the model decides, keeping a clarification only
                        # when an essential fact is missing.
                        messages.append({"role": "assistant", "content": turn.text})
                        continuation_request = (
                            "The last response announced an action without a result. "
                            "Do it now with an offered tool if one is needed, otherwise "
                            "return the final answer. If an essential fact is missing, "
                            "ask only for it. Do not include internal request scope, "
                            "tool history, or tool-call JSON."
                        )
                    messages.append({"role": "user", "content": continuation_request})
                    continue
                else:
                    from services.orchestrator.citation_cleanup import cleanup, hollow
                    from services.orchestrator.source_truth import (
                        without_unretrieved,
                        urls,
                    )
                    from services.orchestrator.link_requests import (
                        fallback_terms,
                        link_query,
                        unavailable,
                        instruction,
                        page_request,
                    )

                    cleaned = cleanup(
                        without_unretrieved(complete_text, retrieved | tool_urls)
                    )
                    from services.orchestrator import examiner_turn

                    guards_passed = False
                    if examine is not None and limits.code_mode:
                        # The examiner governs this turn (examiner_govern.py):
                        # after the turn's own guards, what is delivered is
                        # examined before the answer is accepted, and a check
                        # that failed goes back to the model for repair.
                        step = (
                            before_final(list(counts.elements()))
                            if before_final is not None
                            else None
                        )
                        if step is None:
                            examination_started = clock()
                            step, examination_cost = await examine(
                                complete_text,
                                list(counts.elements()),
                                deadline - clock(),
                            )
                            result.cost += examination_cost
                            examining += clock() - examination_started
                        if step is not None:
                            carried.asked = step
                            messages.append(
                                {"role": "assistant", "content": complete_text}
                            )
                            messages.append({"role": "user", "content": step})
                            answer_parts.clear()
                            continue
                        guards_passed = True
                    # While the examiner's evidence decides, the checks below
                    # stand aside (examiner_turn.governs).
                    governed = examiner_turn.governs()
                    # An answer that hands the person work the tools could do
                    # goes back once with that task (owner golden rule,
                    # 2026-12-21). Only after the turn has used a tool.
                    from services.orchestrator import handoff_review, waits_for_person

                    if (
                        not handoff_checked
                        and not governed
                        and not waits_for_person.waiting(tools)
                        and result.tool_calls
                        and offered
                        and handoff_review.enabled()
                        and deadline - clock() > handoff_review.MIN_REMAINING_SECONDS
                    ):
                        handoff_checked = True
                        asked, review_cost = await handoff_review.reviewed(
                            query.question,
                            complete_text,
                            sorted(offered),
                            handoff_review.calls(messages),
                        )
                        result.cost += review_cost
                        if asked is not None:
                            reviewed_answer = complete_text
                            messages.append(
                                {"role": "assistant", "content": complete_text}
                            )
                            messages.append(
                                {
                                    "role": "user",
                                    "content": asked,
                                }
                            )
                            answer_parts.clear()
                            continue
                    if (
                        limits.code_mode
                        and before_final is not None
                        and not guards_passed
                    ):
                        # A final answer the turn cannot accept yet (a requested
                        # run with nothing executed, a requested file still
                        # pending) goes back to the model with what it still has
                        # to do. Each tool call of the turn is named once per
                        # call: the guards tell progress from a repeated answer.
                        step = before_final(list(counts.elements()))
                        if step is not None:
                            carried.asked = step
                            messages.append(
                                {"role": "assistant", "content": complete_text}
                            )
                            messages.append({"role": "user", "content": step})
                            answer_parts.clear()
                            continue
                    if limits.code_mode and not numbers_checked and not governed:
                        # A Work answer whose numbers contradict the turn's own
                        # values (a calculation, a listed sum, the delivered
                        # file) goes back once with each gap (answer_numbers).
                        numbers_checked = True
                        gaps = await number_gaps(complete_text)
                        if gaps:
                            from services.orchestrator import number_provenance

                            reviewed_answer = complete_text
                            tracker = number_provenance.current.get()
                            number_review = (
                                complete_text,
                                getattr(tracker, "first_gaps", 0) or 0,
                                counts["publish_document"]
                                + counts["build_office_file"],
                            )
                            messages.append(
                                {"role": "assistant", "content": complete_text}
                            )
                            messages.append(
                                {
                                    "role": "user",
                                    "content": number_provenance.instruction(
                                        gaps, work=True
                                    ),
                                }
                            )
                            answer_parts.clear()
                            continue
                    if limits.code_mode and number_review is not None:
                        # A revision with more proven number gaps than the answer
                        # it replaces, while no file was published since, is worse:
                        # the first answer is kept (staging 383: 1 gap became 7).
                        from services.orchestrator import (
                            answer_numbers,
                            number_provenance,
                        )

                        first_answer, first_gaps, published = number_review
                        number_review = None
                        tracker = number_provenance.current.get()
                        if (
                            tracker is not None
                            and counts["publish_document"] + counts["build_office_file"]
                            == published
                        ):
                            conversation = [
                                str(m.get("content", "")) for m in history or []
                            ]
                            after = answer_numbers.checked(
                                tracker, complete_text, [*conversation, query.question]
                            )
                            if len(after) > first_gaps:
                                logging.getLogger(__name__).info(
                                    json.dumps(
                                        {
                                            "event": "number_revision_discarded",
                                            "gaps_before": first_gaps,
                                            "gaps_after": len(after),
                                        }
                                    )
                                )
                                complete_text = first_answer
                    if limits.code_mode:
                        # Work preserves its prose when no external URL needs
                        # filtering; otherwise it removes only that URL.
                        result.text = (
                            cleaned
                            if urls(complete_text) - retrieved - tool_urls
                            else complete_text
                        )
                        if closing_given and not governed:
                            # The answer of a published file never tells the
                            # corrections of the turn (work_closing).
                            from services.orchestrator.work_closing import (
                                without_fix_narration,
                            )

                            result.text = without_fix_narration(
                                result.text, query.question
                            )
                            # Figures and status of the file are the code's:
                            # a statement the built file contradicts goes.
                            from services.orchestrator import file_claims

                            result.text, _ = file_claims.held_to_file(
                                result.text,
                                file_claims.figures_of(tools),
                                query.lang,
                                asked=file_claims.asked_figures(tools),
                            )
                            # What code measured as unmet is said, whatever
                            # the writer left out or the check above removed.
                            result.text = file_claims.with_unmet(
                                result.text, tools, query.lang
                            )
                            if getattr(tools, "file_unverified", False):
                                result.text = (
                                    file_claims.without_unproven_status(result.text)
                                    or result.text
                                )
                        result.state = "done"
                        setattr(result, "tool_urls", tool_urls)
                        return result
                    if page_request(
                        query.question,
                        tuple(str(m.get("content", "")) for m in (history or [])),
                    ) and (
                        hollow(complete_text, cleaned)
                        or not urls(cleaned).intersection(retrieved)
                    ):
                        terms = link_query(
                            query.question,
                            tuple(str(m.get("content", "")) for m in (history or [])),
                        )
                        if not links_recovered and not counts["web_search"]:
                            links_recovered = True
                            logging.getLogger(__name__).info(
                                "citation_guard_recovery search_attempt=1"
                            )
                            initial_calls = (
                                Call(
                                    "recover-links",
                                    "web_search",
                                    json.dumps({"query": terms, "lang": query.lang}),
                                ),
                            )
                            answer_parts.clear()
                            messages.append(
                                {"role": "system", "content": instruction()}
                            )
                            continue
                        # Owner decision 2026-12-08: a failed link search
                        # stops the turn and says so (never an answer from
                        # memory); the message no longer echoes the request.
                        complete_text = unavailable(
                            fallback_terms(
                                query.question,
                                tuple(
                                    str(m.get("content", "")) for m in (history or [])
                                ),
                            ),
                            query.lang,
                        )
                    result.text, result.state = complete_text, "done"
                    return result
            # Browser rendering retains interrupted prose. API clients receive
            # that narration as metadata, separate from the final answer.
            if include_intermediate:
                answer_parts.append(turn.text)
            elif turn.text:
                from services.orchestrator.stream_client import sink_context

                sink = sink_context.get()
                if sink:
                    await sink({"phase": "intermediate_narration", "text": turn.text})
            # In the chat a quota note is the last tool exchange: the model must now
            # answer. In Work it still has to write and publish the file it was
            # asked for (a researched note stopped here before its publication,
            # staging 2026-11-11): only more research is refused, below.
            if (quota_recovered or closed) and not limits.code_mode:
                raise Stop(STEP_LIMIT_CODE)
            messages.append(
                {
                    "role": "assistant",
                    "content": turn.text,
                    "tool_calls": [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {"name": c.name, "arguments": c.arguments},
                        }
                        for c in turn.calls
                    ],
                }
            )
            pending_calls = list(turn.calls)
            retried = False
            # The tools of this batch that ran, with their results, for after_tools.
            executed: list[tuple[str, Message]] = []
            for call in pending_calls:
                if call not in turn.calls:
                    messages.append(
                        {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": call.id,
                                    "type": "function",
                                    "function": {
                                        "name": call.name,
                                        "arguments": call.arguments,
                                    },
                                }
                            ],
                        }
                    )
                result.state = "tool"
                remaining()
                try:
                    canonical = json.dumps(json.loads(call.arguments), sort_keys=True)
                except json.JSONDecodeError:
                    canonical = call.arguments
                consecutive = previous_call == (call.name, canonical)
                previous_call = call.name, canonical
                plan_repeats = (
                    plan_repeats + 1
                    if consecutive and call.name == "update_plan"
                    else 0
                )
                if (
                    call.name == "update_plan"
                    and last_plan is not None
                    and last_plan[0] == canonical
                ):
                    # Only reuse a successfully executed plan. Status/text changes
                    # still cross validation and persist as a new execution step.
                    acknowledgement: Message = dict(last_plan[1], unchanged=True)
                    if consecutive:
                        acknowledgement["next_step"] = (
                            "Act on the plan. Execute the next pending step or provide the requested answer."
                            if plan_repeats < 2 or not limits.code_mode
                            else PLAN_FINAL
                        )
                    if references is not None:
                        await references.retain(call, acknowledgement, messages)
                    else:
                        messages.append(
                            dict(
                                role="tool",
                                tool_call_id=call.id,
                                content=json.dumps(acknowledgement),
                            )
                        )
                    result.trace.append(
                        dict(
                            tool=call.name,
                            arguments=call.arguments,
                            output=acknowledgement,
                            reused=True,
                        )
                    )
                    if limits.code_mode and plan_repeats >= PLAN_REPEATS:
                        # Staging -163: after its file was published with a
                        # gap, a turn sent the same plan again and again (its
                        # check step cannot be marked done by the model) until
                        # the step limit, and the person read that the work
                        # did not complete while the file was updated.
                        logging.getLogger(__name__).warning(
                            "work_plan_repeats_stopped repeats=%d closing=%s",
                            plan_repeats,
                            closing_given,
                        )
                        if not closing_given:
                            # Named by what it is: as a step limit, which it
                            # is not, it was recorded as "other".
                            raise Stop("loop_detected")
                        result.text = "".join(answer_parts).strip() or (
                            PLAN_DELIVERED.get(query.lang, PLAN_DELIVERED["en"])
                        )
                        result.state = "done"
                        setattr(result, "tool_urls", tool_urls)
                        return result
                    continue
                if limit_refusal is not None and call.name in SEARCH_TOOLS:
                    # The search limit was reached earlier in this turn: the same
                    # refusal again, without another request or reservation.
                    if references is not None:
                        await references.retain(call, dict(limit_refusal), messages)
                    else:
                        messages.append(
                            dict(
                                role="tool",
                                tool_call_id=call.id,
                                content=json.dumps(limit_refusal, ensure_ascii=False),
                            )
                        )
                    result.trace.append(
                        dict(
                            tool=call.name,
                            arguments=call.arguments,
                            output=dict(limit_refusal),
                            reused=True,
                        )
                    )
                    continue
                quota = (
                    "tool_calls"
                    if result.tool_calls >= limits.tool_calls
                    else "search_limit"
                    if call.name in {"web_search", "web_images"}
                    and counts["web_search"] >= 3
                    else "fetch_limit"
                    if call.name == "web_fetch" and counts[call.name] >= 8
                    else ""
                )
                if (
                    quota
                    and limits.profile
                    # In Work the step ceiling stays a hard stop; a research quota is
                    # told to the model, as in the chat, so that it writes with what
                    # it has (a researched note died here, staging 2026-11-10). The
                    # chat is told once. Work is told each time: its research is
                    # over, the work is not. Counted, the fifth call ended a turn
                    # with ten minutes left and nothing made. Its model calls, its
                    # cost and its time still bound it.
                    and (
                        (limits.code_mode and quota != "tool_calls")
                        or (not limits.code_mode and not quota_recovered)
                    )
                ):
                    quota_recovered = True
                    spend = (
                        getattr(getattr(tools, "selection", None), "spend", None)
                        if limits.code_mode
                        else None
                    )
                    hand_back = (
                        spend("web_fetch" if quota == "fetch_limit" else "web_search")
                        if callable(spend)
                        else None
                    )
                    executed_counts = {
                        "searches": counts["web_search"],
                        "fetches": counts["web_fetch"],
                        "tools": result.tool_calls,
                    }
                    # In Work only this call is refused: the others of the same
                    # step are not research.
                    for denied in (
                        [call]
                        if limits.code_mode
                        else pending_calls[pending_calls.index(call) :]
                    ):
                        # The cause in words, so that the model repeats it as
                        # it is: a step limit of this answer, never a quota (D5).
                        denial: Message = {
                            **step_limit_result(quota, executed_counts),
                            "tools_executed": result.tool_calls,
                            "tool_limit": limits.tool_calls,
                            "searches_executed": counts["web_search"],
                            "search_limit": 3,
                            "fetches_executed": counts["web_fetch"],
                            "fetch_limit": 8,
                        }
                        if hand_back is not None:
                            denial["next_step"] = hand_back
                        if references is not None:
                            await references.retain(denied, denial, messages)
                        else:
                            messages.append(
                                dict(
                                    role="tool",
                                    tool_call_id=denied.id,
                                    content=json.dumps(denial),
                                )
                            )
                    if not limits.code_mode and not closed:
                        # The chat writes its answer now, told what the limit is
                        # and how to name it (closing.py), like a search limit.
                        closed = True
                        messages.append(
                            {
                                "role": "user",
                                "content": step_closing_instruction(
                                    quota,
                                    executed_counts,
                                    query.prose_lang or query.lang,
                                ),
                            }
                        )
                    logging.getLogger(__name__).info(
                        json.dumps(
                            {
                                "event": STEP_LIMIT_CODE,
                                "reason": quota,
                                "executed": result.tool_calls,
                                "searches": counts["web_search"],
                                "search_limit": 3,
                                "fetches": counts["web_fetch"],
                                "fetch_limit": 8,
                                "tool_limit": limits.tool_calls,
                            }
                        )
                    )
                    if limits.code_mode:
                        continue
                    break
                if result.tool_calls >= limits.tool_calls:
                    record_limit(
                        {
                            "kind": "tool_calls",
                            "measured": result.tool_calls,
                            "limit": limits.tool_calls,
                            "unit": "steps",
                        }
                    )
                    raise Stop("tool_calls")
                if (
                    call.name in {"web_search", "web_images"}
                    and counts["web_search"] >= 3
                ):
                    raise Stop("search_limit")
                if call.name == "web_fetch" and counts[call.name] >= 8:
                    raise Stop("fetch_limit")
                recent.append((call.name, canonical))
                if (
                    closes_on_limit
                    and not planned
                    and call in turn.calls
                    and len(recent) >= 2
                    and recent[-1] == recent[-2]
                ):
                    # Chat: the model asked for the same call as the previous
                    # one. A third time in a row closes the research; the answer
                    # is then written from what is there (close_after_stop).
                    # Calls planned by code (page reads after a search, link
                    # recovery, retries) are not the model repeating itself.
                    key = call.name, canonical
                    if (
                        len(recent) >= REPEAT_LIMIT
                        and len(set(recent[-REPEAT_LIMIT:])) == 1
                    ):
                        repeated_tool = call.name
                        raise Stop("loop_detected")
                    previous_output = outputs.get(key)
                    if (
                        previous_output is not None
                        and previous_output.get("error") in TRANSIENT_ERRORS
                        and key not in rerun
                    ):
                        # A failure a second attempt may cure runs once more.
                        rerun.add(key)
                    else:
                        repeat = repeated_call_result(previous_output)
                        if references is not None:
                            await references.retain(call, repeat, messages)
                        else:
                            messages.append(
                                dict(
                                    role="tool",
                                    tool_call_id=call.id,
                                    content=json.dumps(repeat, ensure_ascii=False),
                                )
                            )
                        result.trace.append(
                            dict(
                                tool=call.name,
                                arguments=call.arguments,
                                output=repeat,
                                reused=True,
                            )
                        )
                        logging.getLogger(__name__).warning(
                            json.dumps(
                                {"event": "repeated_call_reused", "tool": call.name}
                            )
                        )
                        continue
                elif len(recent) >= 3 and recent[-1] == recent[-2] == recent[-3]:
                    if (call.name, canonical) in nudged:
                        raise Stop("loop_detected")
                    # Third identical call in a row: answer it once without running
                    # it, so the model can change course; a fourth one stops.
                    nudged.add((call.name, canonical))
                    nudge: Message = {
                        "error": "repeated_call",
                        "message": (
                            "This exact call was already made twice in a row and its "
                            "result will not change. Use the previous result, or change "
                            "the arguments (for edit_file, read the file again and copy "
                            "old_text exactly). Repeating it again stops the turn."
                        ),
                    }
                    last = result.trace[-1] if result.trace else {}
                    if last.get("tool") == call.name:
                        previous = json.dumps(last.get("output"), ensure_ascii=False)
                        if len(previous) <= 4000:
                            nudge["previous_result"] = last.get("output")
                    if references is not None:
                        await references.retain(call, nudge, messages)
                    else:
                        messages.append(
                            dict(
                                role="tool",
                                tool_call_id=call.id,
                                content=json.dumps(nudge),
                            )
                        )
                    result.trace.append(
                        dict(
                            tool=call.name,
                            arguments=call.arguments,
                            output=nudge,
                            reused=True,
                        )
                    )
                    logging.getLogger(__name__).info(
                        json.dumps({"event": "repeated_call_nudge", "tool": call.name})
                    )
                    continue
                reserve(tools.estimate(call))
                result.tool_calls += 1
                counts["web_search" if call.name == "web_images" else call.name] += 1
                tool_started = clock()
                if initial_tool_results is not None and call.id in initial_tool_results:
                    output: Message = initial_tool_results.pop(call.id)
                else:
                    output = cast(
                        Message,
                        await invoke(
                            references.reopen(call)
                            if references is not None and call.name == "reopen_result"
                            else tools.execute(
                                call,
                                min(
                                    (LONG_TOOL_SECONDS.get(call.name, 125))
                                    if limits.code_mode
                                    else 15,
                                    remaining(),
                                ),
                            )
                        ),
                    )
                if not isinstance(output, dict):
                    raise ValueError("invalid_tool_response")
                if limits.code_mode:
                    # Work results are evidence for the answer's numbers; the
                    # chat's own tools record theirs (chat_pipeline).
                    from services.orchestrator import number_provenance

                    number_provenance.observe(output)
                    # Work steps are not in the interaction record: a looping turn
                    # (staging 2026-11-13, 21 calls to the wall clock) could not
                    # be read. Tool name, outcome code and duration only.
                    code = output.get("error")
                    logging.getLogger(__name__).warning(
                        json.dumps(
                            {
                                "event": "work_tool",
                                "tool": call.name,
                                # A code, never a message that could quote content.
                                "error": code
                                if isinstance(code, str)
                                and re.fullmatch(r"[a-z_]{1,40}", code)
                                else (None if code is None else "other"),
                                # For "other": the first word of the message
                                # (deliverable_check, expectations, path_conflict,
                                # document...), never the content it may quote.
                                "detail": error_word(code),
                                "seconds": round(clock() - tool_started, 1),
                            }
                        )
                    )
                same_failures = 0
                if failures is not None:
                    # The hand-back needs the tool's declaration and what else
                    # can be called; a call that did not fail does not.
                    failing = "error" in output
                    output, same_failures = failures.record(
                        call.name,
                        output,
                        arguments=canonical,
                        affordable=lambda: round_affordable(tools),
                        schema=declared_tools(tools, model).get(call.name)
                        if failing
                        else None,
                        alternatives=offered_now(tools, model) if failing else None,
                    )
                if call.name == "update_plan" and "error" not in output:
                    last_plan = canonical, dict(output)
                from services.orchestrator.source_truth import tool_result_urls

                tool_urls.update(tool_result_urls(output))
                if (
                    retry_web
                    and not retried
                    and call.name == "web_search"
                    and output.get("error") in {"timeout", "search_unavailable"}
                ):
                    arguments = json.loads(call.arguments)
                    arguments["query"] = str(arguments["query"]) + " official source"
                    retry = Call(
                        call.id + "-retry",
                        call.name,
                        json.dumps(arguments, ensure_ascii=False),
                    )
                    pending_calls.append(retry)
                    retried = True
                if call.name in {"web_search", "web_fetch"} and "error" not in output:
                    data = output.get("data", output)
                    if isinstance(data, dict):
                        if isinstance(data.get("url"), str):
                            retrieved.add(str(data["url"]))
                        rows = data.get("results")
                        if isinstance(rows, list):
                            retrieved.update(
                                str(row["link"])
                                for row in rows
                                if isinstance(row, dict)
                                and isinstance(row.get("link"), str)
                            )
                if (
                    call.name == "web_search"
                    and not counts["web_fetch"]
                    and "error" not in output
                ):
                    from services.orchestrator.search_policy import requested_page_read

                    data = output.get("data", output)
                    rows = data.get("results") if isinstance(data, dict) else None
                    if requested_page_read(
                        query.question,
                        tuple(str(m.get("content", "")) for m in (history or [])),
                    ) and isinstance(rows, list):
                        from services.orchestrator.link_requests import page_request

                        reads: list[Call] = list(initial_calls)
                        for row in rows:
                            if len(reads) >= 3:
                                break
                            if isinstance(row, dict) and isinstance(
                                row.get("link"), str
                            ):
                                reads.append(
                                    Call(
                                        call.id
                                        + "-read"
                                        + (str(len(reads)) if reads else ""),
                                        "web_fetch",
                                        json.dumps(
                                            {
                                                "url": row["link"],
                                                "query": query.question,
                                            }
                                        ),
                                    )
                                )
                                if len(reads) >= (
                                    3
                                    if page_request(
                                        query.question,
                                        tuple(
                                            str(m.get("content", ""))
                                            for m in (history or [])
                                        ),
                                    )
                                    else 1
                                ):
                                    break
                        initial_calls = tuple(reads)
                event: Message = {
                    "tool": call.name,
                    "arguments": call.arguments,
                    "output": output,
                }
                result.trace.append(event)
                if closes_on_limit:
                    outputs[(call.name, canonical)] = output
                logging.getLogger(__name__).info(
                    json.dumps(
                        {
                            "event": "tool_finished",
                            "tool": call.name,
                            "count": result.tool_calls,
                        }
                    )
                )
                if references is not None:
                    await references.retain(call, output, messages)
                else:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": json.dumps(output, ensure_ascii=False),
                        }
                    )
                executed.append((call.name, output))
                if closes_on_limit and limit_refusal is None and limit_code(output):
                    limit_refusal = dict(output)
                if same_failures:
                    logging.getLogger(__name__).info(
                        json.dumps(
                            {
                                "event": "repeated_tool_failure",
                                "tool": call.name,
                                "count": same_failures,
                                "reason": failures.stop_reason
                                if failures is not None
                                else "",
                            }
                        )
                    )
                    record_limit(
                        {
                            "kind": STOP_REASON,
                            "measured": same_failures,
                            "limit": SAME_FAILURE_STOP,
                            "unit": "calls",
                        }
                    )
                    raise Stop(STOP_REASON)
                if call.name in terminal_tools and "error" not in output:
                    result.text = (
                        next(
                            (part for part in reversed(answer_parts) if part.strip()),
                            "",
                        )
                        if final_only
                        else "".join(answer_parts)
                    )
                    result.state = "done"
                    return result
                question = output.get("approval_question")
                if output.get("state") == "awaiting_approval" and isinstance(
                    question, str
                ):
                    # A question asked in the conversation, written by code: it
                    # is the answer. A lowercase "waiting for your approval"
                    # line above it said the same twice (staging 2026-11-14).
                    result.text = question
                    result.state = "done"
                    return result
                if output.get("state") == "awaiting_approval":
                    try:
                        arguments = json.loads(call.arguments)
                        command = str(arguments.get("command", "the requested command"))
                        target = str(
                            output.get(
                                "target_name", arguments.get("target", "the target")
                            )
                        )
                    except (TypeError, ValueError):
                        command, target = "the requested command", "the target"
                    from packages.addressing import addressed

                    waiting = APPROVAL_WAITING.get(query.lang, APPROVAL_WAITING["en"])
                    result.text = addressed(waiting, query.lang).format(
                        command=command, target=target
                    )
                    result.state = "done"
                    return result
            # After every result of the batch, before the next model call: an
            # instruction the turn adds once these results are in (work_closing.py).
            if after_tools is not None and executed:
                step = after_tools(executed)
                if step is not None:
                    closing_given = carried.closing_given = True
                    carried.asked = step
                    messages.append({"role": "user", "content": step})
    except Stop as exc:
        if reviewed_answer is not None:
            # The round the review asked for ran out of budget or time: the
            # answer it reviewed is still a complete answer (staging 341: a
            # cost stop reached the person as an internal error).
            result.state, result.reason, result.text = "done", "", reviewed_answer
            return result
        result.reason = str(exc)
        if (
            closes_on_limit
            and result.reason in STOP_CATEGORIES
            and await close_after_stop(result.reason)
        ):
            return result
    except ValidationError as exc:
        result.state, result.reason, result.text = (
            "stopped",
            "provider_error",
            describe_validation(exc),
        )
        return result
    except LimitError as exc:
        result.state, result.reason, result.text = "stopped", exc.code, exc.detail
        return result
    except GatewayError as exc:
        if exc.code != "cost_budget" or not limits.code_mode:
            raise
        result.reason = "cost"
    except PublicFailure:
        raise
    except (ValueError, RuntimeError, OSError) as exc:
        if reviewed_answer is not None:
            result.state, result.reason, result.text = "done", "", reviewed_answer
            return result
        # Our own gateway refused the call it was given: no model service was asked.
        result.reason = (
            OWN_REFUSAL
            if limits.code_mode and getattr(exc, "code", None) == "invalid_input"
            else "provider_error"
        )
    result.state = "stopped"
    result.text = (
        f"Explicit stop: {result.reason}. Tools executed: {result.tool_calls}; limit {limits.tool_calls}. "
        f"Tokens reserved: {result.tokens}; limit {limits.tokens}. "
        f"Cost reserved: {result.cost} EUR; limit {limits.cost} EUR. "
        f"Elapsed: {max(0, clock() - (deadline - limits.wall_clock)):.3f} seconds; "
        f"limit {limits.wall_clock:.3f} seconds. "
        f"Searches: {counts['web_search']}; limit 3. Fetches: {counts['web_fetch']}; limit 8."
    )
    if links_recovered:
        from services.orchestrator.link_requests import fallback_terms, unavailable

        result.text = (
            unavailable(
                fallback_terms(
                    query.question,
                    tuple(str(m.get("content", "")) for m in (history or [])),
                ),
                query.lang,
            )
            + "\n\n"
            + result.text
        )
    if isinstance(result, CodeResult) and result.limit_stop:
        result.text += (
            " Required/measured "
            f"{display_limit_value(result.limit_stop['measured'])} "
            f"{result.limit_stop['unit']}; limit "
            f"{display_limit_value(result.limit_stop['limit'])} "
            f"{result.limit_stop['unit']}."
        )
    logging.getLogger(__name__).info(
        json.dumps(
            {
                "event": "request_stopped",
                "reason": result.reason,
                "tokens_reserved": result.tokens,
                "cost_reserved": str(result.cost),
            }
        )
    )
    return result


def offered_tools(model: object) -> set[str]:
    """The tool names the model declares (GatewayModel.tools), if any."""
    declared = getattr(model, "tools", None)
    return {
        str(function["name"])
        for tool in (declared if isinstance(declared, list) else [])
        if isinstance(tool, dict)
        and isinstance(function := tool.get("function"), dict)
        and isinstance(function.get("name"), str)
    }


def answer_missing_calls(messages: list[Message]) -> None:
    """Give every call of the last tool batch a result before a closing call.

    A stop raised in the middle of a batch leaves its later calls unanswered, and
    a provider refuses a conversation with a call that has no result.
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        calls = message.get("tool_calls")
        if message.get("role") != "assistant" or not isinstance(calls, list):
            continue
        answered = {
            m.get("tool_call_id")
            for m in messages[index + 1 :]
            if m.get("role") == "tool"
        }
        for call in calls:
            if isinstance(call, dict) and call.get("id") not in answered:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": json.dumps(
                            {
                                "error": "not_run",
                                "message": "Not run: the research of this answer is closed.",
                            }
                        ),
                    }
                )
        return


def display_limit_value(value: object) -> str:
    """Format limit diagnostics for people, without scientific notation."""
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)
