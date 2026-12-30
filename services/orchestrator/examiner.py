"""The examiner: a delivered result is presumed NOT done until proven.

1. An exam is written from the person's messages alone, before and without
   seeing the work, then audited against the person's words by a second model
   (write_exam).
2. When the turn ends, code describes every delivered file without judging it
   (examiner_observe.observe: the observation). The files the person provided
   to the work are read too, as given data in a section of their own
   (Material): the exam writer knows them by name only, the judge and the
   second reader read their text, bounded, and nobody judges them.
3. A model of another family than the writer judges each check of the exam by
   reading the observation; it may use the files through instruments, by
   structured actions only (a workbook what-if, steps on a web page, a look at
   one picture or rendered page, a part of a text file), and gives per check
   proven, failed or not_proven with its evidence (judge). A judge that
   reaches its last round, or the last call its time affords, without having
   concluded is asked for its verdicts alone, on what it has gathered.
4. Every failure is read again by a second reader, who can confirm it or cast
   doubt on it and can never turn it into a proof: confirmed, the check is
   failed; overturned or unclear (or a second reading that could not be
   made), the check is not_proven and disputed (Verdict.disputed), with the
   judge's evidence and the second reader's reason both kept. Measured on the
   product's first governed turns: the second reader confirmed 13 failures
   and overturned 2, both real failures.
5. A check that could not run is not_proven, never proven: a refused or failed
   model call, an instrument that is not available, a privacy level that
   allows no independent model. A call that failed is made once more when
   its caller still has the time the failed attempt took (_ask); one whose
   answer reached its output limit (OutputCut) is not made again as it was:
   the second attempt runs without the model's own reasoning, with the whole
   room for the answer. The judge may settle checks in any round: what is
   settled stays when a later round cannot be made, and a round asked again
   reads only the checks still open, with what its actions already returned.

Overall (overall): failed when a critical check failed or nothing was
delivered although a deliverable was asked; partial when a non-critical check
failed, a critical one is not proven or any check is disputed; proven
otherwise. Two more states say
that nothing was judged: not_proven (no exam could be written) and
not_applicable (no file was asked and none delivered: lot 1 examines files).
The exam's checks about the written reply are judged apart, on the reply's
own text (judge_answer), and never enter this state.

This module holds the logic and nothing of a turn's plumbing. It talks to the
outside through two interfaces, ModelCaller and Instruments; the product's
own are in examiner_turn.py. Offline, on a folder of files and a list of
messages, with your own implementations of the two interfaces:

    from services.orchestrator import examiner
    result = asyncio.run(examiner.examine(
        ["first message of the person", "second message"],
        examiner.files_from_folder("/path/to/delivered"),
        my_model,          # examiner.ModelCaller
        my_instruments,    # examiner.Instruments
    ))
    print(result.state, examiner.counts(result))
    json.dumps(result.record(), ensure_ascii=False)

Sources of the method: an exam fixed before the work is seen follows the
separation of test writing from implementation (test-first acceptance
criteria); judging on tool output rather than on the writer's own belief
follows CRITIC (Gou et al. 2024); the second reader of a failure follows the
screen-then-confirm cascade already used for source faithfulness
(source_faithfulness.py).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
import io
import json
from pathlib import Path, PurePosixPath
import time
from typing import Any, Literal, Protocol, cast, get_args

Status = Literal["proven", "failed", "not_proven"]
State = Literal["proven", "partial", "failed", "not_proven", "not_applicable"]
Role = Literal["exam", "audit", "judge", "confirm", "look"]
Decision = Literal["confirmed", "overturned", "unclear"]
# The actions a judge may make, one per round.
Action = Literal["what_if", "app", "look", "read"]
STATUSES = get_args(Status)
DECISIONS = get_args(Decision)
ACTIONS = get_args(Action)

# Rounds of the judge: each action and the final verdicts take one.
ROUNDS = 12
MAX_CHECKS = 10
# The person's messages the exam is written from: the latest ones, each bounded.
MAX_MESSAGES = 30
MESSAGE_CHARACTERS = 8000
EXAM_TOKENS = 6000
JUDGE_TOKENS = 6000
CONFIRM_TOKENS = 3000
LOOK_TOKENS = 900
# One model call never waits longer; the whole judgement has its own deadline.
CALL_SECONDS = 120.0
# The time an exam has to be written and audited, its second attempts included.
EXAM_SECONDS = CALL_SECONDS * 2
# A call that failed is made once more when the caller still has this long,
# and as long as the failed attempt took (less when the second attempt has
# less to do): an attempt that used most of its caller's time is not followed
# by one that cannot finish, what is settled is concluded at once.
RETRY_SECONDS = 20.0
# The output room of a second attempt made because the first one ran out of
# it: the most the gateway gives a call that writes no file.
WHOLE_TOKENS = 6000
# The reason of a result that only restates what earlier turns left: nothing
# new was delivered, and the latest message asks for no file.
STANDING_RESULT = "standing_result"
# The reason of a result when nothing exists to examine and no file is asked.
NOTHING_TO_EXAMINE = "nothing_to_examine"
# Kept of the judgement's time for the second reading of its failures.
CONFIRM_RESERVE_SECONDS = 30.0
ACTION_SECONDS = 90.0
JUDGE_SECONDS = 900.0
OBSERVE_SECONDS = 120.0
# What an action returns to the judge, and what is kept of texts in the record.
OUTPUT_CHARACTERS = 6000
EVIDENCE_CHARACTERS = 500
REASON_CHARACTERS = 400
SUMMARY_CHARACTERS = 600
CONFIRM_OUTPUT_CHARACTERS = 6000
MAX_EDITS = 50
MAX_READS = 50
MAX_STEPS = 30
# The longer side of a picture shown to the vision role.
LOOK_SIDE = 1400
# What a picture may weigh in the request of a look: the gateway takes 800,000 bytes,
# base64 and the question included.
LOOK_BYTES = 560_000

EXAM_SYS = """You are an independent examiner. A person sent the messages below to an assistant. You do NOT see \
the assistant's work and you never will while writing: you write, from the person's words alone, the exam that the \
delivered result must pass for the person to have what they asked.

Reply with one JSON object:
{"checks": [{"id": "C1", "statement": "...", "kind": "computed|behaviour|look|presence", "on": "file|answer",
             "expected": "...", "critical": true, "turn": 1}],
 "awaits_file": true}

What a check is:
- A check states what must be TRUE FOR THE PERSON, never how the result is organised. Never expect a sheet name, a
  label, a heading, a cell position, a file name, an HTML element, a wording or a layout unless the person literally
  gave it. "Twelve months" is met by twelve sheets, twelve columns or twelve blocks alike; "a call to action" is met
  by any slide that calls to action, whatever its title; spelling, accents, case and language of labels never
  matter unless the person gave the exact text.
- Every value, count, period, exclusion or exact text the person GAVE becomes a check with its exact expected value.
  Results that follow from the given data (totals, balances, differences) are computed by you: show the arithmetic
  in "expected". A computed expectation respects the nature of the quantity and the situation: things counted whole
  are whole numbers, rounded as the situation requires (up when a threshold must be reached); money goes to the
  currency's unit of account; a rate keeps the precision the person used. When two results are defensible,
  "expected" names both as acceptable instead of one.
