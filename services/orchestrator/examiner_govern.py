"""The examiner governs a Work turn: ATLAS_EXAMINER=govern (lot 2).

A result is presumed NOT done until proven. "Done" is a state the examiner
grants on evidence, never the writer's own claim; whatever exists is always
delivered, with its real state; a failed check sends the work back while the
turn's time and budget allow; the state of the work survives a failed turn.

- The exam is the writer's definition of done. As soon as the audited exam
  exists (it is written while the workspace is prepared), the loop gives its
  checks to the writer with the turn's other context (context: at the first
  round, or at the next one when the exam arrives later).
- Before the final answer, the delivered files are observed and judged in the
  turn (at_final, called by the loop when the model answers without a tool
  call), under a "checking the result" status. A turn that stops for another
  reason is examined on what exists, after its files are saved (close), on a
  reserve of time and budget kept from the loop's share (loop_limits).
- Repair on evidence. Each failure goes back to the writer with
  what was expected and what was observed, while the turn can afford a
  repair, another examination and the reply (affordable). The request also
  lists the checks the same examination proved, as conditions that must
  remain true: a writer told only what failed repairs that check alone, and
  made a guide fit its page by breaking the order of its parts.
  After a repair the result is examined again in full. A check that was
  proven in the examination a repair answered and fails after it is a
  regression: it
  goes back once, named as broken by the last change, with the checks still
  failed that may go back. Repairs stop when a round proves no more
  critical check than the examination it answers and broke nothing that was
  never sent back (trading one failure for another is not the end of the
  repair), when every failed check was already sent back REPAIR_SENDS times
  (a check the writer cannot fix is not asked again and again), when repairs
  and their examinations have taken REPAIR_SHARE of the loop's time or cost,
  or when the envelope is spent. The first repair is not counted against
  that share.
- The best examined version is kept (_rank): the one that proves the most
  critical checks and, between versions that prove as many, the one that
  keeps the most of what the turn's first examination proved (a repair must
  not cost the person something they already had); the earliest when they
  are still equal. A judged version that has files always comes before a
  moment at which nothing was delivered. When that is not the last examined
  version, its bytes are published again as the current version of the file
  (the publisher keeps what it published), a file the last version no
  longer has included, and the evidence says so, with the checks the later
  version no longer met when that decided; when it cannot be done, the last
  version stays and the record says that the better one was not restored.
- The existing check layers stand aside while the examiner rules
  (examiner_turn.governs). It does not rule, and they work as before, when no
  independent model may be asked at the turn's privacy level, from a final
  answer with no delivered file to judge until the writer works again, and
  while the examiner could not judge what exists (no exam, calls refused).
- Changed versions of files the person already has are examined like
  delivered files, as the bytes the turn wants to write: a project file
  edited in the workspace (read from the workspace before each examination)
  and a new version published over an existing file. The person's approval
  is asked once, when the work is over, for the bytes the last examination
  read (propose, before_save): no approval is asked for a version a repair
  will replace. The reply and its status block say, from the approvals as
  they really stand, which changes await approval or were not applied, and
  that the project file is unchanged.
- A file the turn wrote and the project would refuse to store (refused_files)
  is said to the writer before anything is examined, once, while the turn can
  still correct it. It is never examined as a delivered file: the examination
  reads that it was written, that the person does not receive it, and why, so
  a check it fails goes back with that reason; and no version of it is put
  back in place of another, since the project would refuse it again.
- The turn's state comes from the evidence. A turn that delivered something
  the person can use ends completed whatever the examiner's state: the
  status block and the reply say which checks failed and which could not be
  verified. Only a turn that delivered nothing usable (no file although one
  was asked, or files nobody can open) ends failed. not_proven,
  not_applicable and a result that only restates what earlier turns left
  leave the turn's own outcome as it was. The examiner's own state is kept
  as it is in the event and the store, beside the outcome reported. A turn
  whose work stopped by itself (a repeated failure, a limit, a provider
  error) is never reported proven unless the examination read the bytes
  that are delivered and proved every critical check of the files
  (_proof_withheld; the record says why in proof_withheld).
- A turn one of its limits stopped keeps what it did. Nothing was examined
  yet: the bytes it leaves are examined first, on the reserve, then the person
  is asked to approve each changed file, once, as at the end of a finished
  turn (before_save). When nobody could judge them (the judge failed, no time,
  no exam), what was delivered is delivered, not verified: the turn ends
  completed, and code says why the work stopped, what its last test run gave
  and that nothing else was verified (_stands). "Nothing usable" is said only
  of a turn that left nothing.
- A turn that delivered nothing new while an earlier examined result of the
  session exists says what is true of the files that exist (Standing): first
  that the request was not carried out and that the project files are as
  they were, then what the earlier evidence proved of them, then the checks
  the new request added, as not done. It never lists as failed the checks
  the existing files still meet. The examiner's own state for the turn
  stays what it is (failed: nothing was delivered although a file was
  asked), and the turn ends failed as before.
- The plan the person sees closes on what the examiner reported
  (work_plan.examined): finished when a usable result was delivered, stopped
  when nothing usable or nothing new was.
- The reply is written from the evidence: one call of the turn's own model
  reads the evidence table and the writer's draft, then code adds a status
  block made of counts and of the statements of the checks that failed or
  could not be verified (the examined_ entries of work_progress.PLAN_LABELS). The exam's checks
  about the reply are given to that call as requirements, judged once on its
  text, and a failure allows one rewrite. A reply is never cut: a call that
  failed (its answer ran out of room, or anything else) is made once more
  with the whole room for the reply, and when no complete reply exists the
  writer's own complete draft is kept if the evidence proves the result;
  otherwise the status block speaks alone.
- What the turn leaves is stored for the session whatever its outcome
  (settle): the exam, the evidence, the state, the delivered files and why
  the turn stopped. The next turn of the session, or the same turn run again
  after a failure, starts with it (earlier): the turns that did not complete
  are placed in the writer's history where they were said, each as it was
  said (the person's own words, then what was answered), and the state of
  the work is a note of the service in that history. A message that only
  asks to go on is then read after its own request; the file the failed turn
  delivered is given as the conversation's current file (lost_answers); and
  the exam says that a file is awaited (Exam.awaits_file): the turn is
  examined against the whole exam, never as a turn that asked for nothing.
  A turn that delivers no file leaves the judgement of the earlier files
  standing in the store (_record).

Costs: every call made here is counted in the turn's spend and time. An
examination the envelope cannot afford is not made: the state is not_proven
and says why.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import PurePosixPath
import time
from typing import Any, TypeVar

from packages import privacy
from services.orchestrator import examiner, examiner_store
from services.orchestrator import refused_files as refusing
from services.orchestrator.examiner import (
    AS_IT_IS,
    REFUSED,
    Delivered,
    Exam,
    FailedCall,
    FileObservation,
    Material,
    Result,
    Verdict,
    received,
    refusals,
)
from services.orchestrator.examiner_turn import (
    STANDING_FILES,
    STEP,
    Complete,
    Examination,
    ProductInstruments,
    budget,
    base_places,
    changed_versions,
    current,
    governing,
    held_files,
    log_event,
    refused_files,
)

log = logging.getLogger(__name__)

# One examination inside the turn (ATLAS_EXAMINER_GOVERN_SECONDS), and the
# least time one is started with.
EXAMINE_SECONDS = 240.0
MIN_EXAMINE_SECONDS = 30.0
OBSERVE_SECONDS = 60.0
# How long an examination waits for an exam that is still being written. A
# final answer without any file waits for it as long as the turn can then
# still pay the work it may ask for (Governed._missing).
EXAM_WAIT_SECONDS = 60.0
# Kept from the loop's share of the turn for the last examination and the
# reply: this much time and cost, at most these shares of the turn's own.
RESERVE_SECONDS = 180.0
RESERVE_SHARE = 0.25
RESERVE_EUR = Decimal("0.30")
RESERVE_COST_SHARE = Decimal("0.2")
# The least budget an examination is started with.
MIN_EXAMINE_EUR = Decimal("0.02")
# Kept of the loop's time after an examination, for the writer's next round.
ANSWER_SECONDS = 30.0
# The reply written from the evidence.
REPLY_SECONDS = 60.0
# Room for the reply: the most the gateway gives a call that writes no file.
# The model's own reasoning counts against the same limit; the second
# attempt of a call that failed is made without it, the whole room for the
# reply.
REPLY_TOKENS = 6000
# The share of what a stopped turn has left that its examination leaves to the
# person's approvals, at most APPROVAL_SECONDS.
APPROVAL_SHARE = 1 / 3
# The least time a second attempt of the reply is started with.
REPLY_AGAIN_SECONDS = 20.0
DRAFT_CHARACTERS = 12000
# What the next turn is told of each check's evidence.
STATE_EVIDENCE_CHARACTERS = 300
# Reading what the turn changed in its workspace, before an examination.
EXPORT_SECONDS = 70.0
# Reading the person's messages from the transcript, before the work starts
# (two calls of the project's service, each with its own bound of 10 s).
SAID_SECONDS = 25.0
# How many times one failed check goes back to the writer in a turn: a check
# that failed again after a repair that targeted it gets one more attempt,
# never a third (what the writer cannot fix is said to the person instead).
REPAIR_SENDS = 2
# The share of the loop's time and cost that repairs and their examinations
# may take in all, counted from the first repair request. The first pass is
# the work and a repair corrects it: correcting never takes more than half
# of what the rest of the loop has. Measured on governed turns, a repair
# cycle takes about 110 s (34 s of rewriting, 76 s of judgement): on the
# default limit (1200 s, 990 s for the loop) a third is 330 s, which holds
# the two cycles that two sends per check can use even when they run half
# as long again as measured; a quarter (247 s) would refuse the second one
# as soon as a cycle is slow. On a turn of 600 s a third is 140 s, one
# cycle. A first repair is never refused by the share (a short turn still
# corrects once when its envelope affords it): the share bounds what follows.
REPAIR_SHARE = 1 / 3
# The ends of the repairs that say the writer does not manage: another one may
# (for_another_writer). The others say that the turn cannot pay a repair.
GAINED_NOTHING = ("no_critical_check_gained", "checks_already_sent")
# The step shown while the result is examined (work_progress.STEPS).
STATUS_TOOL = "examine_result"
# The states in which nothing was judged: the evidence decides in the others.
UNDECIDED = frozenset({"not_proven", "not_applicable"})

DEFINITION = (
    "Definition of done for this work. An independent examiner wrote these "
    "checks from the person's messages alone, without seeing your work. When "
    "you give your final answer, the delivered files are examined against "
    "them before the answer is accepted: a check that fails comes back to "
    "you for repair, and the person is told what is proven and what is not. "
    "Work until every check holds:\n"
)
REPAIR = (
    "The delivered result was examined against the definition of done before "
    "your answer was accepted, and it does not pass. Each check below failed: "
    "what must be true, what was expected, and what the examiner observed in "
    "the delivered files.\n{failures}\n{regressed}"
    "{kept}Repair the files so "
    "that every check holds, each one where it is:\n{files}\nThen answer. "
    "Change only what the failed checks need: what already holds must stay as "
    "it is. The result will be examined again in full."
)
# Said with the failed checks that the last repair broke.
REPAIR_REGRESSED = (
    'The checks marked "regression" were proven before your last change and '
    "fail now: that change broke them. Put them right again without undoing "
    "what the change repaired.\n"
)
REGRESSION = "proven before your last change, failing after it"
# Said with the checks the same examination proved: the conditions of a repair.
REPAIR_KEPT = (
    "These checks are proven on the same files. They are conditions of the "
    "repair: each must remain true. Fix the failed checks without breaking "
    "these.\n{proven}\n"
)
# How each examined file is repaired, by how it reached the examiner.
REPAIR_PUBLISHED = "published in this turn: publish it again under the same name"
REPAIR_PROPOSED = (
    "new version of a file the person already has, held until the turn ends: "
    "publish the repaired version again under the same path"
)
REPAIR_NEW = (
    "file written in the workspace at {path} (delivered when the turn ends): "
    "edit it again there"
)
REPAIR_IN_PLACE = (
    "project file changed in the workspace at {path}: edit it again there (the "
    "person is asked to approve the change when the turn ends)"
)
REPAIR_REFUSED = (
    "written in the workspace at {path}, but the project refuses to store it "
    "as it is, so the person does not receive it: {reason}. Correct it there"
)
PROPOSED = (
    "The new version of {path} is ready and held: it is examined first, and "
    "the person is asked to approve the overwrite when the turn ends. The "
    "project file is unchanged until they approve. Publish it again only to "
    "change it. Never say that the file was updated: say that its new version "
    "awaits their approval."
)
# Behind the chat nobody is asked: the version is applied when the turn ends.
HELD = (
    "The new version of {path} is ready and held: it is examined first, and it "
    "takes the place of the current one when the turn ends. Publish it again only "
    "to change it."
)
# The time to propose a held version to the person, who answers during the
# turn or after it (waiting_changes.py), and the least it is started with.
APPROVAL_SECONDS = 45.0
MIN_APPROVAL_SECONDS = 10.0
NOTHING = (
    "No file has been delivered in this turn, and the definition of done "
    "expects one. These checks cannot hold without it:\n{checks}\nBuild the "
    "file and deliver it now, then answer."
)
STATE = (
    "Note from the service, not from the person. State of the work so far in "
    "this conversation, as an independent examiner recorded it when the "
    "previous turn ended. Resume from it instead of starting again: the "
    "files listed exist in the project; keep what is proven, repair what "
    "failed in those files (a new version under the same path, not another "
    "file) and finish what is missing. A message of the person that only "
    "asks to go on refers to this work.\n"
)
# Said with the changes of project files a turn ended without applying: the
# checks were judged on the changed version, and the project holds the other.
NOT_APPLIED = (
    "The checks above were judged on the changed versions of these files. "
    "Those versions were not applied: each project file is as it was before "
    "the change. The changed versions that were kept are listed in kept_work, "
    "with where they are; any other has to be made again from the project file."
)
# The person's earlier messages a later turn's history does not hold, because
# their turns did not complete: what the work is about.
UNHEARD = (
    "Earlier messages of the person in this work, oldest first, whose turns "
    "did not complete (failed, stopped or set aside): the conversation above "
    "does not show them. They say what the work is; the latest message may "
    "only ask to go on.\n"
)
UNHEARD_MESSAGES = 10
# As much of each as the chat carries of its own earlier turns into Work.
UNHEARD_CHARACTERS = 8000
REPLY_SYS = """You write the assistant's final reply to a person, after their request was worked on and the \
result was examined by an independent examiner. You receive one JSON object: the person's messages, the files \
delivered, the examination (its overall state and, for each check, what had to be true, its status and the \
evidence), why the work stopped if it did, the requirements the reply itself must meet, and the draft the worker \
wrote before the examination.