- Where the person left freedom (example data of the assistant's choice), expect no specific value: check internal
  consistency (each total equals the sum of its parts; the overall total counts every period once).
- When the result is meant to be used, add behaviour checks about the outcome: in a workbook asked "with
  formulas", raising one input by 100 moves the totals that depend on it by exactly 100; an application does what
  was asked when a person operates it (add, tick, reload and find the data again, ...).
- "Nothing else" requests ("no other item", "only these texts") are checks.
- A delivery format (xlsx, png, zip, one file) is a check only if the person asked for it.
- "on": "file" for what a delivered file must be or do; "answer" for what the written reply must say.
- "critical": true only when failing it means the person did not get what they asked: a wrong central figure, a
  given value ignored, the main deliverable missing or unusable. Secondary points are not critical.
- With several messages the exam targets the state after the LAST one; a later message may cancel an earlier
  requirement. "turn" is the message a check stems from.
- Take the weakest reading the words support. A word naming a property ("a list with dates") requires that each
  item has that property, not that it can be edited, sorted or filtered afterwards; a requirement the person did not
  voice is not part of the exam, however natural it would be in a good product.
- "awaits_file": true when, after the LAST message, the person is waiting for a file to be delivered or changed
  in reply to it: a new request, a correction, or a message that only asks to continue, resume, redo or finish work
  asked in an earlier message. false when the last message only expects a written answer.
- At most 10 checks, the ones that matter, each verifiable on its own, written in the person's language."""

AUDIT_SYS = """An examiner drafted an exam from a person's messages to an assistant, without seeing the \
assistant's work. You audit the draft against the person's words, before anything is graded.

For each check decide: keep it, reword it, or drop it.
- Drop or reword whatever the person did not state or strictly imply: a stronger reading than the words support
  (a property that must also be editable, sortable, filterable...), a form the person never gave (names, labels,
  layout, element types, file names, wording, language), a taste, a best practice, an extra wish.
- A check that mixes a stated requirement with an unstated one is reworded to the stated part only.
- "critical" stays true only when failing the check means the person did not get what they asked.
- Recompute each expected value from the person's data and correct it when it is wrong, impossible for the kind of
  quantity (a fraction of a thing counted whole, less than the currency's unit of account) or stricter than the
  words (one rounding or one form imposed where several are defensible): "expected" then names every acceptable one.
- Add nothing, unless a value, count or exclusion the person literally gave is missing from the draft.

Reply with one JSON object {"checks": [...]} holding the final checks, same fields as the draft, ids kept."""

# The instructions of the judge, in two parts: the action that reads a text
# file (READ_ACTION) is described between them, with the other actions, only
# when such a file is delivered that the observation does not show whole. A
# judge told of it without anything to read spends its rounds on the source
# of files it must use.
_GRADE_ACTIONS = """You grade delivered files against an exam, as a careful human tester would: you open the \
files, read what is really in them, use them, and only then judge. The exam was written from the person's request \
before the work existed. You first receive an OBSERVATION: a faithful description of every delivered file (all \
cells with formulas and results recomputed by an office engine, slide and document text, what a web page shows in \
a real browser, test runs). Read it in full before anything else. Then you work in rounds, one JSON object per round:

{"what_if": {"file": "<delivered workbook>", "set": [{"sheet": "<sheet name>", "cell": "B2", "value": 1300}],
             "read": ["<sheet name>!B7", "<sheet name>!B2:B9"]}}
   changes typed cells in a COPY of a delivered workbook, recalculates the copy with an office engine and returns
   every formula result that changed (before and after), how many did not change, and the cells you asked to read
   (before and after). The delivered file itself is never changed. Use it for behaviour checks: change one typed
   input, compare the dependent totals before and after.
{"app": {"file": "<delivered web page>", "steps": [{"action": "set", "target": "<label, placeholder, visible text
             or CSS selector of the element>", "value": "..."}, {"action": "click", "target": "..."},
             {"action": "key", "target": "...", "value": "Enter"}, {"action": "reload"}]}}
   OPERATES a delivered web page in a real browser without network, from a fresh load: runs the steps in order and
   returns, for each step, what it changed since the step before it (lines of the visible text added, removed or
   changed, field values, stored data), then the visible text, the field values and the stored data after the last
   step, with page errors and dialogs. Stored data survives a reload step. Use the fields and texts listed in the
   observation.
{"look": {"file": "<delivered file>", "page": 1, "question": "..."}}  a vision model looks at one delivered image, or
   at one rendered page of a delivered document, deck, workbook or PDF ("page" counts from 1), and answers a precise
   question. One aspect per question.
"""
READ_ACTION = """{"read": {"file": "<delivered text or source file>", "from": 120, "to": 240}}  returns these lines (counted from 1) of
   a delivered text or source file that the observation shows only in part, with their numbers.
   {"read": {"file": "...", "find": "<exact text>"}} returns the lines that hold this text, to know where to read. Use
   it when a check depends on a part of such a file that is not shown. It never opens a web page, a workbook, a
   document or an image: these are judged by using them, with the actions above.
"""
_GRADE_VERDICTS = """{"verdicts": [{"id": "C1", "status": "proven|failed|not_proven", "evidence": "..."}], "summary": "..."}  ends.
A round that makes an action may also carry "verdicts" for the checks you have already settled: they are kept if a
later round cannot be made.

How to judge:
- Judge the outcome for the person, by reading the observation with understanding, not by searching for words.
  Labels, names, layout, language, accents and order are free unless the person gave them: a requirement is met
  whenever a reasonable person looking at the file would say it is.
- "proven": the observation or a round's output shows it. Quote the cell, value, text or output in "evidence".
- "failed": you positively observed the contrary (the value found instead of the expected one, a total that does
  not move, a count that differs) or you examined the whole deliverable and the required thing is absent from it.
  That an action of yours returned nothing is NOT a failure: look at the observation again.
- "not_proven": you could not establish it either way (a part of the observation that could not be made, an action
  answered as unavailable, nothing to operate it with). Say why.
- Figures are compared exactly. For a behaviour check, really make the change and report before and after.
- When a check states how many pages, slides, sheets, rows or files, or which size, and the observation measured it,
  compare the two figures: an impression from a look, which shows layout, never replaces the measured one. "About"
  or "roughly" N pages, slides or sheets still means N: what spills onto one more is another count.
- A section "MATERIAL PROVIDED BY THE PERSON", when the observation has one, holds files the person gave to the
  work: given data to compare the delivered files with, never a deliverable and never graded.
- You do not have the assistant's written reply: grade the files only. One verdict per exam check.
- Rounds are limited: use actions only for what the observation does not already show."""
GRADE_SYS = _GRADE_ACTIONS + _GRADE_VERDICTS
GRADE_AND_READ_SYS = _GRADE_ACTIONS + READ_ACTION + _GRADE_VERDICTS

CONFIRM_SYS = """A grader concluded that a delivered result FAILS one requirement of an exam. You are the second \
reader, from another team. You receive the person's messages, the requirement, the grader's evidence, and the full \
observation of the delivered files. Decide whether a careful human tester would report this failure to the person.
Judge the result against the person's request: the requirement's "expected" is a guide, not the reference.

Reply with one JSON object: {"decision": "confirmed|overturned|unclear", "reason": "..."}
- "confirmed": the observation positively shows the requirement is not met (wrong value, missing part after reading
  everything, behaviour that does not follow). Quote what shows it.
- "overturned": the requirement is in fact met in the observation, or the failure rests only on form the person
  never asked for (a label, a name, an accent, a layout, a language, an element type), or on a search that missed
  what the observation shows. Quote what meets it. Also when the expectation itself is wrong or stricter than the
  person's words (a value the situation makes impossible, a rounding the situation requires, an equivalent form of
  the same result) and the file gives what the person asked: quote the person's words and the file's value.
- "unclear": the observation does not let you decide."""

ANSWER_SYS = """You grade the written reply an assistant sent to a person against the requirements an exam \
holds for that reply. The exam was written from the person's messages before the work existed. You receive the \
person's messages, the requirements, the names of the delivered files and the reply.

Reply with one JSON object: {"verdicts": [{"id": "A1", "status": "proven|failed|not_proven", "evidence": "..."}]}
- "proven": the reply says it. Quote the words of the reply.
- "failed": you read the whole reply and it does not say it, or says the contrary. Say what is missing.
- "not_proven": the reply does not let you decide.
- Wording, order and language of the reply are free unless the person gave them. One verdict per requirement."""

LOOK_SYS = "You look at one image and answer the question precisely and literally. Describe only what is visible. If something asked about is not clearly visible, say so."

EARLIER_NOTE = (
    "EARLIER DELIVERIES (files delivered after an earlier message and not "
    "delivered again since: described as they were then; no action reaches them)"
)
# The head of the section that holds the files the person provided to the
# work (Material), in the observation the judge and the second reader read.
MATERIAL_NOTE = (
    "MATERIAL PROVIDED BY THE PERSON (files the person gave to the work, read "
    "as they stood before this turn: given data to compare the delivered files "
    "with, never a deliverable and never judged; no action reaches them; a "
    "check that depends on a part of this material that is cut, not shown or "
    "could not be read is not_proven)"
)
# Said to the exam writer with the names of the provided files, after the
# person's messages.
PROVIDED_NOTE = (
    "FILES THE PERSON PROVIDED WITH THIS WORK (names only: you do not see what "
    "they hold, and the exam is still written from the person's words alone. "
    "When the person asks for something taken from one of these files, a check "
    "may require that the result agrees with that file, which the grader will "
    "read; never guess what a file holds):"
)
# The names of provided files the exam writer is told, each bounded.
MAX_PROVIDED_NAMES = 40
NAME_CHARACTERS = 200
NOTHING_DELIVERED = "nothing was delivered"
NOT_UNDERSTOOD = (
    "[reply not understood: send one JSON object with what_if, app, look or verdicts]"
)
# Said once to a judge whose conclusion leaves checks without a verdict.
MISSING_VERDICTS = (
    "Your conclusion gives no verdict for these checks of the exam: {ids}. Each check "
    "needs a verdict supported by the observation or by an action. Make now the "
    "action that settles one of them, or send the verdicts of these checks with "
    'their evidence ("not_proven" with the reason when a check cannot be established '
    "either way). The verdicts you already gave are kept."
)
# Ends the last message to a judge that has not concluded when only one call
# is left to it: the step is finished on what was gathered.
FINAL_VERDICTS = (
    "This is your last call. No action can be made any more: one you send is not run. "
    "From the observation and from what your actions returned, send now one JSON object "
    '{{"verdicts": [...], "summary": "..."}} with one verdict for each of these checks: '
    '{ids}. A check the evidence gathered so far does not settle is "not_proven", with '
    "the reason in its evidence."
)


class Unavailable(Exception):
    """A model or an instrument that cannot run here. Its text is a short
    cause (a code, never content of the person's messages or files)."""


# The cause of a call whose answer reached its output limit.
OUTPUT_LIMIT = "output_limit"


class OutputCut(Exception):
    """An answer that reached its output limit before it was complete, often
    before its first word (the model's own reasoning counts against the same
    limit); cost_eur is what the call cost all the same."""

    def __init__(self, cost_eur: object = None) -> None:
        super().__init__(OUTPUT_LIMIT)
        self.cost_eur = cost_eur


@dataclass(frozen=True)
class Reply:
    text: str
    cost_eur: Decimal = Decimal(0)


class ModelCaller(Protocol):
    """One model call. The role says who is asked: "exam" and "judge" go to a
    model of another family than the writer of the work, "audit" and
    "confirm" to the second reader (a third family when there is one), "look"
    to a vision model (its user message holds a text part and an image part).
    Every role but "look" must answer one JSON object. Raises on any failure
    (Unavailable when the call may not be made at all): a failure is recorded
    with its cause and never yields "proven". A caller that raises OutputCut
    when an answer reached max_tokens also takes whole: the call is then made
    once more with whole=True, for the answer without the model's own
    reasoning (never given otherwise). A caller that lets a call still
    receiving output run longer than seconds says how long in an optional
    bound(seconds) method."""

    async def complete(
        self,
        role: Role,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        seconds: float,
    ) -> Reply: ...


@dataclass(frozen=True)
class Pages:
    """A file laid out as pages: their number and pictures of the first ones
    (PNG or JPEG bytes, in page order); filled is the share of each page's
    height that its text and pictures span, in page order, when the renderer
    measured it (empty otherwise)."""

    total: int
    images: tuple[bytes, ...] = ()
    filled: tuple[float, ...] = ()


@dataclass(frozen=True)
class TestRun:
    command: str
    exit_code: int | None
    output: str
    note: str = ""


class Instruments(Protocol):
    """How the delivered files are used. Each method raises Unavailable (or
    any exception) when it cannot run: the observation or the action then says
    so and the checks that needed it end not_proven."""

    async def recalculate(self, name: str, content: bytes, seconds: float) -> bytes:
        """The workbook with every formula result computed by an office
        engine (the same bytes when the stored results are already those)."""
        ...

    async def what_if(
        self,
        name: str,
        content: bytes,
        edits: list[dict[str, Any]],
        read: list[str],
        seconds: float,
    ) -> dict[str, Any]:
        """Apply edits ({"sheet", "cell", "value"}) to a copy of the workbook,
        recalculate it and return, as code_worker.use_spreadsheet does:
        "edits" and "changed" (lists of {"cell", "before", "after"}),
        "changed_count", "unchanged_count", "read" and "read_before"
        ({"Sheet!A1": value}), "formula_errors"; or {"error": cause}."""
        ...

    async def pages(self, name: str, content: bytes, seconds: float) -> Pages:
        """A document, deck, workbook or PDF laid out as pages."""
        ...

    async def app(
        self, name: str, content: bytes, steps: list[dict[str, Any]], seconds: float
    ) -> dict[str, Any]:
        """Open a web page in a browser without network and run the steps
        ({"action": click|set|key|reload|wait, "target", "value"}); return, as
        app_render.use does: "loaded", "steps" (each with "ok", "error" and
        the "state" after it: "title", "text", "fields", "storage"),
        "final", "page_errors", "blocked_requests", "dialogs"; or
        {"error": cause}."""
        ...

    async def tests(self, names: Sequence[str], seconds: float) -> TestRun | None:
        """Run the tests of the delivered code tree; None when it has none."""
        ...


# How a file stands in the project when it is no new file: a changed version
# of a file the project already holds (the bytes are those the turn wants to
# write), by what became of the change.
STANDINGS = {
    "proposed": "changed version of an existing project file, examined before "
    "the person is asked to approve it: the project file is unchanged for now",
    "awaiting_approval": "changed version of an existing project file, awaiting "
    "the person's approval: the project file is unchanged until then",
    "applied": "changed version of an existing project file, applied to the project",
    "not_applied": "changed version of an existing project file that was not "
    "applied: the project file is unchanged",
}


# The state of a file the turn wrote and the project refuses to store: it is
# not delivered, and the examination says why (Delivered.reason).
REFUSED = "refused"


@dataclass(frozen=True)
class Delivered:
    """One delivered file; after_message is the number of the person's
    message it was delivered after, when known; state says how a changed
    version of an existing project file stands (STANDINGS; "" for a new
    file). A file in the state REFUSED was written and is not delivered:
    reason says why the project refuses it as it is."""

    name: str
    content: bytes
    after_message: int | None = None
    state: str = ""
    reason: str = ""


def received(files: Sequence[Delivered]) -> list[Delivered]:
    """The files the person receives: those the project does not refuse."""
    return [file for file in files if file.state != REFUSED]


def refusals(files: Sequence[Delivered]) -> dict[str, str]:
    """Why each file the project refuses is not delivered, by name."""
    return {file.name: file.reason for file in files if file.state == REFUSED}


def refusal_note(name: str, reason: str) -> str:
    return f"{name} was written but the project refuses to store it: {reason}"


@dataclass(frozen=True)
class Check:
    id: str
    statement: str
    kind: str = "presence"
    on: str = "file"
    expected: str = ""
    critical: bool = False
    turn: int = 1


@dataclass
class Exam:
    checks: list[Check]
    # The checks before the audit, when the audit changed or could change them.
    draft: list[Check] = field(default_factory=list)
    audited: bool = False
    # Whether the person's last message waits for a file, as the exam writer
    # read it from all the messages (None: it did not say).
    awaits_file: bool | None = None

    def file_checks(self) -> list[Check]:
        return [check for check in self.checks if check.on != "answer"]

    def answer_checks(self) -> list[Check]:
        return [check for check in self.checks if check.on == "answer"]


@dataclass(frozen=True)
class FailedCall:
    call: str
    cause: str


@dataclass
class Usage:
    """What the examination consumed: every model call, the failed ones with
    their cause, the measured cost."""

    calls: int = 0
    failed: list[FailedCall] = field(default_factory=list)
    cost_eur: Decimal = Decimal(0)
    # Calls made a second time after a failure, with the cause of the first.
    retried: list[FailedCall] = field(default_factory=list)


@dataclass
class FileObservation:
    name: str
    kind: str
    text: str
    after_message: int | None = None
    cut: bool = False
    # True when the file could not be opened at all: nobody can use it.
    unreadable: bool = False


@dataclass
class Observation:
    files: list[FileObservation] = field(default_factory=list)
    # Every delivered file's name, those not described included.
    names: list[str] = field(default_factory=list)
    tests: str = ""
    # What code could not do, as short codes ("recalculate:timeout").
    could_not_run: list[str] = field(default_factory=list)
    seconds: float = 0.0
    cut: bool = False
    # How each changed version of an existing project file stands, by name
    # (Delivered.state); empty when every file is a new one.
    states: dict[str, str] = field(default_factory=dict)
    # The files the turn wrote and the project refuses to store, with why.
    refused: dict[str, str] = field(default_factory=dict)
    # What looks wrong in delivered files the project stores all the same.
    warnings: dict[str, str] = field(default_factory=dict)
    # The files the person provided to the work, as given data (Material):
    # the text of those shown, and the names of those that are not.
    material: list[FileObservation] = field(default_factory=list)
    material_left_out: list[str] = field(default_factory=list)
    # The versions of the files the project held before the turn
    # (file_versions.FileVersions.fact), "" when it delivered none before.
    versions: str = ""

    def text(self) -> str:
        names = sorted(self.names or [item.name for item in self.files])
        parts = [f"DELIVERED: {len(names)} file(s): {names}"]
        if self.refused:
            parts.append(
                "WRITTEN BUT NOT DELIVERED (the project refuses to store these "
                "files as they are: the person does not receive them. A check "
                "that needs one of them fails for the reason given here: quote "
                "it in its evidence):\n"
                + "\n".join(
                    f"- {name}: {reason}"
                    for name, reason in sorted(self.refused.items())
                )
            )
        if self.warnings:
            parts.append(
                "DELIVERED AS IT IS, WITH A REMARK (a fact measured on the file, "
                "to weigh against the request: it may be intended, and is no "
                "failure by itself):\n"
                + "\n".join(
                    f"- {name}: {remark}"
                    for name, remark in sorted(self.warnings.items())
                )
            )
        if self.states:
            parts.append(
                "STATE OF EACH FILE (a changed version is described as the "
                "turn wants to write it):\n"
                + "\n".join(
                    f"- {name}: " + STANDINGS.get(self.states.get(name, ""), "new file")
                    for name in names
                )
            )
        parts.extend(item.text for item in self.files)
        if self.tests:
            parts.append(self.tests)
        if self.material or self.material_left_out:
            # Apart from what is delivered, and after it: given data.
            parts.append(MATERIAL_NOTE)
            parts.extend(item.text for item in self.material)
            if self.material_left_out:
                parts.append(
                    f"... {len(self.material_left_out)} more provided file(s) are "
                    f"not shown here: {self.material_left_out}"
                )
        if self.versions:
            parts.append(self.versions)
        return "\n\n".join(parts)


@dataclass
class Material:
    """The files the person provided to the work, read as given data: the
    text of the first ones (bounded, each cut said in its text; a file that
    could not be read says so), and the names of those not shown."""

    files: list[FileObservation] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)