Write the reply:
- Say briefly what is delivered. The links to the files are added after your text by the system: write no link, no \
path and nothing about where the links are.
- State as done or as correct only what the evidence proves. Never claim more than the examination shows.
- When "the_person_receives" says files, the work is delivered: never call it failed, stopped or not completed \
because a check failed or could not be verified. Say what is delivered, then what does not meet the request. Only \
when it says nothing usable do you say that the work did not produce a usable result, and why.
- When "the_person_receives" says nothing new, say first that this request was not carried out and that the \
existing files are as they were before it; then, briefly, what the earlier examination showed of those files, and \
what was asked now and is not done. Never present the existing files as failed, missing or changed.
- Name plainly each check that failed or could not be verified, and why, in the person's own terms: no check \
identifier, no technical vocabulary of the examination.
- When a file was written but could not be stored, say that the person does not receive it, and why.
- When an earlier version was put back because it passed more checks, say so in one sentence.
- When a change of a file the person already has awaits their approval, or was not applied, say so plainly and say \
that the project file is unchanged. Never say such a file was updated.
- Keep from the draft what the person asked to receive in the conversation itself (an explanation, a summary, an \
answer to a question), unless the evidence contradicts it. Leave out its claims about the files that the evidence \
does not prove.
- Meet every requirement listed for the reply.
- No apology, no account of how the examination went, no offer of more work.
Reply with the text of the reply only."""

T = TypeVar("T")


def examine_seconds() -> float:
    try:
        value = float(os.environ.get("ATLAS_EXAMINER_GOVERN_SECONDS", ""))
    except ValueError:
        return EXAMINE_SECONDS
    return value if MIN_EXAMINE_SECONDS <= value <= 900 else EXAMINE_SECONDS


@dataclass
class Examined:
    """One examination of what was delivered at one moment of the turn."""

    result: Result
    files: list[Delivered]
    # The delivered names and bytes: two examinations of the same key read
    # the same version.
    key: frozenset[str]
    proven_critical: int
    seconds: float = 0.0
    cost: Decimal = Decimal(0)


@dataclass
class Closing:
    """What the examiner decided for the end of the turn."""

    state: str
    # True when the evidence decides the turn's state and its reply.
    decides: bool = False
    # The reply written from the evidence (None: the turn's own text stays).
    text: str | None = None
    # The status block code adds after the reply and its links.
    block: str = ""
    restored: list[str] = field(default_factory=list)
    # True when the evidence decides and nothing usable was delivered: the
    # only case in which the examiner ends the turn failed.
    nothing_usable: bool = False
    # True when nobody could judge what a stopped turn delivered: the files
    # are delivered all the same, and text says that they are not verified.
    stands: bool = False
    # The outcome the person is told, beside the examiner's own state:
    # "proven", "delivered_with_open_checks", "delivered_not_verified" (stands),
    # "nothing_usable", "nothing_new"
    # (nothing delivered in this turn, the files an earlier turn left stand
    # as they were examined), or "own" when the turn's own outcome stands.
    reported: str = "own"
    # Why a result the examiner states proven is not reported proven ("" when
    # it is, or when the state is another): Governed._proof_withheld.
    withheld: str = ""


@dataclass
class Proposal:
    """A new version of a file the person already has, held until the turn
    ends: what deliver needs to publish it once the person approved."""

    document: Any
    path: PurePosixPath
    folder: dict[str, Any]
    strategy: str
    versions: list[str]


@dataclass
class Standing:
    """What is true of the files that exist when a turn delivered nothing
    new: what an earlier turn's evidence says of them (the statements of its
    exam, by status), and what this turn's request added and did not do."""

    files: list[str]
    proven: list[str]
    failed: list[str]
    unproven: list[str]
    # The checks that stem from the person's latest message.
    asked: list[str]


# The failed checks an approval card lists at most.
MAX_OPEN = 20


def key_of(files: Sequence[Delivered]) -> frozenset[str]:
    """What identifies an examined version: the bytes of its files. A file
    read in the workspace and the same bytes saved under their final name are
    one version; bytes the project refuses are not the version that delivers
    them."""
    return frozenset(
        hashlib.sha256(file.content).hexdigest()
        + (REFUSED if file.state == REFUSED else "")
        for file in files
    )


def verification(state: str) -> dict[str, Any]:
    """The examination's outcome as a Work tool event carries a check
    (deliverable_check.verification): the plan closes its check step only on
    "passed"."""
    if state == "proven":
        status, reason = "passed", "every check of the request is proven"
    elif state in {"partial", "failed"}:
        status, reason = "failed", "a check of the request failed or is not proven"
    else:
        status, reason = "not_run", "the result could not be examined"
    return {"status": status, "command": None, "exit_code": None, "reason": reason}


def repair_request(
    result: Result,
    files: dict[str, str] | None = None,
    only: Sequence[str] | None = None,
    regressed: Sequence[str] = (),
) -> str:
    """What the writer is told with a result that failed checks: the failed
    checks, then the checks the same examination proved, as conditions that
    must remain true. files says, for each examined file, how it is repaired;
    only names the failed checks that go back (all of them when None);
    regressed, those the last repair broke, said as such."""
    failures = [
        {**failure, "regression": REGRESSION} if failure["id"] in regressed else failure
        for failure in examiner.failures(result)
        if only is None or failure["id"] in only
    ]
    proven = examiner.proven(result)
    return REPAIR.format(
        failures=json.dumps(failures, ensure_ascii=False, indent=1),
        regressed=REPAIR_REGRESSED
        if any("regression" in failure for failure in failures)
        else "",
        kept=REPAIR_KEPT.format(proven=json.dumps(proven, ensure_ascii=False, indent=1))
        if proven
        else "",
        files=json.dumps(files or {}, ensure_ascii=False, indent=1),
    )


def usable(final: Examined) -> bool:
    """Whether the person received something they can use: at least one
    delivered file that the observation did not find impossible to open."""
    unreadable = {item.name for item in final.result.observed if item.unreadable}
    return any(file.name not in unreadable for file in received(final.files))


def files_left(previous: dict[str, Any]) -> list[str]:
    """The files a stored result says exist: those its turn delivered, else
    the ones it kept from earlier turns."""
    for kept in ("delivered", "standing"):
        listed = previous.get(kept)
        names = [
            str(item.get("name"))
            for item in (listed if isinstance(listed, list) else [])
            if isinstance(item, dict) and item.get("name")
        ]
        if names:
            return names
    return []


def standing_state(
    previous: dict[str, Any] | None, result: Result, messages: int
) -> Standing | None:
    """What stands when this turn delivered nothing although a file was
    asked (result) and the session's latest stored result (previous) holds a
    judgement of files that exist; None otherwise. messages is the number of
    the person's messages: a check of this turn's exam that stems from the
    last one is what the new request added."""
    if result.reason != "nothing_delivered" or not isinstance(previous, dict):
        return None
    files = files_left(previous)
    raw_exam = previous.get("exam")
    checks = raw_exam.get("checks") if isinstance(raw_exam, dict) else None
    statements = {
        str(check.get("id")): str(check.get("statement") or "").strip()
        for check in (checks if isinstance(checks, list) else [])
        if isinstance(check, dict)
    }
    by_status: dict[str, list[str]] = {status: [] for status in examiner.STATUSES}
    verdicts = previous.get("verdicts")
    for verdict in verdicts if isinstance(verdicts, list) else []:
        if not isinstance(verdict, dict):
            continue
        statement = statements.get(str(verdict.get("id")))
        status = str(verdict.get("status"))
        if statement and status in by_status:
            by_status[status].append(statement)
    if not files or not any(by_status.values()):
        return None
    known = set(by_status["proven"])
    asked = [
        check.statement.strip()
        for check in (result.exam.file_checks() if result.exam is not None else [])
        # In the same words as a check the existing files already prove: not
        # something the new request added.
        if check.turn >= messages and check.statement.strip() not in known
    ]
    return Standing(
        files, by_status["proven"], by_status["failed"], by_status["not_proven"], asked
    )


def standing_block(language: str, standing: Standing, stopped: str = "") -> str:
    """The status of a turn that delivered nothing new, in the person's
    language: first that the request was not carried out and that the
    project files are as they were; then the state of the existing files as
    last examined, with the checks that failed or could not be verified
    then; then what the new request asked, as not done."""
    from packages.addressing import addressed_table
    from services.orchestrator.work_progress import PLAN_LABELS

    words = addressed_table(PLAN_LABELS.get(language, PLAN_LABELS["en"]), language)
    total = len(standing.proven) + len(standing.failed) + len(standing.unproven)
    lines = [
        words["examined_nothing_new"],
        words["examined_standing_counts"].format(
            proven=len(standing.proven),
            total=total,
            failed=len(standing.failed),
            open=len(standing.unproven),
        ),
    ]
    for key, statements in (
        ("examined_failed_item", standing.failed),
        ("examined_open_item", standing.unproven),
        ("examined_not_done_item", standing.asked),
    ):
        lines.extend("- " + words[key].format(statement=item) for item in statements)
    if stopped:
        lines.append(words["examined_stopped"].format(reason=stopped))
    return "\n".join(lines)


def last_test_run(tools: Any) -> dict[str, str] | None:
    """What the turn's last test command gave ("passed", "failed", or
    "not_run" when its result proves nothing for the files as they are now),
    or None when it ran none."""
    from services.orchestrator.code_verification import Verification

    found = getattr(tools, "verification", None)
    if not isinstance(found, Verification):
        return None
    status = found.status()
    if status.command is None:
        return None
    return {
        "status": status.status,
        "command": status.command[:STATE_EVIDENCE_CHARACTERS],
        "note": status.reason,
    }


def plan_of(tools: Any) -> list[dict[str, str]]:
    """The writer's own plan as it stood, each step with its status."""
    try:
        listed = tools.workspace.metadata().get("plan")
    except Exception:  # noqa: BLE001 - the state is told without it
        return []
    return [
        {
            key: str(value)[:STATE_EVIDENCE_CHARACTERS]
            for key, value in step.items()
            if isinstance(value, str)
        }
        for step in (listed if isinstance(listed, list) else [])[:20]
        if isinstance(step, dict)
    ]