@dataclass
class SecondReading:
    decision: Decision
    reason: str = ""


@dataclass
class Verdict:
    id: str
    status: Status
    evidence: str = ""
    # The judge's own status when the second reader changed it.
    first_status: Status | None = None
    second_reader: SecondReading | None = None
    # True when the judge found a failure that the second reader did not
    # confirm: the check is not proven, never proven, and both readings are
    # kept (evidence: the judge's; second_reader.reason: the second reader's).
    disputed: bool = False


@dataclass
class Round:
    action: dict[str, Any]
    output: str


@dataclass
class Result:
    state: State
    exam: Exam | None = None
    verdicts: list[Verdict] = field(default_factory=list)
    summary: str = ""
    # Why nothing was judged, or why the state was decided without the judge.
    reason: str = ""
    observation: str = ""
    observed: list[FileObservation] = field(default_factory=list)
    rounds: list[Round] = field(default_factory=list)
    calls: int = 0
    failed_calls: list[FailedCall] = field(default_factory=list)
    cost_eur: Decimal = Decimal(0)
    seconds: float = 0.0
    could_not_run: list[str] = field(default_factory=list)
    formats: list[str] = field(default_factory=list)
    files: int = 0
    # Calls made a second time after a failure (Usage.retried), and the
    # seconds the observation and the judgement took.
    retried_calls: list[FailedCall] = field(default_factory=list)
    observe_seconds: float = 0.0
    judge_seconds: float = 0.0
    # How many files the person provided were shown to the judge as given data.
    provided: int = 0
    # The checks a conclusion of the judge left without a verdict, for which
    # it was asked once more, and how many of them then received one.
    missing_verdicts_asked: int = 0
    missing_verdicts_given: int = 0
    # The checks still open when the judge was asked, in its last call, for
    # its verdicts alone, and how many of them then received one.
    final_verdicts_asked: int = 0
    final_verdicts_given: int = 0

    def record(self) -> dict[str, Any]:
        """The whole result as JSON data (the store's body)."""
        data = asdict(self)
        data["cost_eur"] = str(self.cost_eur)
        return data


def counts(result: Result) -> dict[str, Any]:
    """The result in numbers and short codes: no word of the person's
    messages, of the files or of the model's answers (the journal's event)."""
    critical = (
        {check.id for check in result.exam.checks if check.critical}
        if result.exam is not None
        else set()
    )
    by_status = {
        status: sum(1 for verdict in result.verdicts if verdict.status == status)
        for status in STATUSES
    }
    readings = [
        verdict.second_reader
        for verdict in result.verdicts
        if verdict.second_reader is not None
    ]
    return {
        "state": result.state,
        "checks": len(result.verdicts),
        **by_status,
        "critical": len(critical),
        "critical_failed": sum(
            1
            for verdict in result.verdicts
            if verdict.status == "failed" and verdict.id in critical
        ),
        "answer_checks": (
            len(result.exam.checks) - len(result.exam.file_checks())
            if result.exam is not None
            else 0
        ),
        "audited": bool(result.exam is not None and result.exam.audited),
        "disputed": sum(1 for verdict in result.verdicts if verdict.disputed),
        "second_reader_confirmed": sum(
            1 for reading in readings if reading.decision == "confirmed"
        ),
        "second_reader_overturned": sum(
            1 for reading in readings if reading.decision == "overturned"
        ),
        "second_reader_unclear": sum(
            1 for reading in readings if reading.decision == "unclear"
        ),
        "rounds": len(result.rounds),
        "missing_verdicts_asked": result.missing_verdicts_asked,
        "missing_verdicts_given": result.missing_verdicts_given,
        "final_verdicts_asked": result.final_verdicts_asked,
        "final_verdicts_given": result.final_verdicts_given,
        "reads": sum(1 for item in result.rounds if "read" in item.action),
        "calls": result.calls,
        "failed_calls": len(result.failed_calls),
        "failed_call_causes": sorted(
            {f"{failed.call}:{failed.cause}" for failed in result.failed_calls}
        ),
        "retries": len(result.retried_calls),
        "retries_without_reasoning": sum(
            retried.cause == OUTPUT_LIMIT for retried in result.retried_calls
        ),
        "retry_causes": sorted(
            {f"{retried.call}:{retried.cause}" for retried in result.retried_calls}
        ),
        "cost_eur": str(result.cost_eur),
        "seconds": round(result.seconds, 1),
        "files": result.files,
        "provided_files": result.provided,
        "formats": sorted(set(result.formats)),
        "observation_chars": len(result.observation),
        "could_not_run": sorted(set(result.could_not_run)),
        "reason": result.reason,
    }


# ---- model calls ---------------------------------------------------------------


def cause_of(error: BaseException) -> str:
    """A failed call's cause as a short code, never the error's own text
    (which may hold content)."""
    if isinstance(error, Unavailable):
        return (str(error) or "unavailable")[:60]
    if isinstance(error, OutputCut):
        return OUTPUT_LIMIT
    code = getattr(error, "code", None)
    if isinstance(code, str) and code:
        return code[:60]
    if isinstance(error, TimeoutError):
        return "timeout"
    return type(error).__name__[:60] or "error"


def json_object(text: str) -> dict[str, Any] | None:
    """The first JSON object of a model's answer, or None."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start >= 0:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        return value if isinstance(value, dict) else None
    return None


async def _ask(
    model: ModelCaller,
    usage: Usage,
    role: Role,
    messages: list[dict[str, Any]],
    max_tokens: int,
    seconds: float,
    again: float = 0.0,
    shorter: Callable[[], list[dict[str, Any]]] | None = None,
    lighter: float = 1.0,
) -> str | None:
    """One call; None when it failed (recorded with its cause). A call that
    timed out, failed or answered nothing is made once more when again, the
    time its caller still has, allows it: the examiner's own retry, on the
    same model (never when the call may not be made at all). The second
    attempt is only started with as much time as the first one took: one
    that cannot finish is not made. shorter gives the messages of the second
    attempt when they differ from the first, and lighter the share of the
    first attempt's work they still ask for (the time needed in proportion).

    An answer that reached its output limit would reach it again: what the
    model spends before it answers depends on the question, and that has not
    changed. The second attempt then asks for the answer without reasoning and
    with the whole room; the time the first one took says nothing of it, so
    only RETRY_SECONDS are needed. Its cost is counted as any call's."""
    started = time.monotonic()
    settings: dict[str, Any] = {}
    for attempt in range(2):
        attempted = time.monotonic()
        usage.calls += 1
        if seconds <= 1:
            usage.failed.append(FailedCall(role, "deadline"))
            return None
        longest = getattr(model, "bound", None)
        wait = float(longest(seconds)) if callable(longest) else seconds
        try:
            async with asyncio.timeout(max(seconds, wait) + 5):
                reply = await model.complete(
                    role,
                    messages,
                    max_tokens=max_tokens,
                    seconds=seconds,
                    **settings,
                )
        except Unavailable as error:
            usage.failed.append(FailedCall(role, cause_of(error)))
            return None
        except Exception as error:  # noqa: BLE001 - recorded, never raised to the turn
            cause = cause_of(error)
            if isinstance(error, OutputCut):
                usage.cost_eur += cost_of(error.cost_eur)
        else:
            if reply.cost_eur.is_finite() and reply.cost_eur > 0:
                usage.cost_eur += reply.cost_eur
            if reply.text.strip():
                return reply.text
            cause = "empty_answer"
        left = again - (time.monotonic() - started)
        took = time.monotonic() - attempted
        needed = took * (min(1.0, max(0.0, lighter)) if shorter is not None else 1.0)
        if cause == OUTPUT_LIMIT:
            needed = 0.0
        if attempt or left < max(RETRY_SECONDS, needed):
            usage.failed.append(FailedCall(role, cause))
            return None
        usage.retried.append(FailedCall(role, cause))
        if cause == OUTPUT_LIMIT:
            settings = {"whole": True}
            max_tokens = max(max_tokens, WHOLE_TOKENS)
        seconds = min(seconds, left)
        if shorter is not None:
            messages = shorter()
    return None


def _system(prompt: str, content: Any) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": prompt},
        {"role": "user", "content": content},
    ]


# ---- the exam ------------------------------------------------------------------


def person_messages(messages: Sequence[str]) -> list[str]:
    """The person's messages the exam reads: the latest, each bounded."""
    kept = [str(message)[:MESSAGE_CHARACTERS] for message in messages if message]
    return kept[-MAX_MESSAGES:]


def _text(value: Any, limit: int) -> str:
    return (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))[
        :limit
    ]