def state_of_work(previous: dict[str, Any] | None) -> str:
    """The compact state the next turn starts with, from the stored result
    of the session's latest turn ("" when it holds nothing to resume)."""
    if not isinstance(previous, dict):
        return ""
    raw_exam = previous.get("exam")
    checks = raw_exam.get("checks") if isinstance(raw_exam, dict) else None
    by_id = {
        str(check.get("id")): check
        for check in (checks if isinstance(checks, list) else [])
        if isinstance(check, dict)
    }
    proven: list[str] = []
    failed: list[dict[str, Any]] = []
    unproven: list[dict[str, Any]] = []
    verdicts = previous.get("verdicts")
    for verdict in verdicts if isinstance(verdicts, list) else []:
        if not isinstance(verdict, dict):
            continue
        check = by_id.get(str(verdict.get("id")))
        if check is None:
            continue
        statement = str(check.get("statement") or "")
        entry = {
            "must_be_true": statement,
            "expected": str(check.get("expected") or ""),
            "observed": str(verdict.get("evidence") or "")[:STATE_EVIDENCE_CHARACTERS],
        }
        if verdict.get("status") == "proven":
            proven.append(statement)
        elif verdict.get("status") == "failed":
            failed.append(entry)
        else:
            unproven.append(entry)
    delivered = previous.get("delivered")
    names = files_left(previous)
    stopped = str(previous.get("stop_reason") or "")
    ended = str(previous.get("terminal") or "")
    ended = "" if ended == "completed" else ended
    unapplied = [
        str(item.get("name"))
        for item in (delivered if isinstance(delivered, list) else [])
        if isinstance(item, dict)
        and item.get("name")
        and item.get("state") in {"not_applied", "awaiting_approval"}
    ]
    if not (names or proven or failed or unproven or stopped or ended):
        return ""
    state = {
        "files_delivered_so_far": names,
        "state_of_the_result": str(previous.get("state") or ""),
        "checks_proven": proven,
        "checks_failed": failed,
        "checks_not_proven": unproven,
        **({"previous_turn_ended": ended} if ended else {}),
        **({"previous_turn_stopped_because": stopped} if stopped else {}),
        **(
            {"last_test_run": previous["last_test_run"]}
            if previous.get("last_test_run")
            else {}
        ),
        **(
            {"plan_when_it_ended": previous["plan"]}
            if previous.get("plan") and (stopped or ended)
            else {}
        ),
        **(
            {
                "changes_not_applied_to_the_project_files": unapplied,
                "about_the_changes_not_applied": NOT_APPLIED,
            }
            if unapplied
            else {}
        ),
        **(
            {"earlier_version_put_back": previous["restored"]}
            if previous.get("restored")
            else {}
        ),
    }
    return STATE + json.dumps(state, ensure_ascii=False, indent=1)


def status_block(
    language: str,
    result: Result,
    *,
    restored: Sequence[str] = (),
    not_restored: Sequence[str] = (),
    stopped: str = "",
    unkept: Sequence[str] = (),
    regressed: Sequence[str] = (),
) -> str:
    """The status code adds to the reply: counts, then the statement of each
    check that failed or could not be verified, in the person's language
    (the statements are the exam's own, written in that language). How each
    changed project file stands is said once, by file_states.lines."""
    from packages.addressing import addressed_table
    from services.orchestrator.work_progress import PLAN_LABELS

    words = addressed_table(PLAN_LABELS.get(language, PLAN_LABELS["en"]), language)
    lines: list[str] = []
    if not examiner.judged(result):
        # Nothing new was to be examined: no line says an examination failed.
        if (
            result.state == "not_proven"
            and result.reason != examiner.NOTHING_TO_EXAMINE
        ):
            lines.append(words["examined_not_verified"])
    else:
        by_id = (
            {check.id: check for check in result.exam.checks}
            if result.exam is not None
            else {}
        )
        counted = {
            status: [v for v in result.verdicts if v.status == status]
            for status in examiner.STATUSES
        }
        lines.append(
            words["examined_counts"].format(
                proven=len(counted["proven"]),
                total=len(result.verdicts),
                failed=len(counted["failed"]),
                open=len(counted["not_proven"]),
            )
        )
        for key, status in (
            ("examined_failed_item", "failed"),
            ("examined_open_item", "not_proven"),
        ):
            for verdict in counted[status]:
                check = by_id.get(verdict.id)
                if check is not None:
                    lines.append(
                        "- " + words[key].format(statement=check.statement.strip())
                    )
    # regressed: what the person had, proven, before this turn's change.
    if regressed:
        lines.append(
            words["examined_regressed"].format(
                checks="; ".join(statement.strip() for statement in regressed)
            )
        )
    # unkept: what the later version no longer met, when that is why the
    # earlier one is the better (it proved as many critical checks).
    checks = "; ".join(unkept)
    if restored:
        lines.append(
            words["examined_restored_lost" if unkept else "examined_restored"].format(
                files=", ".join(restored), checks=checks
            )
        )
    if not_restored:
        lines.append(
            words[
                "examined_not_restored_lost" if unkept else "examined_not_restored"
            ].format(files=", ".join(not_restored), checks=checks)
        )
    if stopped and examiner.judged(result):
        lines.append(words["examined_stopped"].format(reason=stopped))
    return "\n".join(lines)