def checks_of(value: Any, messages: int) -> list[Check]:
    """The checks a model wrote, as typed checks; anything malformed is left out."""
    raw = value.get("checks") if isinstance(value, dict) else None
    found: list[Check] = []
    seen: set[str] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        identifier = str(item.get("id") or "").strip()[:20]
        statement = item.get("statement")
        if not identifier or identifier in seen or not isinstance(statement, str):
            continue
        if not statement.strip():
            continue
        turn = item.get("turn")
        seen.add(identifier)
        found.append(
            Check(
                id=identifier,
                statement=statement.strip()[:600],
                kind=str(item.get("kind") or "presence")[:20],
                on="answer" if item.get("on") == "answer" else "file",
                expected=_text(item.get("expected") or "", 800),
                critical=item.get("critical") is True,
                turn=turn
                if isinstance(turn, int)
                and not isinstance(turn, bool)
                and 1 <= turn <= max(1, messages)
                else max(1, messages),
            )
        )
    return found[:MAX_CHECKS]


async def write_exam(
    messages: Sequence[str],
    model: ModelCaller,
    usage: Usage,
    *,
    seconds: float = EXAM_SECONDS,
    provided: Sequence[str] = (),
) -> Exam | None:
    """The exam, written from the person's messages alone and audited against
    them by the second reader. None when it could not be written; when only
    the audit failed, the draft stands (and the failed call is recorded).
    provided names the files the person gave to the work: the exam writer and
    the auditor are told that they exist, by name only."""
    said = person_messages(messages)
    if not said:
        return None
    started = time.monotonic()
    user = "\n\n".join(
        f"Message {number}:\n{message}" for number, message in enumerate(said, 1)
    )
    names = [str(name)[:NAME_CHARACTERS] for name in provided if name]
    listed = names[:MAX_PROVIDED_NAMES]
    if listed:
        more = len(names) - len(listed)
        user += (
            "\n\n"
            + PROVIDED_NOTE
            + "\n"
            + "\n".join(f"- {name}" for name in listed)
            + (f"\n... and {more} more" if more else "")
        )
    reply = await _ask(
        model,
        usage,
        "exam",
        _system(EXAM_SYS, user),
        EXAM_TOKENS,
        min(CALL_SECONDS, seconds),
        again=seconds,
    )
    written = json_object(reply) if reply else None
    draft = checks_of(written, len(said))
    if not draft:
        if reply is not None:
            usage.failed.append(FailedCall("exam", "no_check"))
        return None
    awaited = written.get("awaits_file") if isinstance(written, dict) else None
    awaits = awaited if isinstance(awaited, bool) else None
    payload = {
        "person_messages": said,
        **({"files_the_person_provided": listed} if listed else {}),
        "draft_exam": [asdict(check) for check in draft],
    }
    audit = await _ask(
        model,
        usage,
        "audit",
        _system(AUDIT_SYS, json.dumps(payload, ensure_ascii=False)),
        EXAM_TOKENS,
        min(CALL_SECONDS, seconds - (time.monotonic() - started)),
        again=seconds - (time.monotonic() - started),
    )
    final = checks_of(json_object(audit) if audit else None, len(said))
    if not final:
        if audit is not None:
            usage.failed.append(FailedCall("audit", "no_check"))
        return Exam(draft, awaits_file=awaits)
    return Exam(final, draft=draft, audited=True, awaits_file=awaits)


# ---- the overall state ---------------------------------------------------------


def deliverable_expected(
    exam: Exam | None, messages: int, standing: str | None = None
) -> bool:
    """Whether the person's latest message waits for a file, read from the
    exam of all their messages: a file check stems from it (any file check
    when there is one message), or the exam writer read it as asking to go
    on with work an earlier message asked (Exam.awaits_file), unless that
    work already stands proven (standing: the state the earlier turns left)."""
    if exam is None:
        return False
    checks = exam.file_checks()
    if any(check.turn >= messages or messages <= 1 for check in checks):
        return True
    return bool(checks) and exam.awaits_file is True and standing != "proven"


def judged(result: Result) -> bool:
    """Whether a result comes from a judgement of what this turn delivered:
    False when nothing could be judged, when nothing applies, and when it
    only restates what earlier turns left (STANDING_RESULT)."""
    return (
        result.state != "not_proven"
        and result.state != "not_applicable"
        and result.reason != STANDING_RESULT
    )


def overall(exam: Exam | None, verdicts: Sequence[Verdict]) -> State:
    """failed: a critical check failed; partial: a non-critical check failed,
    a critical one is not proven, or a check is disputed (a failure was found
    and not confirmed: an open check, critical or not, never a proof);
    proven otherwise. When no check could be established either way (no
    verdict, or every one not proven without any failure found), nothing is
    proven: not_proven."""
    if exam is None or all(
        v.status == "not_proven" and not v.disputed for v in verdicts
    ):
        return "not_proven"
    critical = {check.id for check in exam.checks if check.critical}
    if any(v.status == "failed" and v.id in critical for v in verdicts):
        return "failed"
    if (
        any(v.status == "failed" for v in verdicts)
        or any(v.disputed for v in verdicts)
        or any(v.status == "not_proven" and v.id in critical for v in verdicts)
    ):
        return "partial"
    return "proven"


def proven_critical(result: Result) -> int:
    """How many critical checks of the exam a result proves."""
    if result.exam is None:
        return 0
    critical = {check.id for check in result.exam.checks if check.critical}
    return sum(
        1
        for verdict in result.verdicts
        if verdict.status == "proven" and verdict.id in critical
    )


def definition_of_done(exam: Exam) -> list[dict[str, Any]]:
    """The exam as the writer of the work receives it: what must be true of
    the finished result, without the examiner's own bookkeeping."""
    return [
        {
            "id": check.id,
            "must_be_true": check.statement,
            "expected": check.expected,
            "critical": check.critical,
            "about": "the reply" if check.on == "answer" else "the delivered files",
        }
        for check in exam.checks
    ]


def failures(result: Result) -> list[dict[str, Any]]:
    """The failed checks of a result, each with what was expected and what
    was observed (the judge's evidence and the second reader's reason): what
    goes back to the writer for a repair."""
    if result.exam is None:
        return []
    by_id = {check.id: check for check in result.exam.checks}
    found: list[dict[str, Any]] = []
    for verdict in result.verdicts:
        check = by_id.get(verdict.id)
        if verdict.status != "failed" or check is None:
            continue
        reading = verdict.second_reader
        found.append(
            {
                "id": check.id,
                "must_be_true": check.statement,
                "expected": check.expected,
                "observed": verdict.evidence,
                **(
                    {"second_reader": reading.reason}
                    if reading is not None and reading.reason
                    else {}
                ),
                "critical": check.critical,
            }
        )
    return found


# Why a disputed check is open, as the reply's writer and the next turn read it.
DISPUTED = (
    "a first reading found that this check fails, a second reading did not "
    "confirm it: the examination could not settle it"
)


def disputed(result: Result) -> list[dict[str, Any]]:
    """The disputed checks of a result, each with its two readings: what the
    judge observed when it found the failure and what the second reader
    answered. What goes back to the writer as a check the examination could
    not settle."""
    if result.exam is None:
        return []
    by_id = {check.id: check for check in result.exam.checks}
    found: list[dict[str, Any]] = []
    for verdict in result.verdicts:
        check = by_id.get(verdict.id)
        if not verdict.disputed or check is None:
            continue
        reading = verdict.second_reader
        found.append(
            {
                "id": check.id,
                "must_be_true": check.statement,
                "expected": check.expected,
                "first_reading_found_a_failure": verdict.evidence,
                "second_reading_did_not_confirm_it": reading.reason
                if reading is not None
                else "",
                "critical": check.critical,
            }
        )
    return found


def proven(result: Result) -> list[dict[str, Any]]:
    """The proven checks of a result, as the writer of a repair is given
    them: what must remain true while the failed ones are repaired."""
    if result.exam is None:
        return []
    by_id = {check.id: check for check in result.exam.checks}
    return [
        {
            "id": verdict.id,
            "must_be_true": by_id[verdict.id].statement,
            "expected": by_id[verdict.id].expected,
        }
        for verdict in result.verdicts
        if verdict.status == "proven" and verdict.id in by_id
    ]


def evidence(result: Result) -> list[dict[str, Any]]:
    """Every judged check of a result with its status and evidence: the table
    the reply to the person is written from."""
    if result.exam is None:
        return []
    by_id = {check.id: check for check in result.exam.checks}
    return [
        {
            "must_be_true": by_id[verdict.id].statement,
            "expected": by_id[verdict.id].expected,
            "critical": by_id[verdict.id].critical,
            "status": verdict.status,
            "evidence": verdict.evidence,
            # A disputed check is an open point: both readings are given.
            **(
                {
                    "open_because": DISPUTED,
                    "second_reading": verdict.second_reader.reason
                    if verdict.second_reader is not None
                    else "",
                }
                if verdict.disputed
                else {}
            ),
        }
        for verdict in result.verdicts
        if verdict.id in by_id
    ]


async def judge_answer(
    exam: Exam,
    messages: Sequence[str],
    reply: str,
    delivered: Sequence[str],
    model: ModelCaller,
    usage: Usage,
    *,
    seconds: float = CALL_SECONDS,
) -> list[Verdict]:
    """The verdicts of the exam's checks about the reply, on the reply as
    written: one call of the judge. A call that fails proves nothing. Never
    raises."""
    checks = exam.answer_checks()
    if not checks:
        return []
    payload = {
        "person_messages": person_messages(messages),
        "requirements": [asdict(check) for check in checks],
        "delivered_files": sorted(delivered),
        "reply": reply[: OUTPUT_CHARACTERS * 4],
    }
    before = len(usage.failed)
    answer = await _ask(
        model,
        usage,
        "judge",
        _system(ANSWER_SYS, json.dumps(payload, ensure_ascii=False)),
        CONFIRM_TOKENS,
        min(CALL_SECONDS, seconds),
    )
    cause = usage.failed[-1].cause if len(usage.failed) > before else "no verdict given"
    value = json_object(answer) if answer else None
    raw = value.get("verdicts") if isinstance(value, dict) else None
    given = {
        str(item.get("id")): item
        for item in (raw if isinstance(raw, list) else [])
        if isinstance(item, dict)
    }
    verdicts: list[Verdict] = []
    for check in checks:
        item = given.get(check.id)
        status = item.get("status") if item is not None else None
        verdicts.append(
            Verdict(
                check.id,
                cast(Status, status) if status in STATUSES else "not_proven",
                _text((item or {}).get("evidence") or "", EVIDENCE_CHARACTERS)
                if item is not None
                else cause,
            )
        )
    return verdicts


# ---- the judge's actions -------------------------------------------------------


def _find(files: Sequence[Delivered], name: Any) -> Delivered | None:
    """The delivered file an action names: its path, or its file name alone
    when only one file has it."""
    wanted = str(name or "").strip()
    if not wanted:
        return None
    for file in files:
        if file.name == wanted:
            return file
    base = PurePosixPath(wanted).name
    matches = [file for file in files if PurePosixPath(file.name).name == base]
    return matches[0] if len(matches) == 1 else None


def _unavailable(what: str, error: BaseException) -> str:
    return (
        f"[{what} is not available here ({cause_of(error)}): the checks that "
        "need it cannot be established and are not_proven]"
    )


def _bounded(text: str, limit: int = OUTPUT_CHARACTERS) -> str:
    return text[:limit] + ("\n[output truncated]" if len(text) > limit else "")


async def _what_if(
    action: dict[str, Any],
    files: Sequence[Delivered],
    instruments: Instruments,
    seconds: float,
    could_not_run: list[str],
) -> str:
    from services.orchestrator.examiner_observe import describe_what_if

    file = _find(files, action.get("file"))
    if file is None:
        return "[no such delivered file: name it as the observation does]"
    raw_edits = action.get("set")
    raw_reads = action.get("read")
    edits: list[dict[str, Any]] = []
    for item in raw_edits if isinstance(raw_edits, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("cell"), str):
            return '[what_if "set" takes a list of {"sheet", "cell", "value"}]'
        value = item.get("value")
        if isinstance(value, (list, dict)):
            return '[what_if "value" is one number, text, true, false or null]'
        sheet = item.get("sheet")
        edits.append(
            {
                "sheet": sheet if isinstance(sheet, str) and sheet else None,
                "cell": item["cell"].strip(),
                "value": value,
            }
        )
    reads = [
        str(reference)[:200]
        for reference in (raw_reads if isinstance(raw_reads, list) else [])
        if isinstance(reference, str) and reference.strip()
    ]
    if not edits and not reads:
        return '[what_if needs "set", "read" or both]'
    try:
        async with asyncio.timeout(seconds):
            outcome = await instruments.what_if(
                file.name, file.content, edits[:MAX_EDITS], reads[:MAX_READS], seconds
            )
    except Exception as error:  # noqa: BLE001 - said to the judge, never raised
        could_not_run.append("what_if:" + cause_of(error))
        return _unavailable("the workbook what-if", error)
    if outcome.get("error"):
        if outcome.get("unavailable"):
            could_not_run.append("what_if:" + str(outcome["error"])[:40])
        return "[what_if answered an error: " + str(outcome["error"])[:300] + "]"
    return describe_what_if(file.name, outcome)


async def _app(
    action: dict[str, Any],
    files: Sequence[Delivered],
    instruments: Instruments,
    seconds: float,
    could_not_run: list[str],
) -> str:
    from services.orchestrator.examiner_observe import describe_app

    file = _find(files, action.get("file"))
    if file is None:
        return "[no such delivered file: name it as the observation does]"
    raw_steps = action.get("steps")
    steps: list[dict[str, Any]] = []
    for item in raw_steps if isinstance(raw_steps, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("action"), str):
            return '[app "steps" takes a list of {"action", "target", "value"}]'
        value = item.get("value")
        if isinstance(value, (list, dict)):
            return '[a step "value" is one number, text, true, false or null]'
        steps.append(
            {
                "action": item["action"],
                "target": str(item.get("target") or "")[:300],
                "value": value,
            }
        )
    try:
        async with asyncio.timeout(seconds):
            outcome = await instruments.app(
                file.name, file.content, steps[:MAX_STEPS], seconds
            )
    except Exception as error:  # noqa: BLE001 - said to the judge, never raised
        could_not_run.append("app:" + cause_of(error))
        return _unavailable("the browser", error)
    if outcome.get("error"):
        if outcome.get("unavailable"):
            could_not_run.append("app:" + str(outcome["error"])[:40])
            return _unavailable("the browser", Unavailable(str(outcome["error"])))
        return "[app answered an error: " + str(outcome["error"])[:300] + "]"
    return describe_app(file.name, outcome, asked=steps[:MAX_STEPS])


async def _read(
    action: dict[str, Any], files: Sequence[Delivered], versions: Any = None
) -> str:
    """A part of a delivered text file: only the files of this examination
    exist for it, by the name they are delivered under, and of them those the
    observation shows as text (what a page, a workbook or a document does is
    judged by using it, never by its source)."""
    from services.orchestrator.examiner_observe import kind_of, read_text

    named = PurePosixPath(str(action.get("file") or "").strip())
    if named.is_absolute() or ".." in named.parts:
        return "[read takes the name of a delivered file, never another path]"
    if versions is not None and action.get("version") is not None:
        # An earlier version of a file, of any format (file_versions.py).
        return str(await versions.described(action))
    file = _find(files, action.get("file"))
    if file is None:
        return "[no such delivered file: name it as the observation does]"
    if kind_of(file.name) != "file":
        return (
            "[read shows text and source files only and never opens this file: "
            "use it with the other actions]"
        )
    found = action.get("find")
    if found is not None and (not isinstance(found, str) or not found.strip()):
        return '[read "find" is the exact text to look for]'
    bounds: list[int | None] = []
    for key in ("from", "to"):
        value = action.get(key)
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value < 1
        ):
            return '[read "from" and "to" are line numbers, counted from 1]'
        bounds.append(value)
    return await asyncio.to_thread(
        read_text, file.name, file.content, bounds[0], bounds[1], found
    )


def _picture(raw: bytes) -> tuple[bytes, str]:
    """The picture the vision role reads and its type, at most LOOK_SIDE on a
    side and LOOK_BYTES. PNG keeps a flat drawing exact; a picture too
    detailed for that goes as JPEG, then smaller: refused for its size, what
    it shows stayed unverified."""
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as opened:
        image = opened.convert("RGB")
    side = LOOK_SIDE
    while True:
        image.thumbnail((side, side))
        for kind, options in (
            ("PNG", {}),
            ("JPEG", {"quality": 90}),
            ("JPEG", {"quality": 70}),
        ):
            output = io.BytesIO()
            image.save(output, kind, **options)
            if len(output.getvalue()) <= LOOK_BYTES or side < 200:
                return output.getvalue(), "image/" + kind.lower()
        side = side * 3 // 4


async def _look(
    action: dict[str, Any],
    files: Sequence[Delivered],
    model: ModelCaller,
    instruments: Instruments,
    usage: Usage,
    seconds: float,
    could_not_run: list[str],
) -> str:
    from services.orchestrator.examiner_observe import kind_of

    file = _find(files, action.get("file"))
    question = action.get("question")
    if file is None:
        return "[no such delivered file: name it as the observation does]"
    if not isinstance(question, str) or not question.strip():
        return '[look needs a "question"]'
    kind = kind_of(file.name)
    raw = file.content
    if kind != "image":
        number = action.get("page")
        page = number if isinstance(number, int) and not isinstance(number, bool) else 1
        try:
            async with asyncio.timeout(seconds):
                laid_out = await instruments.pages(file.name, file.content, seconds)
        except Exception as error:  # noqa: BLE001 - said to the judge
            could_not_run.append("pages:" + cause_of(error))
            return _unavailable("the rendering of this file as pages", error)
        if not 1 <= page <= len(laid_out.images):
            return (
                f"[no picture of page {page}: {laid_out.total} page(s), "
                f"{len(laid_out.images)} drawn]"
            )
        raw = laid_out.images[page - 1]
    try:
        picture, kind = await asyncio.to_thread(_picture, raw)
    except Exception as error:  # noqa: BLE001 - a file that is not a picture
        return f"[the picture could not be opened: {type(error).__name__}]"
    content = [
        {"type": "text", "text": question.strip()[:1000]},
        {
            "type": "image_url",
            "image_url": {
                "url": f"data:{kind};base64,"
                + base64.b64encode(picture).decode("ascii")
            },
        },
    ]
    before = len(usage.failed)
    answer = await _ask(
        model,
        usage,
        "look",
        _system(LOOK_SYS, content),
        LOOK_TOKENS,
        min(CALL_SECONDS, seconds),
        again=seconds,
    )
    if answer is None:
        cause = usage.failed[-1].cause if len(usage.failed) > before else "failed"
        could_not_run.append("look:" + cause)
        return _unavailable("the look", Unavailable(cause))
    return _bounded(answer.strip())