class Governed(Examination):
    """The examination that governs one Work turn (the module's description)."""

    governed = True

    def __init__(
        self,
        messages: Sequence[str],
        writer: str | None,
        broker: Any,
        session: str,
        *,
        request: Any = None,
        complete: Complete | None = None,
        conversation: str = "",
        base: Sequence[Any] = (),
    ) -> None:
        super().__init__(
            messages,
            writer,
            broker,
            session,
            complete=complete,
            conversation=conversation,
            base=base,
        )
        self.collector.previews = {}
        self.language = str(getattr(request, "lang", "") or "en")
        self.prose = str(getattr(request, "prose_lang", "") or "") or self.language
        self.question = str(getattr(request, "user_text", "") or "")
        # False when no independent examiner may be asked for this turn.
        self.available = True
        self.unavailable = ""
        # True from a final answer with nothing to judge until the writer
        # works again, and while the examiner could not judge what exists:
        # the layers then work as before.
        self.idle = False
        self.unable = False
        self.examined: list[Examined] = []
        # The examination the last repair request came from.
        self.handed: Examined | None = None
        self.repairs = 0
        # How many times each failed check went back to the writer, and the
        # loop's envelope with what repairs started from (time, spend).
        self.sent: dict[str, int] = {}
        # The checks a repair broke that went back as regressions, and what
        # the version replaced by an earlier one no longer met of what the
        # first examination proved, when that decided (statements).
        self.regressions: list[str] = []
        self.unkept: list[str] = []
        self.envelope: tuple[float, Decimal] | None = None
        self.repair_from: tuple[float, Decimal] | None = None
        self.repair_stop = ""
        self.missing_handed = False
        # Why the writer was not asked for a file although none was
        # delivered and nobody could say that none was expected ("" when it
        # was asked, or when the exam expects none).
        self.missing_stop = ""
        # Whether the turn's own guard already carries a missing file
        # (work_delivery.DeliverableGuard), set by the turn.
        self.guarded: Callable[[], bool] = lambda: False
        self.previous: dict[str, Any] | None = None
        self.told_state = self.told_exam = False
        self.instruments: ProductInstruments | None = None
        self.accounted = Decimal(0)
        self.restored: list[str] = []
        self.not_restored: list[str] = []
        self.answer_verdicts: list[Verdict] = []
        self.answer_rewritten = False
        # Where the reply's text comes from once the evidence decides:
        # "evidence" (written from it), "draft" (the writer's own, kept when
        # no reply could be written and the result is proven) or "none".
        self.reply_source = ""
        self.stop_reason = ""
        # New versions of files the person already has, held until the turn
        # ends (propose), by project path, with every version held so far.
        self.proposals: dict[str, Proposal] = {}
        self.documents: dict[str, Any] = {}
        self.applying = False
        # Project files changed in the workspace, as read before the last
        # examination: their workspace path, by project path.
        self.places: dict[str, str] = {}
        # The same for every file of the workspace, one already delivered too.
        self.where: dict[str, str] = {}
        self.in_place: list[Delivered] = []
        self.fresh: set[str] = set()
        # The workspace could not be read: what it holds is not known.
        self.changes_unread = False
        # The files of the workspace the project would refuse, as read then.
        self.refused: list[refusing.Refused] = []
        # The seconds each phase took, and when the last repair was asked.
        self.phases: dict[str, float] = {
            "exam_wait": 0.0,
            "workspace": 0.0,
            "observation": 0.0,
            "judgement": 0.0,
            "repair": 0.0,
            "approval": 0.0,
            "save": 0.0,
            "reply": 0.0,
        }
        self.repairing: float | None = None
        # The examination the loop ended on, while nothing changed since.
        self.settled: Examined | None = None
        # Changes of project files as their approvals really stand at the end.
        self.awaiting: list[str] = []
        self.unapplied: list[dict[str, str]] = []
        self.regressed: list[str] = []
        self.final: Examined | None = None
        self.closing: Closing | None = None
        governing.set(self)
        # A run of the turn made again reports for itself.
        self._tell_plan("")

    @staticmethod
    def _tell_plan(reported: str) -> None:
        """The plan the person sees closes on what the examiner reported
        (work_plan.ChatPlan.finish). Never raises."""
        try:
            from services.orchestrator import work_plan

            work_plan.examined(reported)
        except Exception as error:  # noqa: BLE001 - the plan closes as before
            log.warning("examiner_plan_untold error=%s", type(error).__name__)

    @property
    def rules(self) -> bool:
        """Whether the evidence decides for now (examiner_turn.governs)."""
        if not self.available or self.idle or self.unable:
            return False
        # An exam that could not be written leaves nothing to judge against.
        return not (self.exam.done() and self._exam_now() is None)

    # ---- before and during the loop ---------------------------------------------

    async def prepare(self) -> None:
        """Before the work starts, once the project's privacy level holds:
        what the session's latest turn left, and whether an independent
        examiner may be asked at this level. Never raises."""
        try:
            # Every message of the person, read from the transcript: the
            # writer's first round gets the ones its history lacks.
            await asyncio.wait_for(asyncio.shield(self.said), SAID_SECONDS)
        except Exception as error:  # noqa: BLE001 - the turn starts without them
            log.warning("examiner_messages_unread error=%s", type(error).__name__)
        try:
            self.previous = await asyncio.to_thread(
                examiner_store.latest, self.session, self.conversation
            )
        except Exception as error:  # noqa: BLE001 - the turn starts without it
            log.warning("examiner_state_unread error=%s", type(error).__name__)
        if privacy.owned_only():
            self.available, self.unavailable = False, "privacy_level"
        elif self.caller.judge_profile is None:
            self.available, self.unavailable = False, "no_independent_profile"

    def loop_limits(self, limits: Any) -> Any:
        """The loop's share of the turn: its limits less the reserve the last
        examination and the reply are made on, so that a turn the loop's own
        limit stops is still examined. The turn's limits do not change."""
        if not self.available:
            return limits
        seconds = min(RESERVE_SECONDS, limits.wall_clock * RESERVE_SHARE)
        cost = min(RESERVE_EUR, limits.cost * RESERVE_COST_SHARE)
        shared = replace(
            limits,
            wall_clock=max(0.0, limits.wall_clock - seconds),
            cost=limits.cost - cost,
        )
        self.envelope = (shared.wall_clock, shared.cost)
        return shared

    def _standing_state(self) -> str | None:
        """The state the session's latest turn left, if it left one."""
        return str((self.previous or {}).get("state") or "") or None

    def _exam_now(self) -> Exam | None:
        if not self.exam.done() or self.exam.cancelled():
            return None
        return self.exam.result() if self.exam.exception() is None else None

    def earlier(self) -> tuple[list[tuple[int, list[dict[str, object]]]], str]:
        """What the writer's history lacks, placed in it when the loop starts:
        each turn that did not complete as it was said (the person's own
        words, then what the transcript keeps of the answer), with how many
        of the person's messages in the history were said before it, so that
        it stands where it was said; and the state of the work the previous
        turn left, a note of the service ("" when there is none). Given
        once; when the person's messages are not read yet, the loop's own
        channel gives them later (context)."""
        if self.told_state or not self.said.done():
            return [], ""
        self.told_state = True
        turns: list[tuple[int, list[dict[str, object]]]] = []
        for question, answer, before in self.lost[-UNHEARD_MESSAGES:]:
            said: list[dict[str, object]] = [
                {"role": "user", "content": question[:UNHEARD_CHARACTERS]}
            ]
            if answer.strip():
                said.append(
                    {"role": "assistant", "content": answer[:UNHEARD_CHARACTERS]}
                )
            turns.append((before, said))
        return turns, state_of_work(self.previous)

    def lost_answers(self) -> list[str]:
        """What was answered in the turns that did not complete, oldest first:
        with the answers of the completed turns, they say which file this
        conversation delivered last (current_file.load), so that a turn run
        after a failed one starts from that file as any other change does."""
        return [answer for _, answer, _ in self.lost if answer.strip()]

    def context(self) -> list[dict[str, object]]:
        """The turn-level messages the writer has not received yet, each given
        once: the state of the work so far when the history did not carry it
        (earlier), and the exam as its definition of done as soon as it
        exists. Called by the loop before every round."""
        found: list[dict[str, object]] = []
        # The writer works again: what it delivers next is the examiner's.
        self.idle = False
        self.settled = None
        if not self.told_state and self.said.done():
            self.told_state = True
            earlier = [message[:UNHEARD_CHARACTERS] for message in self.unheard()][
                -UNHEARD_MESSAGES:
            ]
            if earlier:
                found.append(
                    {
                        "role": "system",
                        "content": UNHEARD
                        + json.dumps(earlier, ensure_ascii=False, indent=1),
                    }
                )
            state = state_of_work(self.previous)
            if state:
                found.append({"role": "system", "content": state})
        if not self.told_exam and self.available and self.exam.done():
            self.told_exam = True
            exam = self._exam_now()
            if exam is not None and exam.checks:
                found.append(
                    {
                        "role": "system",
                        "content": DEFINITION
                        + json.dumps(
                            examiner.definition_of_done(exam),
                            ensure_ascii=False,
                            indent=1,
                        ),
                    }
                )
        return found

    def delivered_now(self, tools: Any) -> list[Delivered]:
        """The files delivered so far, with the bytes published last."""
        by_name = {name: content for name, content in self.collector.files.values()}
        files: list[Delivered] = []
        missing = 0
        receipts = getattr(tools, "deliverables", None)
        for receipt in receipts if isinstance(receipts, list) else []:
            if not isinstance(receipt, dict):
                continue
            kept = self.collector.files.get(str(receipt.get("sha256") or ""))
            name = str(receipt.get("relative_path") or (kept[0] if kept else ""))
            content = kept[1] if kept else by_name.get(name)
            if not name or content is None:
                missing += 1
                continue
            files.append(
                Delivered(name, content, self.turn, self.collector.states.get(name, ""))
            )
        self.not_kept = missing
        # Changed versions of files the person already has: held until the
        # turn ends, then as their approval left them.
        named = {file.name for file in files}
        for target, proposal in self.proposals.items():
            if target not in named:
                files.append(
                    Delivered(target, proposal.document.content, self.turn, "proposed")
                )
        named = {file.name for file in files}
        files.extend(changed_versions(self.collector, named, self.turn))
        named = {file.name for file in files}
        files.extend(refused_files(self.collector, named, self.turn))
        named = {file.name for file in files}
        files.extend(held_files(self.collector, named, self.turn))
        return files

    async def files_now(self, tools: Any) -> list[Delivered]:
        """Everything the person would receive if the turn ended now: what
        delivered_now holds, the project files changed in the workspace (the
        bytes the turn wants to write) and the new files the end of the turn
        would save; with them, said as such, the files it wrote and the
        project would refuse. Never raises."""
        files = self.delivered_now(tools)
        named = {file.name for file in files}
        self.places, self.in_place, self.fresh = {}, [], set()
        self.refused = []
        self.changes_unread = False
        started = time.monotonic()
        changes: list[tuple[str, str, bytes]] = []
        new: list[tuple[str, str, bytes]] = []
        try:
            from services.orchestrator import work_save

            execution = tools.execution
            async with asyncio.timeout(EXPORT_SECONDS):
                changes, new, self.refused = await work_save.turn_files(
                    execution,
                    tools.workspace,
                    tools,
                    execution.session["base_file_versions"],
                )
        except Exception as error:  # noqa: BLE001 - examined without them
            self.changes_unread = True
            log.warning("examiner_changes_unread error=%s", type(error).__name__)
        self.spent("workspace", time.monotonic() - started)
        for state, found in (("proposed", changes), ("", new)):
            for workspace_path, name, content in found:
                self.where[name] = workspace_path
                if name in named:
                    continue
                named.add(name)
                self.places[name] = workspace_path
                if not state:
                    self.fresh.add(name)
                self.in_place.append(Delivered(name, content, self.turn, state))
        for item in self.refused:
            if item.name in named:
                continue
            named.add(item.name)
            self.places[item.name] = item.path
            self.in_place.append(
                Delivered(item.name, item.content, self.turn, REFUSED, item.reason())
            )
        return [*files, *self.in_place]

    def spent(self, phase: str, seconds: float) -> None:
        """Count the seconds one phase of the examination took (the event)."""
        self.phases[phase] = self.phases.get(phase, 0.0) + max(0.0, seconds)

    def propose(
        self,
        tools: Any,
        target: str | None,
        document: Any,
        path: PurePosixPath,
        folder: dict[str, Any],
        strategy: str,
        versions: Sequence[str],
    ) -> dict[str, Any] | None:
        """Hold a new version of a file the person already has (called by
        project_document_tools.deliver): it is examined, and repaired if need
        be, before the person is asked to approve it (or, behind the chat, it
        is applied), once, when the turn ends (before_save). Returns what the writer is told,
        or None when the publication goes on as usual: a new file, a file
        this turn created, or the approvals being asked now."""
        if self.applying or not target:
            return None
        created = getattr(tools, "turn_created", None)
        if isinstance(created, set) and target in created:
            return None
        self.proposals[target] = Proposal(
            document, path, dict(folder), strategy, list(versions)
        )
        self.documents[str(document.sha256)] = document
        held = getattr(tools, "proposed", None)
        if isinstance(held, list) and target not in held:
            held.append(target)
        log.warning(
            json.dumps({"event": "examiner_version_held", "held": len(self.proposals)})
        )
        unattended = getattr(tools, "approvals_unattended", False) is True
        note = HELD if unattended else PROPOSED
        return dict(proposed=dict(path=target), note=note.format(path=target))

    async def at_final(
        self, tools: Any, model: Any, answer: str, executed: list[str], seconds: float
    ) -> tuple[str | None, Decimal]:
        """The loop is about to end with the writer's answer: examine what is
        delivered. Returns what the writer must repair (the loop goes on) or
        None (the answer is accepted), and what the examination cost. Never
        raises (a cancellation of the turn goes through)."""
        from services.orchestrator import kept_work

        step: str | None = None
        # A turn that only answers leaves what an earlier one kept as it is:
        # it is no part of what this one delivers.
        kept_work.worked(tools, len(executed))
        if self.repairing is not None:
            # What the writer took to answer the last repair request.
            self.spent("repair", time.monotonic() - self.repairing)
            self.repairing = None
        try:
            step = await self._at_final(tools, model, seconds)
        except Exception as error:  # noqa: BLE001 - the turn ends as it would
            self.unable = True
            log.warning("examiner_govern_failed error=%s", type(error).__name__)
        if step is not None:
            self.repairing = time.monotonic()
        return step, self._account(model)

    async def _at_final(self, tools: Any, model: Any, seconds: float) -> str | None:
        if not self.available:
            return None
        files = await self.files_now(tools)
        # Before anything is judged: the writer corrects what the project
        # would refuse, and the corrected version is the one examined.
        told = refusing.hand_back(tools, self.refused, self._spare(tools, seconds) > 0)
        if told is not None:
            return told
        if not files:
            # Nothing to judge yet: the turn's own layers work as before.
            self.idle = True
            return await self._missing(tools, seconds)
        bound = min(examine_seconds(), seconds - ANSWER_SECONDS)
        if bound < MIN_EXAMINE_SECONDS or not self._cost_allows(tools):
            # No room in the loop's share: the last examination is made on
            # the reserve, after the loop.
            return None
        examined = await self.examine(tools, model, bound, files)
        state = examined.result.state
        self.idle, self.unable = state == "not_applicable", state == "not_proven"
        if state in UNDECIDED:
            return None
        step = self._repair(tools, model, examined)
        if step is None:
            # The loop ends on this version unless the writer works again.
            self.settled = examined
        return step

    def _cost_allows(self, tools: Any) -> bool:
        left = getattr(tools, "turn_cost_left", None)
        return not isinstance(left, Decimal) or left >= MIN_EXAMINE_EUR

    def _repair(self, tools: Any, model: Any, examined: Examined) -> str | None:
        """The repair request for an examined result, or None: nothing
        failed, the last repair gained no critical check, every failed check
        already went back REPAIR_SENDS times, repairs took their share of the
        loop, or the turn cannot afford a repair and its examination. Only the
        checks that may still go back are in the request."""
        failures = examiner.failures(examined.result)
        if not failures:
            return None
        again = [
            str(failure["id"])
            for failure in failures
            if self.sent.get(str(failure["id"]), 0) < REPAIR_SENDS
        ]
        # What the last repair broke, and of it what never went back: a
        # repair that traded one failure for another is not over.
        broken = self._broken(examined)
        fresh = [identifier for identifier in broken if not self.sent.get(identifier)]
        reason = ""
        if (
            self.handed is not None
            and examined.proven_critical <= self.handed.proven_critical
            and not fresh
        ):
            reason = "no_critical_check_gained"
        elif not again:
            reason = "checks_already_sent"
        elif share := self._share_spent(tools, model, examined):
            reason = share
        elif not self.affordable(tools, examined):
            reason = "envelope"
        if reason:
            self.repair_stop = reason
            log.warning(
                json.dumps(
                    {
                        "event": "examiner_repair_stopped",
                        "reason": reason,
                        "repairs": self.repairs,
                    }
                )
            )
            return None
        if self.repair_from is None:
            self.repair_from = (time.monotonic(), self._spent(model))
        for identifier in again:
            self.sent[identifier] = self.sent.get(identifier, 0) + 1
        self.handed = examined
        self.repairs += 1
        self.regressions.extend(fresh)
        log.warning(
            json.dumps(
                {
                    "event": "examiner_repair_asked",
                    "repairs": self.repairs,
                    "failed": len(failures),
                    "sent": len(again),
                    "regressions": len(fresh),
                    "proven_critical": examined.proven_critical,
                }
            )
        )
        return repair_request(
            examined.result, self._how_repaired(examined), again, broken
        )

    def for_another_writer(self, tools: Any) -> str:
        """The repair another writer is asked, once (takeover.py), when the
        loop ends on a result whose repairs were stopped because they gained
        nothing while a critical check still fails and the turn can pay one
        more; "" otherwise."""
        last = self.settled
        if last is None or self.repair_stop not in GAINED_NOTHING:
            return ""
        failed = examiner.failures(last.result)
        if not any(failure["critical"] for failure in failed):
            return ""
        if not self.affordable(tools, last):
            return ""
        return repair_request(
            last.result,
            self._how_repaired(last),
            [str(failure["id"]) for failure in failed],
            self._broken(last),
        )

    def _broken(self, examined: Examined) -> list[str]:
        """The checks the last repair broke: proven in the examination its
        request came from, failed in this one."""
        if self.handed is None or self.handed is examined:
            return []
        before = {
            verdict.id
            for verdict in self.handed.result.verdicts
            if verdict.status == "proven"
        }
        return [
            verdict.id
            for verdict in examined.result.verdicts
            if verdict.status == "failed" and verdict.id in before
        ]

    def _first_proven(self) -> set[str]:
        """What the turn's first judged examination proved: what the person
        had before any repair."""
        for examined in self.examined:
            if examiner.judged(examined.result):
                return {
                    verdict.id
                    for verdict in examined.result.verdicts
                    if verdict.status == "proven"
                }
        return set()

    def _rank(self, examined: Examined) -> tuple[int, int, int]:
        """How good an examined version is: a judged version that has files
        comes before a moment at which nothing was delivered; then the
        critical checks it proves, then how much it keeps of what the first
        examination proved."""
        first = self._first_proven()
        return (
            int(bool(received(examined.files)) and examiner.judged(examined.result)),
            examined.proven_critical,
            sum(
                1
                for verdict in examined.result.verdicts
                if verdict.status == "proven" and verdict.id in first
            ),
        )

    def _best(self, last: Examined) -> Examined:
        """The best examined version of the turn (the module's description):
        the last one unless an earlier one ranks higher, the earliest of
        those. When the earlier one proves as many critical checks, what the
        last one no longer meets of the first examination is kept to be
        said (unkept)."""
        best = last
        for candidate in self.examined:
            if self._rank(candidate) > self._rank(best):
                best = candidate
        self.unkept = []
        if best is not last and best.proven_critical == last.proven_critical:
            first = self._first_proven()
            met = {
                verdict.id
                for verdict in last.result.verdicts
                if verdict.status == "proven"
            }
            exam = best.result.exam
            self.unkept = [
                check.statement.strip()
                for check in (exam.checks if exam is not None else [])
                if check.id in first and check.id not in met
            ]
        return best

    @staticmethod
    def _spent(model: Any) -> Decimal:
        spent = getattr(model, "spent", None)
        return spent if isinstance(spent, Decimal) else Decimal(0)

    def _share_spent(self, tools: Any, model: Any, examined: Examined) -> str:
        """Why one more repair would pass the share of the loop that repairs
        and their examinations may take in all (REPAIR_SHARE), or "". The
        next cycle is counted as a writing round and an examination like the
        last one. The first repair of a turn is not counted against the
        share: whether the turn can pay it is the envelope's own test
        (affordable)."""
        if self.envelope is None or self.repair_from is None:
            return ""
        seconds, cost = self.envelope
        started, spent = self.repair_from
        writing = getattr(tools, "writing_seconds", None)
        cycle = examined.seconds + (
            float(writing) if isinstance(writing, (int, float)) else 0.0
        )
        if time.monotonic() - started + cycle > seconds * REPAIR_SHARE:
            return "repair_share_time"
        round_cost = getattr(tools, "round_cost", None)
        next_cost = examined.cost + (
            round_cost if isinstance(round_cost, Decimal) else Decimal(0)
        )
        if self._spent(model) - spent + next_cost > cost * Decimal(str(REPAIR_SHARE)):
            return "repair_share_cost"
        return ""

    def _how_repaired(self, examined: Examined) -> dict[str, str]:
        refused = refusals(examined.files)
        return {
            file.name: REPAIR_REFUSED.format(
                path=self.places.get(file.name, file.name), reason=refused[file.name]
            )
            if file.name in refused
            else REPAIR_NEW.format(path=self.places[file.name])
            if file.name in self.fresh
            else REPAIR_IN_PLACE.format(path=self.places[file.name])
            if file.name in self.places
            else REPAIR_PROPOSED
            if file.name in self.proposals
            else REPAIR_PUBLISHED
            for file in examined.files
        }

    async def _missing(self, tools: Any, seconds: float) -> str | None:
        """Once, when the exam expects a file, none is delivered and the
        turn's own guard does not already carry it: the request to deliver.
        Only the exam says whether a file is expected: one still being
        written is waited for as long as the turn can then still pay the
        writing, the publication and the examination of that file."""
        if self.missing_handed or self.guarded():
            return None
        from services.orchestrator.code_mode import code_deliverable_pending
        from services.orchestrator.connectors import decided_there
        from services.orchestrator.tool_failures import round_affordable

        self.missing_stop = ""
        if decided_there(tools):
            self._not_asked("decided_in_a_connector")
            return None
        if not self.exam.done():
            if not round_affordable(tools):
                self._not_asked("envelope")
                return None
            wait = min(examiner.EXAM_SECONDS, self._spare(tools, seconds))
            if wait > 0:
                waiting = time.monotonic()
                try:
                    await asyncio.wait({self.exam}, timeout=wait)
                finally:
                    self.spent("exam_wait", time.monotonic() - waiting)
            if not self.exam.done():
                self._not_asked("exam_not_ready")
                return None
        exam = self._exam_now()
        if exam is None:
            self._not_asked("exam_not_written")
            return None
        said = examiner.person_messages(self.messages)
        if not examiner.deliverable_expected(exam, len(said), self._standing_state()):
            return None
        selection = getattr(tools, "selection", None)
        published = [
            *(getattr(tools, "deliverables", None) or []),
            *(getattr(tools, "not_published", None) or []),
        ]
        # A code turn's files are saved when it ends. files_now has just read
        # those it would save: with none, and no file to start from, the file is
        # missing there too (trial of 2026-12-31: a program given in the reply
        # only, and the turn failed without the writer being asked for the file).
        # A work that starts from files may leave them as they are.
        group = str(getattr(selection, "group", "") or "")
        if not self.changes_unread and not self._starts_from_files(tools):
            group = ""
        if not code_deliverable_pending(self.question, group, published, True):
            return None
        if not round_affordable(tools):
            self._not_asked("envelope")
            return None
        self.missing_handed = True
        checks = [
            {"must_be_true": check.statement, "expected": check.expected}
            for check in exam.file_checks()
            if check.critical
        ] or [
            {"must_be_true": check.statement, "expected": check.expected}
            for check in exam.file_checks()
        ]
        return NOTHING.format(checks=json.dumps(checks, ensure_ascii=False, indent=1))

    @staticmethod
    def _starts_from_files(tools: Any) -> bool:
        """Whether the work was given files of the project (a session that
        cannot be read counts as one that was)."""
        try:
            return bool(tools.execution.session["base_file_versions"])
        except (AttributeError, KeyError, TypeError):
            return True

    def _not_asked(self, reason: str) -> None:
        """Record why no file is asked for (the event and the record)."""
        self.missing_stop = reason
        log.warning(
            json.dumps({"event": "examiner_missing_not_asked", "reason": reason})
        )

    @staticmethod
    def _spare(tools: Any, seconds: float, examination: float = 0.0) -> float:
        """What is left of the loop's time once a writing round like the last
        one, its publication and an examination are paid: seconds, or less
        when the turn's own end is nearer. examination is what the last one
        took (never counted under the least one is started with)."""
        from services.orchestrator.project_document_tools import (
            PUBLISH_RESERVE_SECONDS,
            REPAIR_MARGIN_SECONDS,
        )

        deadline = getattr(tools, "turn_deadline", None)
        writing = getattr(tools, "writing_seconds", None)
        if isinstance(deadline, (int, float)):
            seconds = min(seconds, float(deadline) - time.monotonic())
        return seconds - (
            (float(writing) if isinstance(writing, (int, float)) else 0.0)
            + PUBLISH_RESERVE_SECONDS
            + REPAIR_MARGIN_SECONDS
            + max(MIN_EXAMINE_SECONDS, examination)
            + ANSWER_SECONDS
        )

    def affordable(self, tools: Any, examined: Examined) -> bool:
        """Whether the turn can still pay a repair: a writing round and a
        publication (the turn's own test, work_delivery.DeliverableGuard
        .affordable), then an examination like the last one, in time and in
        cost. The reply's own reserve is outside the loop's share."""
        from services.orchestrator.tool_failures import round_affordable

        if not round_affordable(tools):
            return False
        deadline = getattr(tools, "turn_deadline", None)
        writing = getattr(tools, "writing_seconds", None)
        if isinstance(deadline, (int, float)) and isinstance(writing, (int, float)):
            left_then = self._spare(
                tools, float(deadline) - time.monotonic(), examined.seconds
            )
            if left_then < 0:
                return False
        left = getattr(tools, "turn_cost_left", None)
        round_cost = getattr(tools, "round_cost", None)
        if isinstance(left, Decimal) and isinstance(round_cost, Decimal):
            return left >= round_cost * 2 + max(MIN_EXAMINE_EUR, examined.cost)
        return True

    # ---- one examination --------------------------------------------------------

    async def _apart(self, work: Awaitable[T]) -> T:
        """Run calls of the examiner in a task whose record of provider calls
        is its own: what they cost is added to the turn's spend once
        (_account), never twice."""

        async def run() -> T:
            from packages.provider_calls import ProviderCalls, use

            use(ProviderCalls())
            privacy.elevate(self.level)
            return await work

        return await asyncio.create_task(run(), name="examiner-govern")

    def _account(self, model: Any) -> Decimal:
        """Add what the examiner cost since the last count to the turn's
        spend; returns the amount added."""
        added = self.usage.cost_eur - self.accounted
        if added <= 0:
            return Decimal(0)
        self.accounted = self.usage.cost_eur
        from packages.provider_calls import add_cost

        add_cost(added)
        if model is not None and isinstance(getattr(model, "spent", None), Decimal):
            model.spent += added
        return added

    async def _status(self, tools: Any, status: str, state: str = "") -> None:
        """The step the person sees while the result is examined."""
        emit = getattr(tools, "emit", None)
        if not callable(emit):
            return
        try:
            await emit(
                "tool",
                tool=STATUS_TOOL,
                label="Checking the result",
                status=status,
                output={"verification": verification(state)} if state else {},
            )
        except Exception as error:  # noqa: BLE001 - a status never stops a turn
            log.warning("examiner_status_failed error=%s", type(error).__name__)

    def _earlier(self, files: Sequence[Delivered]) -> list[FileObservation]:
        names = {file.name for file in files}
        standing = (self.previous or {}).get("standing")
        return [
            FileObservation(
                str(item.get("name") or ""),
                str(item.get("kind") or "file"),
                str(item.get("text") or ""),
                item.get("after_message")
                if isinstance(item.get("after_message"), int)
                else None,
            )
            for item in (standing if isinstance(standing, list) else [])
            if isinstance(item, dict) and item.get("name") not in names
        ][:STANDING_FILES]

    def _unproven(
        self, reason: str, files: Sequence[Delivered], exam: Exam | None = None
    ) -> Result:
        return Result(
            "not_proven",
            exam=exam,
            reason=reason,
            calls=self.usage.calls,
            failed_calls=list(self.usage.failed),
            cost_eur=self.usage.cost_eur,
            seconds=time.monotonic() - self.started,
            files=len(files),
            retried_calls=list(self.usage.retried),
        )

    def _examined(self, key: frozenset[str]) -> Examined | None:
        """The latest examination of exactly these files, if any. A version
        is examined once: an examination the judge could not finish is not
        made again (its settled checks stand, the others are not proven),
        which would spend the same time for the same end. Only one that had
        no exam to judge against is made again once the exam exists."""
        for examined in reversed(self.examined):
            if examined.key != key:
                continue
            without = examined.result.reason == "no_exam"
            if without and self._exam_now() is not None:
                return None
            return examined
        return None

    async def examine(
        self,
        tools: Any,
        model: Any,
        seconds: float,
        files: list[Delivered] | None = None,
    ) -> Examined:
        """Observe and judge what is delivered now, within the time given. A
        version already examined is not examined again. Never raises."""
        files = self.delivered_now(tools) if files is None else files
        key = key_of(files)
        known = self._examined(key)
        if known is not None:
            return known
        started, spent = time.monotonic(), self.usage.cost_eur
        await self._status(tools, "running")
        result = await self._apart(self._judge_now(files, tools, model, seconds))
        if self.not_kept or self.collector.dropped:
            result.could_not_run.append("delivery:bytes_not_kept")
        examined = Examined(
            result,
            files,
            key,
            examiner.proven_critical(result),
            time.monotonic() - started,
            self.usage.cost_eur - spent,
        )
        self.examined.append(examined)
        await self._status(tools, "completed", result.state)
        return examined

    async def _judge_now(
        self, files: list[Delivered], tools: Any, model: Any, seconds: float
    ) -> Result:
        """One examination, bounded: when its time is over, what the judge
        settled stands and the rest is not proven; the observation is kept
        whatever the judge could do."""
        from services.orchestrator.examiner_observe import observe

        started = time.monotonic()
        asked = True if getattr(model, "file_requested", None) is True else None
        exam: Exam | None = None
        observation: examiner.Observation | None = None
        cause = "examination_not_completed"
        # A call still receiving output may run on until the examination's end.
        self.caller.until = started + max(1.0, seconds)
        try:
            # The examination's own parts keep to its time; this bound is the
            # last resort.
            async with asyncio.timeout(max(1.0, seconds) + 30):
                try:
                    exam = await asyncio.wait_for(
                        asyncio.shield(self.exam), min(EXAM_WAIT_SECONDS, seconds / 3)
                    )
                except TimeoutError:
                    self.usage.failed.append(FailedCall("exam", "not_ready"))
                except Exception as error:  # noqa: BLE001 - no exam: nothing proven
                    self.usage.failed.append(
                        FailedCall("exam", examiner.cause_of(error))
                    )
                self.spent("exam_wait", time.monotonic() - started)
                if not files and self.not_kept:
                    # Files were delivered and their bytes are not at hand:
                    # nothing can be judged, and nothing says they are missing.
                    return self._unproven("delivered_bytes_not_kept", files, exam)
                early = examiner.conclude(
                    self.messages,
                    files,
                    exam,
                    self.usage,
                    deliverable_asked=asked,
                    started=started,
                    standing=self._standing_state(),
                )
                if early is not None:
                    return early
                assert exam is not None
                if self.instruments is None:
                    # The turn's own workspace serves every instrument: no
                    # second workspace is started beside a running turn.
                    self.instruments = ProductInstruments(
                        getattr(tools, "workspace", None),
                        verification=getattr(tools, "verification", None),
                    )
                self.instruments.hold(files, {**base_places(tools), **self.where})
                observing = time.monotonic()
                bound = min(OBSERVE_SECONDS, seconds / 3)
                # What the person provided is read beside the observation,
                # within its own bound: given data for the judge.
                reading = asyncio.ensure_future(self._material(bound))
                try:
                    async with asyncio.timeout(bound + 5):
                        observation = await observe(files, self.instruments, bound)
                    material = await reading
                except TimeoutError:
                    cause = "observation_deadline"
                    raise
                finally:
                    if not reading.done():
                        reading.cancel()
                watched = time.monotonic() - observing
                self.spent("observation", watched)
                judging = time.monotonic()
                result = await examiner.examine(
                    self.messages,
                    files,
                    self.caller,
                    self.instruments,
                    exam=exam,
                    observation=observation,
                    deliverable_asked=asked,
                    earlier=self._earlier(files),
                    usage=self.usage,
                    judge_seconds=max(1.0, seconds - (judging - started)),
                    material=material,
                    versions=getattr(tools, "file_versions", None),
                    language=self.language,
                )
                self.spent("judgement", time.monotonic() - judging)
                result.observe_seconds = watched
                result.seconds = time.monotonic() - started
                return result
        except TimeoutError:
            if cause != "observation_deadline":
                cause = "examination_deadline"
            self.usage.failed.append(FailedCall("judgement", "deadline"))
        except Exception as error:  # noqa: BLE001 - recorded: nothing is proven
            self.usage.failed.append(FailedCall("judgement", type(error).__name__))
        finally:
            self.caller.until = None
        unproven = self._unproven(cause, files, exam)
        if observation is not None:
            unproven.observation = observation.text()
            unproven.observed = list(observation.files)
        return unproven

    async def _material(self, seconds: float) -> Material | None:
        """The provided files, read within the time the observation has;
        None when they could not be read in it. Never raises."""
        try:
            async with asyncio.timeout(max(1.0, seconds)):
                return await self.material()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - examined without them
            log.warning("examiner_material_unread error=%s", type(error).__name__)
            return None

    # ---- the end of the turn ----------------------------------------------------

    async def close(
        self,
        tools: Any,
        model: Any,
        *,
        draft: str,
        stopped: str,
        stopped_words: str,
        seconds: float,
        cost_left: Decimal,
    ) -> Closing:
        """After the work and the save of its files: the last examination of
        everything delivered, the best examined version kept, the reply
        written from the evidence and its status block. draft is the writer's
        own answer ("" for a turn that stopped), stopped why the turn stopped
        (a category, "" when it did not) and stopped_words that reason in the
        person's language. Never raises (a cancellation goes through)."""
        self.stop_reason = stopped
        try:
            closing = await self._close(
                tools, model, draft, stopped_words, seconds, cost_left
            )
        except Exception as error:  # noqa: BLE001 - the turn ends as it would
            log.warning("examiner_close_failed error=%s", type(error).__name__)
            files = self.delivered_now(tools)
            self.final = Examined(
                self._unproven("closing_" + type(error).__name__, files),
                files,
                key_of(files),
                0,
            )
            closing = Closing(
                "not_proven", block=status_block(self.language, self.final.result)
            )
        self._account(model)
        self.idle, self.unable = False, not closing.decides
        self.closing = closing
        if closing.decides or closing.stands:
            self._tell_plan(closing.reported)
        return closing

    async def _close(
        self,
        tools: Any,
        model: Any,
        draft: str,
        stopped_words: str,
        seconds: float,
        cost_left: Decimal,
    ) -> Closing:
        started = time.monotonic()
        # The reply's own time is kept: the examination never takes it.
        writing = min(REPLY_SECONDS, max(0.0, seconds) / 3)
        final = await self._last(tools, model, seconds - writing - 10, cost_left)
        final = await self._keep_best(
            tools, final, seconds - writing - (time.monotonic() - started)
        )
        self.final = final
        state = final.result.state
        await self._standing(tools)
        self.regressed = self._regressed(final.result)
        # Nothing new although a file was asked, while files an earlier turn
        # left exist: what is said is their state, never a list of failures.
        standing = (
            standing_state(
                self.previous,
                final.result,
                len(examiner.person_messages(self.messages)),
            )
            if not received(final.files)
            else None
        )
        block = (
            standing_block(self.language, standing, stopped_words)
            if standing is not None
            else status_block(
                self.language,
                final.result,
                restored=self.restored,
                not_restored=self.not_restored,
                stopped=stopped_words,
                unkept=self.unkept,
                regressed=self.regressed,
            )
        )
        if not examiner.judged(final.result):
            stands = self._stands(tools, final)
            return Closing(
                state,
                block=block,
                restored=list(self.restored),
                stands=stands,
                text=self._stopped_text(tools, stopped_words) if stands else None,
                reported="delivered_not_verified" if stands else "own",
            )
        # What the person is told follows what they received: a delivered
        # file with failed checks is a delivery, said with its failures.
        usable_result = usable(final)
        left = seconds - (time.monotonic() - started) - 5
        writing_started = time.monotonic()
        text = await self._apart(
            self._reply(final, draft, stopped_words, left, usable_result, standing)
        )
        self.spent("reply", time.monotonic() - writing_started)
        self.reply_source = "evidence" if text else "none"
        if not text and draft.strip() and state == "proven":
            # No complete reply could be written from the evidence: the
            # writer's own draft is complete, and what it says is done is
            # proven. In any other state the status block speaks alone:
            # a cut or unproven text is never shown.
            from services.orchestrator.project_transcript import answer_content

            text = answer_content(draft)
            self.reply_source = "draft"
        if self.reply_source != "evidence":
            log.warning(
                json.dumps(
                    {"event": "examiner_reply_not_written", "kept": self.reply_source}
                )
            )
        # Computed from structure, never from words: a turn whose work
        # stopped by itself is reported proven only on a full proof of the
        # bytes that are delivered.
        withheld = self._proof_withheld(tools, final) if state == "proven" else ""
        if withheld:
            log.warning(
                json.dumps({"event": "examiner_proof_withheld", "reason": withheld})
            )
        return Closing(
            state,
            decides=True,
            text=text or "",
            block=block,
            restored=list(self.restored),
            nothing_usable=not usable_result and state != "proven",
            withheld=withheld,
            reported="proven"
            if state == "proven" and not withheld
            else "delivered_with_open_checks"
            if usable_result
            else "nothing_new"
            if standing is not None
            else "nothing_usable",
        )

    def _stands(self, tools: Any, final: Examined) -> bool:
        """Whether a turn that stopped by itself delivered something although
        nobody could judge it: a new file, or a change that is applied."""
        if not self.stop_reason:
            return False
        unreadable = {item.name for item in final.result.observed if item.unreadable}
        return any(
            file.state in {"", "applied"} and file.name not in unreadable
            for file in received(self.delivered_now(tools))
        )

    def _stopped_text(self, tools: Any, stopped_words: str) -> str:
        """What the person reads of a stopped turn nobody could judge, written
        by code: why it stopped, that what it did is delivered, and what its
        last test run gave when it ran one."""
        from packages.addressing import addressed_table
        from services.orchestrator.work_progress import PLAN_LABELS

        words = addressed_table(
            PLAN_LABELS.get(self.language, PLAN_LABELS["en"]), self.language
        )
        text = str(words["stopped_delivered"]).format(reason=stopped_words)
        tests = last_test_run(tools)
        if tests is not None:
            text += " " + str(words["stopped_tests_" + tests["status"]])
        return text

    def _proof_withheld(self, tools: Any, final: Examined) -> str:
        """Why a result may not be reported proven although the examiner's
        state says so, or "". Only a turn whose work stopped by itself (a
        stop reason is set: a repeated failure, a limit, a provider error)
        is held to it: the examination must have read the bytes that are
        delivered now, and proved every critical check about the files."""
        if not self.stop_reason:
            return ""
        if final.key != key_of(self.delivered_now(tools)):
            return "final_bytes_not_examined"
        result = final.result
        proven = {
            verdict.id for verdict in result.verdicts if verdict.status == "proven"
        }
        checks = result.exam.file_checks() if result.exam is not None else []
        if not checks or any(
            check.critical and check.id not in proven for check in checks
        ):
            return "critical_check_not_proven"
        return ""

    async def _last(
        self, tools: Any, model: Any, seconds: float, cost_left: Decimal
    ) -> Examined:
        """The examination the turn ends on: the last one when it read what
        is delivered now, else a new one when the envelope affords it."""
        files = self.delivered_now(tools)
        key = key_of(files)
        if not self.available:
            return Examined(self._unproven(self.unavailable, files), files, key, 0)
        from services.orchestrator.connectors import decided_there

        if not files and decided_there(tools):
            # Done or refused in the person's own service: no file to judge.
            result = self._unproven("decided_in_a_connector", files)
            result.state = "not_applicable"
            return Examined(result, files, key, 0)
        known = self._examined(key)
        if known is not None:
            return known
        last = self.examined[-1] if self.examined else None
        cause = ""
        if seconds < MIN_EXAMINE_SECONDS:
            cause = "envelope_time"
        elif cost_left < MIN_EXAMINE_EUR:
            cause = "envelope_cost"
        if cause:
            self.usage.failed.append(FailedCall("judgement", cause))
            if last is not None and last.key == key:
                return last
            examined = Examined(
                self._unproven(cause, files, self._exam_now()), files, key, 0
            )
            self.examined.append(examined)
            return examined
        return await self.examine(tools, model, min(examine_seconds(), seconds), files)

    def held_versions(self) -> dict[str, bytes]:
        """The new versions of project files still held, by project path."""
        return {
            target: bytes(proposal.document.content)
            for target, proposal in self.proposals.items()
        }

    def approvals_time(self, seconds: float) -> float:
        """What the approvals of the save may take of the time left: the
        examination that is still to come, or the reply alone when it is
        made, keeps its own."""
        kept = min(REPLY_SECONDS, max(0.0, seconds) / 3)
        return max(0.0, seconds - kept)

    async def _examine_stopped(
        self, tools: Any, model: Any, seconds: float, cost_left: Decimal
    ) -> None:
        """The examination of what a stopped turn leaves, before anything is
        saved or asked: the loop ended without one. The reply and the
        person's approvals keep their share of the time."""
        files = await self.files_now(tools)
        if not self.available or not files or cost_left < MIN_EXAMINE_EUR:
            return
        asks = getattr(tools, "approvals_unattended", False) is not True and any(
            file.state not in {"", AS_IT_IS} for file in received(files)
        )
        seconds -= min(REPLY_SECONDS, seconds / 3) + (
            min(APPROVAL_SECONDS, seconds * APPROVAL_SHARE) if asks else 0.0
        )
        if seconds < MIN_EXAMINE_SECONDS:
            return
        examined = await self.examine(
            tools, model, min(examine_seconds(), seconds), files
        )
        if examined.result.state not in UNDECIDED:
            self.settled = examined

    async def before_save(
        self,
        tools: Any,
        seconds: float,
        done: bool,
        *,
        model: Any = None,
        cost_left: Decimal = Decimal(0),
    ) -> None:
        """The work is over and nothing is saved or asked yet. What a turn
        that stopped leaves is examined first. The version the loop ended on
        is replaced by an earlier one of this turn that proved more critical
        checks; then the person is asked, once, to approve each held version
        (propose), for the bytes the examiner read, whatever ended the work: a
        version there is no time left to ask about is recorded as not applied,
        and kept (kept_work.py). Never raises (a cancellation goes through)."""
        if self.repairing is not None:
            self.spent("repair", time.monotonic() - self.repairing)
            self.repairing = None
        began = time.monotonic()
        if not done:
            try:
                await self._examine_stopped(tools, model, seconds, cost_left)
            except Exception as error:  # noqa: BLE001 - examined at the close
                log.warning("examiner_stopped_unread error=%s", type(error).__name__)
        seconds -= time.monotonic() - began
        try:
            await self._best_before_save(tools, seconds)
        except Exception as error:  # noqa: BLE001 - the last version stays
            log.warning("examiner_restore_failed error=%s", type(error).__name__)
        from services.orchestrator import examiner_turn

        asking = time.monotonic()
        deadline = time.monotonic() + self.approvals_time(seconds)
        for target, proposal in list(self.proposals.items()):
            content = proposal.document.content
            preview = proposal.document.preview
            left = deadline - time.monotonic()
            cause = "turn_time" if left < MIN_APPROVAL_SECONDS else ""
            if not cause:
                try:
                    await self._ask_and_publish(
                        tools, proposal, min(APPROVAL_SECONDS, left)
                    )
                except Exception as error:  # noqa: BLE001 - recorded, not applied
                    log.warning(
                        "examiner_version_unpublished error=%s", type(error).__name__
                    )
                    cause = "publication_failed"
            if cause:
                examiner_turn.changed(
                    target, content, "not_applied", cause, "", preview
                )
            self.proposals.pop(target, None)
        self.spent("approval", time.monotonic() - asking)

    async def _ask_and_publish(
        self, tools: Any, proposal: Proposal, seconds: float
    ) -> None:
        """Publish a held version through the usual path: the person's
        approval is asked now, for these bytes; what became of it is recorded
        there (project_document_tools.publish_revision)."""
        from services.orchestrator import project_document_tools as documents
        from services.orchestrator.work_save import project_file_paths

        existing = await project_file_paths(tools.execution, str(proposal.folder["id"]))
        self.applying = True
        try:
            delivery = await documents.deliver(
                tools,
                proposal.document,
                proposal.path,
                proposal.folder,
                existing,
                proposal.strategy,
                proposal.versions,
                time.monotonic() + seconds,
            )
        finally:
            self.applying = False
        if isinstance(delivery, dict):
            return
        receipt, _, revised = delivery
        documents.record_delivery(tools, receipt, proposal.path, revised)

    async def _best_before_save(self, tools: Any, seconds: float) -> None:
        last = self.settled
        if last is None:
            return
        best = self._best(last)
        if best is last:
            return
        now = {file.name for file in last.files}
        # A file the last version no longer has is put back like a changed
        # one when it is a new file; a changed version of a file the person
        # already has is only put back where it still stands (held, or in
        # the workspace): its approval is the save's to ask.
        changed = [
            file
            for file in self._to_put_back(best, last)
            if file.name in now or not file.state
        ]
        if not changed:
            return
        deadline = time.monotonic() + min(seconds, 120.0)
        try:
            for file in changed:
                digest = hashlib.sha256(file.content).hexdigest()
                if file.name in self.proposals and digest in self.documents:
                    # Held: the version the person will be asked to approve.
                    self.proposals[file.name].document = self.documents[digest]
                elif file.name in self.places:
                    # Changed in place: written back where the save reads it.
                    await tools.workspace.write_bytes(
                        self.places[file.name],
                        file.content,
                        max(5.0, min(30.0, deadline - time.monotonic())),
                    )
                else:
                    await self._publish_again(tools, file, deadline - time.monotonic())
                self.restored.append(file.name)
        except Exception:
            self.not_restored = [
                file.name for file in changed if file.name not in self.restored
            ]
            raise
        log.warning(
            json.dumps(
                {
                    "event": "examiner_version_restored",
                    "files": len(self.restored),
                    "proven_critical": best.proven_critical,
                    "replaced_proven_critical": last.proven_critical,
                    "kept_what_was_proven": len(self.unkept),
                    "before_save": True,
                }
            )
        )

    async def _standing(self, tools: Any) -> None:
        """How the turn's changes of project files really stand now: a change
        awaits approval only while its approval is still pending in the Work
        session; any other change that was not applied is said as such. The
        writer's words are never read for this."""
        from services.orchestrator.work_save import approval_pending

        pending: set[str] = set()
        changes = self.collector.changes
        if any(change.approval for change in changes.values()):
            try:
                execution = tools.execution
                status, session = await execution.broker.public(
                    "GET", "work-sessions/" + str(execution.session["id"])
                )
                listed = session.get("pending_approvals") if status == 200 else None
                pending = {
                    str(item.get("id"))
                    for item in (listed if isinstance(listed, list) else [])
                    if isinstance(item, dict)
                    and item.get("decision") == "pending"
                    and approval_pending(item, "expired")
                }
            except Exception as error:  # noqa: BLE001 - then nothing is awaited
                log.warning("examiner_approvals_unread error=%s", type(error).__name__)
        self.awaiting, self.unapplied = [], []
        for name, change in changes.items():
            if change.state == "applied":
                continue
            if change.reason == "waiting" or (
                change.approval and change.approval in pending
            ):
                change.state = "awaiting_approval"
                self.awaiting.append(name)
            else:
                change.state = "not_applied"
                self.unapplied.append({"file": name, "why": change.reason})
            self.collector.states[name] = change.state

    def _regressed(self, result: Result) -> list[str]:
        """The checks the session's latest turn proved, by their statement,
        that this turn's result fails: what the change broke. Only checks
        written in the same words are compared."""
        proven: set[str] = set()
        raw = (self.previous or {}).get("exam")
        checks = raw.get("checks") if isinstance(raw, dict) else None
        by_id = {
            str(check.get("id")): str(check.get("statement") or "")
            for check in (checks if isinstance(checks, list) else [])
            if isinstance(check, dict)
        }
        verdicts = (self.previous or {}).get("verdicts")
        for verdict in verdicts if isinstance(verdicts, list) else []:
            if isinstance(verdict, dict) and verdict.get("status") == "proven":
                proven.add(by_id.get(str(verdict.get("id")), ""))
        if result.exam is None:
            return []
        now = {check.id: check.statement for check in result.exam.checks}
        return [
            now[verdict.id]
            for verdict in result.verdicts
            if verdict.status == "failed" and now.get(verdict.id) in proven
        ]

    def _failing(self, digest: str) -> list[tuple[examiner.Check, bool]]:
        """The checks the last examination of these bytes failed, each with
        whether the session's latest result met it: what the change broke."""
        for examined in reversed(self.examined):
            if any(
                hashlib.sha256(file.content).hexdigest() == digest
                for file in examined.files
            ):
                break
        else:
            return []
        result = examined.result
        if result.exam is None or not examiner.judged(result):
            return []
        broken = set(self._regressed(result))
        failed = {v.id for v in result.verdicts if v.status == "failed"}
        return [
            (check, check.statement in broken)
            for check in result.exam.checks
            if check.id in failed and check.statement.strip()
        ]

    def open_checks(self, digest: str) -> list[dict[str, Any]]:
        """What the person who is asked to accept these bytes over the version
        they have must know: what they would lose first."""
        found = [
            dict(statement=check.statement.strip()[:500], met_before=broken)
            for check, broken in self._failing(digest)
        ]
        return sorted(found, key=lambda item: not item["met_before"])[:MAX_OPEN]

    def breaks(self, digest: str) -> bool:
        """Whether these bytes no longer meet a critical check the version the
        person has was proven to meet."""
        return any(broken and check.critical for check, broken in self._failing(digest))

    @staticmethod
    def _to_put_back(best: Examined, last: Examined) -> list[Delivered]:
        """The files of a better examined version that the last version does
        not hold as that one read them: changed since (the same name, other
        bytes), or absent from it (neither their name nor their bytes are
        delivered now: the same bytes under another name are the same file).
        A version the project refuses is not put back: it would be again."""
        now = {file.name: file.content for file in last.files}
        held = key_of(last.files)
        return [
            file
            for file in received(best.files)
            if file.state != AS_IT_IS
            and (
                now[file.name] != file.content
                if file.name in now
                else hashlib.sha256(file.content).hexdigest() not in held
            )
        ]

    async def _keep_best(self, tools: Any, last: Examined, seconds: float) -> Examined:
        """The examined version to deliver: the last one, or an earlier one
        that proved more critical checks, published again as the current
        version of its files, those the last version no longer has included:
        a turn does not end with nothing delivered while a judged version of
        its files can be published. When that cannot be done the last
        version stays, and the record says the better one was not restored."""
        if not examiner.judged(last.result):
            # Not judged: nothing says it is worse than an earlier version.
            return last
        unkept = list(self.unkept)
        best = self._best(last)
        if best is last:
            # The version put back before the save is the one examined here:
            # why it was preferred still stands.
            self.unkept = unkept if self.restored else []
            return last
        standing = {file.name: file.state for file in received(last.files)}
        changed = self._to_put_back(best, last)
        # A file the last version no longer has stands as the better version
        # read it: a new file, or a changed version of an existing one.
        if not changed or any(standing.get(file.name, file.state) for file in changed):
            # Nothing to publish again, or a changed version of a file the
            # person already has: its approval was asked for these bytes, and
            # the change they asked for is never dropped or swapped after it.
            self.not_restored = sorted(file.name for file in (changed or best.files))
            return last
        deadline = time.monotonic() + seconds
        try:
            for file in changed:
                await self._publish_again(tools, file, deadline - time.monotonic())
                if file.name not in self.restored:
                    self.restored.append(file.name)
        except Exception as error:  # noqa: BLE001 - the last version stays
            log.warning("examiner_restore_failed error=%s", type(error).__name__)
            self.not_restored = [
                file.name for file in changed if file.name not in self.restored
            ]
            last.result.could_not_run.append("restore:" + type(error).__name__[:40])
            return last
        log.warning(
            json.dumps(
                {
                    "event": "examiner_version_restored",
                    "files": len(self.restored),
                    "proven_critical": best.proven_critical,
                    "replaced_proven_critical": last.proven_critical,
                    "kept_what_was_proven": len(self.unkept),
                }
            )
        )
        return best

    async def _publish_again(self, tools: Any, file: Delivered, seconds: float) -> None:
        """Publish bytes the examiner read in this turn (published by it, or
        read in its workspace) as the current version of their file (the same
        path as every publication: deliver)."""
        from services.orchestrator import project_document_tools as documents
        from services.orchestrator.terminal_client import VerifiedDocument
        from services.orchestrator.work_save import office_preview, project_file_paths

        if seconds < 5:
            raise TimeoutError("no_time_to_restore")
        digest = hashlib.sha256(file.content).hexdigest()
        # Bytes read in the workspace were never published: their preview is
        # made as the save of the turn's files makes it.
        preview = (
            (self.collector.previews or {}).get(digest)
            or office_preview(file.name, file.content)
            or file.content
        )
        document = VerifiedDocument(file.content, preview, digest)
        path = PurePosixPath(file.name)
        folder = await documents.deliverables_folder_of(tools.execution)
        existing: dict[str, dict[str, Any]] = {}
        if not getattr(tools, "numbered_copies", False):
            existing = await project_file_paths(tools.execution, str(folder["id"]))
        delivery = await documents.deliver(
            tools,
            document,
            path,
            folder,
            existing,
            "regenerated",
            [],
            time.monotonic() + seconds,
        )
        if isinstance(delivery, dict):
            raise ValueError("version_not_approved")
        receipt, _, revised = delivery
        documents.record_delivery(tools, receipt, path, revised)

    async def _written(
        self, system: str, content: dict[str, Any], seconds: float
    ) -> str | None:
        """A complete reply, or None: a call that failed (the gateway never
        returns an answer that ended on its length limit, it fails the call)
        is made once more when the time left allows, without the model's own
        reasoning: the whole room is the reply's."""
        started = time.monotonic()
        text = await self._write(system, content, seconds)
        if text is not None:
            return text
        left = seconds - (time.monotonic() - started)
        if left < REPLY_AGAIN_SECONDS or not self.caller.writer:
            return None
        return await self._write(system, content, left, whole=True)

    async def _write(
        self,
        system: str,
        content: dict[str, Any],
        seconds: float,
        whole: bool = False,
    ) -> str | None:
        """One call of the turn's own model without tools; None when it fails.
        whole: the call is made without reasoning."""
        from packages.profiles import chat_seconds

        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(content, ensure_ascii=False)},
        ]
        limit = min(REPLY_SECONDS, seconds, chat_seconds(privacy.owned_only()))
        if limit < 5 or not self.caller.writer:
            return None
        payload: dict[str, Any] = {
            "messages": messages,
            "tools": [],
            "profile": self.caller.writer,
            "max_tokens": REPLY_TOKENS,
            "timeout": round(limit, 1),
            "budget_eur": budget(messages, REPLY_TOKENS, False),
            "local_enabled": False,
        }
        if whole:
            payload["reasoning_disabled"] = True
        if privacy.owned_only():
            payload["privacy"] = "strict"
        self.usage.calls += 1
        try:
            async with asyncio.timeout(limit + 5):
                reply = await self.caller.call(payload, limit + 5)
        except Exception as error:  # noqa: BLE001 - recorded: code writes the status
            self.usage.failed.append(FailedCall("reply", examiner.cause_of(error)))
            return None
        self.usage.cost_eur += examiner.cost_of(reply.get("cost_eur"))
        text = str(reply.get("text") or "").strip()
        if not text:
            self.usage.failed.append(FailedCall("reply", "empty_answer"))
            return None
        return text

    async def _reply(
        self,
        final: Examined,
        draft: str,
        stopped_words: str,
        seconds: float,
        usable_result: bool = True,
        standing: Standing | None = None,
    ) -> str | None:
        """The reply to the person, written from the evidence by the turn's
        own model; the exam's checks about the reply are its requirements,
        judged once on its text, and a failure allows one rewrite. standing:
        what is true of the existing files when the turn delivered nothing
        new, given in place of checks that nothing was judged against."""
        from packages.addressing import answer_instruction

        started = time.monotonic()
        result = final.result
        exam = result.exam
        required = exam.answer_checks() if exam is not None else []
        names = sorted(file.name for file in received(final.files))
        refused = refusals(final.files)
        content: dict[str, Any] = {
            "person_messages": examiner.person_messages(self.messages),
            "delivered_files": names,
            **({"written_but_could_not_be_stored": refused} if refused else {}),
            "the_person_receives": "files"
            if usable_result
            else "nothing new: this request was not carried out, and the existing "
            "files are as they were before it"
            if standing is not None
            else "nothing usable",
            "examination": {
                "state": result.state,
                # Nothing was judged in a turn that delivered nothing: the
                # state of the existing files is given below instead.
                "checks": [] if standing is not None else examiner.evidence(result),
                **({"note": result.reason} if result.reason else {}),
            },
            **(
                {
                    "existing_files": standing.files,
                    "earlier_examination_of_the_existing_files": {
                        "proven": standing.proven,
                        "failed": standing.failed,
                        "not_verified": standing.unproven,
                    },
                    "asked_now_and_not_done": standing.asked,
                }
                if standing is not None
                else {}
            ),
            **({"work_stopped_because": stopped_words} if stopped_words else {}),
            **(
                {"earlier_version_put_back_for": self.restored} if self.restored else {}
            ),
            **(
                {"better_earlier_version_not_put_back_for": self.not_restored}
                if self.not_restored
                else {}
            ),
            **(
                {"the_later_version_no_longer_met": self.unkept}
                if self.unkept and (self.restored or self.not_restored)
                else {}
            ),
            **(
                {"changes_awaiting_the_persons_approval": self.awaiting}
                if self.awaiting
                else {}
            ),
            **(
                {"changes_not_applied_to_the_project": self.unapplied}
                if self.unapplied
                else {}
            ),
            **(
                {"proven_before_this_turn_and_failing_now": self.regressed}
                if self.regressed
                else {}
            ),
            "requirements_for_the_reply": [
                {"must_say": check.statement, "expected": check.expected}
                for check in required
            ],
            "draft": draft[:DRAFT_CHARACTERS],
        }
        system = REPLY_SYS + "\n" + answer_instruction(self.prose)
        text = await self._written(system, content, seconds)
        if text is None or exam is None or not required:
            return text
        left = seconds - (time.monotonic() - started)
        if left < 20:
            return text
        self.answer_verdicts = await examiner.judge_answer(
            exam, self.messages, text, names, self.caller, self.usage, seconds=left / 2
        )
        by_id = {check.id: check for check in required}
        unmet = [
            {
                "must_say": by_id[verdict.id].statement,
                "expected": by_id[verdict.id].expected,
                "observed": verdict.evidence,
            }
            for verdict in self.answer_verdicts
            if verdict.status == "failed" and verdict.id in by_id
        ]
        if not unmet:
            return text
        rewritten = await self._write(
            system,
            {
                **content,
                "reply_already_written": text,
                "requirements_the_reply_does_not_meet": unmet,
            },
            seconds - (time.monotonic() - started),
        )
        if rewritten is None:
            return text
        self.answer_rewritten = True
        return rewritten

    # ---- what the turn leaves ---------------------------------------------------

    def phase_seconds(self) -> dict[str, float]:
        """Where the examiner's time went in this turn, in seconds: writing
        the exam (beside the work), waiting for it, reading the workspace,
        the observation, the judgement, the writer's repair rounds, the
        approvals and the save, and the reply written from the evidence."""
        return {
            "exam": round(self.exam_seconds, 1),
            **{name: round(seconds, 1) for name, seconds in self.phases.items()},
        }

    def step(self) -> dict[str, object]:
        """What the turn's interaction record keeps (counts and codes)."""
        closing = self.closing
        return {
            "phase": STEP,
            "mode": "govern",
            "state": closing.state if closing is not None else "not_proven",
            "decides": bool(closing is not None and closing.decides),
            "reported": closing.reported if closing is not None else "own",
            "examinations": len(self.examined),
            "repairs": self.repairs,
            "restored": len(self.restored),
        }

    def _record(self, tools: Any, terminal: str) -> tuple[Result, dict[str, Any]]:
        files = self.delivered_now(tools)
        final = self.final
        if final is None:
            cause = "turn_cancelled" if terminal == "cancelled" else "turn_ended"
            last = self.examined[-1] if self.examined else None
            final = (
                last
                if last is not None and last.key == key_of(files)
                else Examined(
                    self._unproven(cause, files, self._exam_now()),
                    files,
                    key_of(files),
                    0,
                )
            )
        result = final.result
        result.calls = self.usage.calls
        result.failed_calls = list(self.usage.failed)
        result.retried_calls = list(self.usage.retried)
        result.cost_eur = self.usage.cost_eur
        result.seconds = time.monotonic() - self.started
        standing = [*self._earlier(files), *result.observed][-STANDING_FILES:]
        receipts = getattr(tools, "deliverables", None)
        body = {
            **result.record(),
            "mode": "govern",
            "writer_profile": self.caller.writer or "",
            "judge_profile": self.caller.judge_profile or "",
            "second_profile": self.caller.second_profile or "",
            "terminal": terminal,
            "privacy": self.level,
            "standing": [asdict(item) for item in standing],
            "delivered": [
                *(
                    {
                        "name": str(receipt.get("relative_path") or ""),
                        "file_id": str(receipt.get("id") or ""),
                        "file_version_id": str(receipt.get("file_version_id") or ""),
                        "state": self.collector.states.get(
                            str(receipt.get("relative_path") or ""), ""
                        ),
                    }
                    for receipt in (receipts if isinstance(receipts, list) else [])
                    if isinstance(receipt, dict)
                ),
                # Changed versions of project files no publication delivered.
                *(
                    {"name": name, "state": change.state, "reason": change.reason}
                    for name, change in self.collector.changes.items()
                    if not any(
                        isinstance(receipt, dict)
                        and receipt.get("relative_path") == name
                        for receipt in (receipts if isinstance(receipts, list) else [])
                    )
                ),
            ],
            "refused": [
                {"name": name, "reason": reason}
                for name, reason in refusals(files).items()
            ],
            "regressed": list(self.regressed),
            "phase_seconds": self.phase_seconds(),
            # Every message of the person in this work, failed turns included.
            "person_messages": examiner.person_messages(self.messages),
            "stop_reason": self.stop_reason,
            # What the next turn is told of the work beside its checks.
            "last_test_run": last_test_run(tools),
            "plan": plan_of(tools),
            "conversation": self.conversation,
            "decides": bool(self.closing is not None and self.closing.decides),
            # What the person was told, beside the examiner's own state, and
            # why a stopped turn's result was not reported proven ("": it
            # was, or the state is another).
            "reported": self.closing.reported if self.closing is not None else "own",
            "proof_withheld": self.closing.withheld if self.closing is not None else "",
            "examinations": len(self.examined),
            "repairs": self.repairs,
            "repair_stop": self.repair_stop,
            "missing_stop": self.missing_stop,
            "checks_sent_back": dict(self.sent),
            "regressions_sent_back": list(self.regressions),
            "restored": list(self.restored),
            "not_restored": list(self.not_restored),
            "restored_for_what_was_proven": list(self.unkept),
            "answer_verdicts": [asdict(verdict) for verdict in self.answer_verdicts],
            "answer_rewritten": self.answer_rewritten,
            "reply_source": self.reply_source,
        }
        if (
            not received(files)
            and result.reason in (examiner.STANDING_RESULT, "nothing_delivered")
            and (self.previous or {}).get("verdicts")
        ):
            # No file came in this turn: the judgement an earlier turn left,
            # with its exam, stays the state of the work for the next turn
            # (what was proven of the files that exist is not forgotten
            # because a later turn delivered nothing). The exam and the
            # verdicts of this turn are kept beside it.
            body["turn_exam"], body["turn_verdicts"] = body["exam"], body["verdicts"]
            body["exam"] = (self.previous or {}).get("exam")
            body["verdicts"] = (self.previous or {}).get("verdicts")
        return result, body

    async def settle(
        self, tools: Any, model: Any, terminal: str, seconds: float, stopped: str = ""
    ) -> None:
        """The end of the turn, whatever its outcome: a turn an exception
        ended before its closing is examined on what exists when its time
        allows, the examiner's cost is counted, and the state of the work is
        stored for the session. Never raises."""
        try:
            if governing.get() is self:
                governing.set(None)
            if current.get() is self.collector:
                current.set(None)
            if stopped and not self.stop_reason:
                self.stop_reason = stopped
            if terminal == "cancelled":
                self.exam.cancel()
                self.stop_reason = self.stop_reason or "cancelled"
                # No waiting in a cancelled turn: the state is written at once.
                result, body = self._record(tools, terminal)
                examiner_store.save(self.session, self.turn, body)
                log_event(self.session, self.turn, result, "govern", terminal=terminal)
                if self.instruments is not None:
                    await self.instruments.close()
                return
            if self.closing is None:
                # An exception ended the turn before its closing: what it
                # delivered is examined when its time allows.
                if terminal != "completed" and not self.stop_reason:
                    self.stop_reason = "error"
                bound = min(examine_seconds(), seconds - 5)
                if (
                    self.available
                    and bound >= MIN_EXAMINE_SECONDS
                    and self.delivered_now(tools)
                ):
                    self.final = await self.examine(tools, model, bound)
            self._account(model)
            if self.instruments is not None:
                await self.instruments.close()
            if not self.exam.done():
                self.exam.cancel()
            result, body = self._record(tools, terminal)
            await asyncio.to_thread(examiner_store.save, self.session, self.turn, body)
            log_event(
                self.session,
                self.turn,
                result,
                "govern",
                terminal=terminal,
                privacy=self.level,
                decides=body["decides"],
                reported=body["reported"],
                examinations=len(self.examined),
                repairs=self.repairs,
                repair_stop=self.repair_stop,
                missing_stop=self.missing_stop,
                checks_sent_back=sum(self.sent.values()),
                restored=len(self.restored),
                not_restored=len(self.not_restored),
                stop_reason=self.stop_reason,
                phase_seconds=body["phase_seconds"],
                person_messages=len(body["person_messages"]),
                writer_profile=body["writer_profile"],
                judge_profile=body["judge_profile"],
                second_profile=body["second_profile"],
            )
        except Exception as error:  # noqa: BLE001 - the turn's own end goes on
            log.warning("examiner_settle_failed error=%s", type(error).__name__)