# ---- the judgement -------------------------------------------------------------


def _earlier_text(earlier: Sequence[FileObservation]) -> str:
    if not earlier:
        return ""
    return (
        "\n\n"
        + EARLIER_NOTE
        + "\n\n"
        + "\n\n".join(
            f"(delivered after message {item.after_message})\n{item.text}"
            if item.after_message
            else item.text
            for item in earlier
        )
    )


async def _confirm(
    said: list[str],
    check: Check,
    verdict: Verdict,
    observation: str,
    outputs: str,
    model: ModelCaller,
    usage: Usage,
    seconds: float,
) -> SecondReading:
    payload = {
        "person_messages": said,
        "requirement": asdict(check),
        "grader_evidence": verdict.evidence,
        "observation": observation,
        "grader_round_outputs": outputs[-CONFIRM_OUTPUT_CHARACTERS:],
    }
    before = len(usage.failed)
    reply = await _ask(
        model,
        usage,
        "confirm",
        _system(CONFIRM_SYS, json.dumps(payload, ensure_ascii=False)),
        CONFIRM_TOKENS,
        min(CALL_SECONDS, seconds),
        again=seconds,
    )
    if reply is None:
        cause = usage.failed[-1].cause if len(usage.failed) > before else "failed"
        return SecondReading("unclear", "second reader unavailable: " + cause)
    value = json_object(reply) or {}
    decision = value.get("decision")
    return SecondReading(
        cast(Decision, decision) if decision in DECISIONS else "unclear",
        _text(value.get("reason") or "", REASON_CHARACTERS),
    )


def _rounds_left(remaining: int) -> str:
    """What every message to the judge ends with: the rounds it still has."""
    return f"\n[{remaining} round(s) left" + (
        "; send your verdicts now]" if remaining <= 1 else "]"
    )


async def judge(
    exam: Exam,
    messages: Sequence[str],
    files: Sequence[Delivered],
    observation: Observation,
    model: ModelCaller,
    instruments: Instruments,
    usage: Usage,
    *,
    earlier: Sequence[FileObservation] = (),
    seconds: float = JUDGE_SECONDS,
    rounds: int = ROUNDS,
    versions: Any = None,
) -> tuple[
    list[Verdict], str, list[Round], list[str], tuple[int, int], tuple[int, int]
]:
    """The verdicts of the exam's file checks on the delivered files, the
    judge's summary, its rounds, what could not run, the checks a
    conclusion left without a verdict (how many were asked for once more,
    how many then received one), and those asked for in the last call (the
    same two numbers). A conclusion that leaves checks without a verdict is
    completed once, within the same rounds and time: the judge is told which
    ones, and only what is still missing after that is not proven. The last
    call the rounds or the time afford asks for the verdicts alone, when the
    judge has not concluded by then. Every failure is read again by the
    second reader. Never raises."""
    from services.orchestrator.examiner_observe import unread_text

    said = person_messages(messages)
    checks = exam.file_checks()
    started = time.monotonic()

    def left() -> float:
        return seconds - (time.monotonic() - started)

    def spare() -> float:
        """The time the judge itself still has: the second reading of the
        failures keeps its own."""
        return left() - min(CONFIRM_RESERVE_SECONDS, seconds / 4)

    text = observation.text()
    shown = text + _earlier_text(earlier)
    first = {
        "person_messages": said,
        "exam": [asdict(check) for check in checks],
        "delivered_files": [
            {"file": file.name, "delivered_after_message": file.after_message}
            for file in files
        ],
        "rounds_allowed": rounds,
    }
    grading = GRADE_AND_READ_SYS if unread_text(files, observation) else GRADE_SYS
    conversation = _system(
        grading, json.dumps(first, ensure_ascii=False) + "\n\nOBSERVATION\n" + shown
    )
    done: list[Round] = []
    could_not_run: list[str] = []
    # The verdicts given so far: a round may settle checks before the last
    # one, and what is settled stays when a later round cannot be made.
    given: dict[str, dict[str, Any]] = {}
    # The checks the judge was asked for once more (one request a judgement).
    requested: list[str] = []
    # The checks still open when the last call asked for the verdicts alone.
    ending: list[str] = []
    concluded = False
    summary = ""
    stopped = ""
    # What the round before took, its action included, and its call alone.
    took = called = 0.0

    def closes(index: int) -> bool:
        """Whether this round is the last call: no round follows it, or
        another round like the one before would leave no time for one."""
        return index > 0 and (
            index == rounds - 1 or spare() - took < max(RETRY_SECONDS, called)
        )

    def after(index: int) -> int:
        """The rounds the judge still has once this one is over."""
        return 1 if closes(index + 1) else rounds - index - 1

    for index in range(rounds):
        before = len(usage.failed)
        room = spare()
        last = ""
        if closes(index):
            ending = [check.id for check in checks if check.id not in given]
            if not ending:
                # Every check was settled on the way: nothing is left to ask.
                concluded = True
                break
            last = FINAL_VERDICTS.format(ids=json.dumps(ending))
            conversation[-1]["content"] += "\n" + last
        resumed: list[list[dict[str, Any]]] = []

        def from_settled(
            remaining: int = 1 if last else rounds - index, last: str = last
        ) -> list[dict[str, Any]]:
            """The round asked again once checks are settled: the observation,
            the checks still open and what the actions made so far returned,
            without the conversation of the rounds or the settled checks."""
            still = {
                **first,
                "exam": [asdict(check) for check in checks if check.id not in given],
                "already_settled": sorted(given),
                "actions_already_made": [
                    {"action": item.action, "returned": _bounded(item.output)}
                    for item in done
                ],
                "rounds_allowed": remaining,
            }
            resumed.append(
                _system(
                    grading,
                    json.dumps(still, ensure_ascii=False)
                    + "\n\nOBSERVATION\n"
                    + shown
                    + ("\n\n" + last if last else ""),
                )
            )
            return resumed[-1]

        asked = time.monotonic()
        reply = await _ask(
            model,
            usage,
            "judge",
            conversation,
            JUDGE_TOKENS,
            min(CALL_SECONDS, room),
            again=room,
            shorter=from_settled if given else None,
            # The open checks' share of the exam: what is left to judge.
            lighter=sum(check.id not in given for check in checks)
            / max(1, len(checks)),
        )
        if resumed:
            conversation = resumed[-1]
        if reply is None:
            cause = usage.failed[-1].cause if len(usage.failed) > before else "failed"
            stopped = "the judge's call failed: " + cause
            break
        called = time.monotonic() - asked
        step = json_object(reply) or {}
        conversation.append({"role": "assistant", "content": reply})
        # In the last call an action is not run: only its verdicts count.
        acts = not last and any(isinstance(step.get(key), dict) for key in ACTIONS)
        if isinstance(step.get("verdicts"), list):
            given.update(
                {
                    str(item.get("id")): item
                    for item in step["verdicts"]
                    if isinstance(item, dict)
                }
            )
            summary = _text(step.get("summary") or "", SUMMARY_CHARACTERS) or summary
            if not acts:
                concluded = True
                missing = [check.id for check in checks if check.id not in given]
                remaining = rounds - index - 1
                if (
                    not missing
                    or requested
                    or last
                    or remaining < 1
                    or spare() < RETRY_SECONDS
                ):
                    break
                # The step is completed, not accepted as it is: the same
                # conversation and tools go on, for the checks left open. When
                # only the last call is left, its own request asks for them.
                took = called
                told = ""
                if not closes(index + 1):
                    requested = missing
                    told = MISSING_VERDICTS.format(ids=json.dumps(missing))
                conversation.append(
                    {"role": "user", "content": told + _rounds_left(after(index))}
                )
                continue
        if last:
            if not concluded:
                # Nothing usable came: kept as what the last call answered.
                done.append(Round({"invalid": reply[:300]}, NOT_UNDERSTOOD))
            break
        # An action leaves the time of the last call, as long as the call
        # just made, whenever there is some.
        time_left = min(
            ACTION_SECONDS,
            left(),
            max(RETRY_SECONDS, spare() - max(RETRY_SECONDS, called)),
        )
        if isinstance(step.get("what_if"), dict):
            output = await _what_if(
                step["what_if"], files, instruments, time_left, could_not_run
            )
            done.append(Round({"what_if": step["what_if"]}, output))
        elif isinstance(step.get("app"), dict):
            output = await _app(
                step["app"], files, instruments, time_left, could_not_run
            )
            done.append(Round({"app": step["app"]}, output))
        elif isinstance(step.get("look"), dict):
            output = await _look(
                step["look"],
                files,
                model,
                instruments,
                usage,
                time_left,
                could_not_run,
            )
            done.append(Round({"look": step["look"]}, output))
        elif isinstance(step.get("read"), dict):
            output = await _read(step["read"], files, versions)
            done.append(Round({"read": step["read"]}, output))
        else:
            output = NOT_UNDERSTOOD
            done.append(Round({"invalid": reply[:300]}, output))
        took = time.monotonic() - asked
        conversation.append(
            {
                "role": "user",
                "content": _bounded(output) + _rounds_left(after(index)),
            }
        )
    if not concluded and not stopped:
        stopped = "the judge did not conclude"
    outputs = "\n".join(item.output for item in done)
    verdicts: list[Verdict] = []
    for check in checks:
        raw = given.get(check.id)
        if raw is None:
            verdicts.append(
                Verdict(check.id, "not_proven", stopped or "no verdict given")
            )
            continue
        status = raw.get("status")
        verdicts.append(
            Verdict(
                check.id,
                cast(Status, status) if status in STATUSES else "not_proven",
                _text(raw.get("evidence") or "", EVIDENCE_CHARACTERS),
            )
        )
    failed = [verdict for verdict in verdicts if verdict.status == "failed"]
    by_id = {check.id: check for check in checks}
    readings = await asyncio.gather(
        *(
            _confirm(
                said, by_id[verdict.id], verdict, shown, outputs, model, usage, left()
            )
            for verdict in failed
        )
    )
    for verdict, reading in zip(failed, readings):
        verdict.second_reader = reading
        verdict.first_status = "failed"
        if reading.decision != "confirmed":
            # The second reader confirms a failure or casts doubt on it; it
            # never turns one into a proof (its own reading may be the wrong
            # one). The judge's evidence stays with the verdict.
            verdict.status = "not_proven"
            verdict.disputed = True
    completed = (len(requested), sum(name in given for name in requested))
    closed = (len(ending), sum(name in given for name in ending))
    return verdicts, summary or stopped, done, could_not_run, completed, closed


def conclude(
    messages: Sequence[str],
    files: Sequence[Delivered],
    exam: Exam | None,
    usage: Usage,
    *,
    deliverable_asked: bool | None = None,
    started: float | None = None,
    standing: str | None = None,
) -> Result | None:
    """The result when no judgement is needed, else None: nothing delivered
    although a deliverable was asked (failed), no exam (nothing can be
    proven), an exam without any check about a file (not applicable). An
    exam that has checks about files never ends not applicable: when this
    turn delivered nothing and the latest message asks for no file, the
    state the earlier turns left stands (standing, STANDING_RESULT), and
    without one nothing is proven."""
    said = person_messages(messages)
    refused = refusals(files)
    files = received(files)

    def result(state: State, reason: str, verdicts: list[Verdict]) -> Result:
        return Result(
            state,
            exam=exam,
            verdicts=verdicts,
            reason=reason,
            calls=usage.calls,
            failed_calls=list(usage.failed),
            cost_eur=usage.cost_eur,
            seconds=time.monotonic() - started if started is not None else 0.0,
            files=len(files),
            retried_calls=list(usage.retried),
        )

    # What the caller knows of the latest message decides when it says so;
    # otherwise the exam of all the person's messages does.
    asked = (
        deliverable_asked
        if deliverable_asked is not None
        else deliverable_expected(exam, len(said), standing)
    )
    if not files and asked:
        checks = exam.file_checks() if exam is not None else []
        return result(
            "failed",
            "nothing_delivered",
            [
                Verdict(
                    check.id,
                    "failed",
                    "; ".join(
                        [
                            NOTHING_DELIVERED,
                            *(refusal_note(*item) for item in refused.items()),
                        ]
                    ),
                )
                for check in checks
            ],
        )
    if exam is None:
        # Without an exam nobody knows what was asked: nothing is proven.
        return result("not_proven", "no_exam", [])
    if not exam.file_checks():
        return result(
            "not_applicable",
            "no_check_about_a_file" if files else "no_file_asked_none_delivered",
            [],
        )
    if not files:
        if (
            standing in get_args(State)
            and standing != "not_proven"
            and standing != "not_applicable"
        ):
            return result(cast(State, standing), STANDING_RESULT, [])
        return result("not_proven", NOTHING_TO_EXAMINE, [])
    return None


def with_refusals(
    exam: Exam, verdicts: Sequence[Verdict], refused: Mapping[str, str]
) -> None:
    """Complete the evidence of a failed or disputed check about a file the
    project refuses with the reason, when the judge did not quote it: what is
    sent back for a repair then says what to correct. A check is about the
    file when it, or its evidence, names it."""
    by_id = {check.id: check for check in exam.checks}
    for verdict in verdicts:
        check = by_id.get(verdict.id)
        if check is None or not (verdict.status == "failed" or verdict.disputed):
            continue
        about = "\n".join((check.statement, check.expected, verdict.evidence))
        for name, reason in refused.items():
            if PurePosixPath(name).name in about and reason not in verdict.evidence:
                verdict.evidence += f" [{refusal_note(name, reason)}]"


async def examine(
    messages: Sequence[str],
    files: Sequence[Delivered],
    model: ModelCaller,
    instruments: Instruments,
    *,
    exam: Exam | None = None,
    observation: Observation | None = None,
    deliverable_asked: bool | None = None,
    earlier: Sequence[FileObservation] = (),
    usage: Usage | None = None,
    observe_seconds: float = OBSERVE_SECONDS,
    judge_seconds: float = JUDGE_SECONDS,
    standing: str | None = None,
    material: Material | None = None,
    versions: Any = None,
) -> Result:
    """Examine what was delivered for the person's messages. Never raises.

    messages: the person's own messages, oldest first. files: what was
    delivered. exam and observation: given when already made (the product
    writes the exam while the work is done and observes before the workspace
    goes), else made here. deliverable_asked: whether the latest message asks
    for a file, when the caller knows; unknown, the exam says. earlier: the
    observations of files delivered after earlier messages and not delivered
    again. usage: the calls already made for this examination. material: the
    files the person provided to the work, already read (given data shown to
    the judge and the second reader in a section of the observation).
    versions: the versions the project held of the delivered files
    (file_versions.FileVersions), listed in the observation and read by the
    judge's "read" action."""
    from services.orchestrator.examiner_observe import (
        format_of,
        observe,
        with_material,
    )

    started = time.monotonic()
    usage = usage if usage is not None else Usage()
    if exam is None:
        exam = await write_exam(messages, model, usage)
    early = conclude(
        messages,
        files,
        exam,
        usage,
        deliverable_asked=deliverable_asked,
        started=started,
        standing=standing,
    )
    if early is not None:
        return early
    assert exam is not None
    observed_in = 0.0
    if observation is None:
        observation = await observe(files, instruments, observe_seconds)
        observed_in = time.monotonic() - started
    # A refused file is no delivered file: the observation says so, and no
    # action opens it.
    refused = refusals(files)
    files = received(files)
    unread: list[str] = []
    if material is not None:
        with_material(observation, material)
        unread = ["material:unreadable" for item in material.files if item.unreadable]
    if versions is not None:
        observation.versions = versions.fact()
    judging = time.monotonic()
    verdicts, summary, rounds, could_not_run, completed, closed = await judge(
        exam,
        messages,
        files,
        observation,
        model,
        instruments,
        usage,
        earlier=earlier,
        seconds=judge_seconds,
        versions=versions,
    )
    with_refusals(exam, verdicts, refused)
    return Result(
        overall(exam, verdicts),
        exam=exam,
        verdicts=verdicts,
        summary=summary,
        observation=observation.text(),
        observed=list(observation.files),
        rounds=rounds,
        calls=usage.calls,
        failed_calls=list(usage.failed),
        cost_eur=usage.cost_eur,
        seconds=time.monotonic() - started,
        could_not_run=[*observation.could_not_run, *unread, *could_not_run],
        formats=[format_of(file.name) for file in files],
        files=len(files),
        retried_calls=list(usage.retried),
        observe_seconds=observed_in,
        judge_seconds=time.monotonic() - judging,
        provided=len(observation.material),
        missing_verdicts_asked=completed[0],
        missing_verdicts_given=completed[1],
        final_verdicts_asked=closed[0],
        final_verdicts_given=closed[1],
    )


def files_from_folder(
    folder: str | Path, after_message: int | None = None
) -> list[Delivered]:
    """Every file under a folder as a delivered file, named by its path
    inside the folder (for an offline examination)."""
    root = Path(folder)
    return [
        Delivered(path.relative_to(root).as_posix(), path.read_bytes(), after_message)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    ]


def cost_of(value: object) -> Decimal:
    """A cost a model service reported, as a finite non-negative amount."""
    try:
        cost = Decimal(str(value or 0))
    except (InvalidOperation, ValueError):
        return Decimal(0)
    return cost if cost.is_finite() and cost > 0 else Decimal(0)
