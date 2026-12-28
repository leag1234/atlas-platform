"""The examiner governs a Work turn (ATLAS_EXAMINER=govern): its evidence
decides the state of the turn and its reply. All names and contents below are
invented."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import json
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from services.orchestrator import (
    code_mode,
    code_tools,
    examiner,
    examiner_govern,
    examiner_store,
    examiner_turn,
    experiments,
)
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import Call, CodeResult, Limits, Reservation, Turn

ORG = "123e4567-e89b-12d3-a456-426614174000"
PROJECT = "123e4567-e89b-12d3-a456-426614174002"
SESSION = "123e4567-e89b-12d3-a456-426614174004"
CONVERSATION = "123e4567-e89b-12d3-a456-426614174006"
DELIVERABLE = "123e4567-e89b-12d3-a456-426614174008"
NAME = "tally.csv"
ASKED = (
    "Make a file tally.csv with the votes of the allotment committee: "
    "Lindqvist 12, Abara 9, and their sum"
)
ASKED_FR = (
    "Crée un fichier tally.csv avec les votes du comité des jardins : "
    "Lindqvist 12, Abara 9, et leur somme"
)
SUM = "The sum of the votes is 21"
ROWS = "Each candidate has a count"
HEADER = "The first line names the columns"
RIGHT = b"candidate,votes\nLindqvist,12\nAbara,9\nsum,21\n"
WRONG = b"candidate,votes\nLindqvist,12\nAbara,9\nsum,20\n"
BARE = b"Lindqvist,12\nAbara,9\nsum,21\n"
EMPTY = b"candidate,votes\nsum,0\n"
PUBLISH = Call("p", "publish_document", json.dumps({"path": NAME}))
CHECKS: list[dict[str, Any]] = [
    {"id": "C1", "statement": SUM, "expected": "12 + 9 = 21", "critical": True},
    {"id": "C2", "statement": ROWS, "critical": True},
    {"id": "C3", "statement": HEADER},
]


def by_content(observation: str) -> dict[str, str]:
    """What a careful judge says of each invented version of the file."""
    return {
        "C1": "proven" if "sum,21" in observation else "failed",
        "C2": "proven" if "Lindqvist,12" in observation else "failed",
        "C3": "proven" if "candidate,votes" in observation else "failed",
    }


def receipt(content: bytes) -> dict[str, Any]:
    digest = hashlib.sha256(content).hexdigest()
    return {
        "id": DELIVERABLE,
        "org_id": ORG,
        "project_id": PROJECT,
        "file_version_id": "123e4567-e89b-12d3-a456-426614174010",
        "download_route": f"/api/atlas/orgs/{ORG}/projects/{PROJECT}"
        f"/deliverables/{DELIVERABLE}/download",
        "validation": {
            "status": "passed",
            "verifier_exit": 0,
            "artifact_sha256": digest,
        },
        "sha256": digest,
        "size_bytes": len(content),
        "mime": "text/csv",
        "relative_path": NAME,
    }


@dataclass
class Outcome:
    item: Interaction
    deliverables: list[dict[str, Any]] = field(default_factory=list)
    # Every call that reached the gateway of the test, in order.
    payloads: list[dict[str, Any]] = field(default_factory=list)
    # The messages each round of the writer read (the real loop only).
    rounds: list[list[dict[str, Any]]] = field(default_factory=list)
    stored: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    progress: list[dict[str, Any]] = field(default_factory=list)
    terminal: str = ""
    spent: Decimal = Decimal(0)
    # Every operation asked of the project's broker, in order.
    operations: list[str] = field(default_factory=list)
    workspace_writes: list[str] = field(default_factory=list)

    def calls(self, instructions: str) -> list[dict[str, Any]]:
        return [
            payload
            for payload in self.payloads
            if str(payload["messages"][0]["content"]).startswith(instructions)
        ]

    def replies(self) -> list[dict[str, Any]]:
        """What each call that wrote the reply was given."""
        return [
            json.loads(payload["messages"][1]["content"])
            for payload in self.calls(examiner_govern.REPLY_SYS)
        ]

    def said_to_writer(self) -> str:
        return "\n".join(
            str(message.get("content"))
            for messages in self.rounds
            for message in messages
            if message.get("role") in {"system", "user"}
        )


def gateway(
    outcome: Outcome,
    judged: Callable[[str], dict[str, str]],
    *,
    checks: list[dict[str, Any]],
    refuse: bool = False,
    exam_gate: asyncio.Event | None = None,
    reply: str = "Evidence reply.",
    answer: dict[str, str] | None = None,
    judge_timeouts: int = 0,
    actions: list[dict[str, Any]] | None = None,
) -> Any:
    """The gateway of a test: answers each call by its instructions. The
    first judge_timeouts calls of the judge time out; the judge then makes
    each of actions in a round of its own before its verdicts."""
    timeouts = [judge_timeouts]
    planned = list(actions or [])

    async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
        outcome.payloads.append(payload)
        if refuse:
            raise RuntimeError("gateway_error")
        if payload["messages"][0]["content"] == examiner.GRADE_SYS:
            if timeouts[0] > 0:
                timeouts[0] -= 1
                raise TimeoutError
            if planned:
                return {"text": json.dumps(planned.pop(0)), "cost_eur": "0.002"}
        instructions = payload["messages"][0]["content"]
        said = payload["messages"][1]["content"]
        text: str
        if instructions in (examiner.EXAM_SYS, examiner.AUDIT_SYS):
            if exam_gate is not None:
                await exam_gate.wait()
            text = json.dumps({"checks": checks})
        elif instructions == examiner.GRADE_SYS:
            observation = said.split("OBSERVATION", 1)[1]
            text = json.dumps(
                {
                    "verdicts": [
                        {"id": name, "status": status, "evidence": f"Seen for {name}"}
                        for name, status in judged(observation).items()
                    ],
                    "summary": "Judge summary",
                }
            )
        elif instructions == examiner.CONFIRM_SYS:
            text = json.dumps({"decision": "confirmed", "reason": "Second reading"})
        elif instructions == examiner.ANSWER_SYS:
            text = json.dumps(
                {
                    "verdicts": [
                        {"id": name, "status": status, "evidence": "Read in the reply"}
                        for name, status in (answer or {}).items()
                    ]
                }
            )
        else:
            again = "reply_already_written" in said
            text = reply + (" Rewritten." if again else "")
        return {"text": text, "cost_eur": "0.002"}

    return complete


async def run_turn(
    setting: str | None,
    *,
    script: list[Turn] | None = None,
    versions: list[bytes] | None = None,
    judged: Callable[[str], dict[str, str]] = by_content,
    checks: list[dict[str, Any]] | None = None,
    asked: str = ASKED,
    earlier: list[str] | None = None,
    lang: str = "en",
    level: str = "standard",
    stopped: str = "",
    folder: str | None = None,
    refuse: bool = False,
    late_exam: bool = False,
    answer: dict[str, str] | None = None,
    wall_seconds: float = 600,
    restore: Any = None,
    header: str = "",
    raises: BaseException | None = None,
    transcript: list[tuple[str, str]] | None = None,
    judge_timeouts: int = 0,
    actions: list[dict[str, Any]] | None = None,
    kept: bool = True,
) -> Outcome:
    """One Work turn through process_work, the examiner set as given.

    With a script, the real loop runs it: each publish_document call
    publishes the next invented version of the file. Without one, the loop is
    replaced by a turn that publishes the first version (or nothing) and ends
    done, or stopped for the reason given."""
    session = dict(
        id=SESSION,
        conversation_id=CONVERSATION,
        project_id=PROJECT,
        revision=0,
        effective_limits=dict(
            expanded_bytes=100,
            tool_calls=20,
            model_calls=21,
            wall_seconds=wall_seconds,
            cost_eur=1.0,
            per_call_eur=0.1,
        ),
        base_file_versions=[],
        environment={},
    )
    outcome = Outcome(Interaction())
    pending = list(versions if versions is not None else [RIGHT])

    async def public(method: str, tail: str, *args: Any, **kwargs: Any) -> Any:
        # A real service answers after a wait: the exam, written beside the
        # turn, advances at each of them and exists before the first round.
        await asyncio.sleep(0)
        if tail.startswith("work-sessions/"):
            return 200, session
        if tail == "":
            return 200, {"privacy": level}
        if tail == f"conversations/{CONVERSATION}/turns" and transcript:
            # The transcript: the question of every turn of the conversation,
            # of a failed one too, then the turn that is running.
            turns = [*transcript, ("running", asked)]
            return 200, {
                "items": [
                    {
                        "state": state,
                        "content_refs": [
                            {"kind": "question", "text": text},
                            {"kind": "answer", "text": "The work did not complete."},
                        ],
                    }
                    for state, text in turns
                ]
            }
        return 200, {"items": []}

    async def called(operation: str, data: Any = None, *args: Any) -> Any:
        await asyncio.sleep(0)
        outcome.operations.append(operation)
        if operation == "events" and isinstance(data, dict):
            outcome.progress.extend(data.get("progress") or [])
        return dict(session=session, events=[])

    broker = MagicMock(org=ORG, project=PROJECT)
    broker.public = AsyncMock(side_effect=public)
    broker.call = AsyncMock(side_effect=called)
    workspace = MagicMock()
    workspace.prepare = AsyncMock()
    workspace.cleanup = AsyncMock()
    workspace.invoke = AsyncMock(return_value={"entries": []})

    async def write_bytes(path: str, content: bytes, timeout: float) -> int:
        outcome.workspace_writes.append(path)
        return len(content)

    workspace.write_bytes = AsyncMock(side_effect=write_bytes)
    execution = MagicMock(session=session, request_id="r1")
    execution.broker = broker
    execution.fence = MagicMock(return_value={})
    execution.workspace.return_value = workspace
    execution.snapshot = AsyncMock()
    execution.check = AsyncMock()

    async def released(operation: str, **changes: Any) -> dict[str, Any]:
        if operation == "release":
            outcome.terminal = str(changes.get("terminal_state"))
        return {"cleanup_required": False}

    execution.turn = AsyncMock(side_effect=released)
    said = [*(earlier or []), asked]
    request = ChatRequest.model_validate(
        dict(
            messages=[dict(role="user", content=text) for text in said],
            conversation_id=CONVERSATION,
            project_id=PROJECT,
            model="atlas-glm",
            lang=lang,
        )
    )

    def publish(tools: Any) -> dict[str, Any]:
        content = pending.pop(0)
        # What the publisher does when a file is published.
        if kept:
            examiner_turn.delivered(NAME, content, b"preview of " + content)
        tools.deliverables[:] = [receipt(content)]
        return {
            "trust": "untrusted",
            "deliverable": receipt(content),
            "text": "[Download tally.csv](/d)",
            "file_version_ids": ["v"],
            "verification": {"status": "not_run"},
        }

    # With a late exam, the examiner's first call is answered only once the
    # writer's first tool call has run.
    exam_gate = asyncio.Event() if late_exam else None

    async def execute(tools: Any, call: Call, timeout: float) -> dict[str, Any]:
        if exam_gate is not None and not exam_gate.is_set():
            exam_gate.set()
            await asyncio.sleep(0.05)
        if call.name != "publish_document" or not pending:
            return {"error": "tool_unavailable"}
        return publish(tools)

    async def scripted(req: Any, model: Any, tools: Any, *a: Any, **kw: Any) -> Any:
        await asyncio.sleep(0.05)
        if pending:
            publish(tools)
        if raises is not None:
            raise raises
        if stopped:
            return CodeResult(text="Explicit stop.", state="stopped", reason=stopped)
        return CodeResult(text="The tally is ready.", state="done")

    turns = list(script or [])

    async def complete(messages: list[dict[str, Any]], timeout: float) -> Turn:
        outcome.rounds.append([dict(message) for message in messages])
        await asyncio.sleep(0.01)
        return turns[len(outcome.rounds) - 1]

    model = MagicMock(
        spec=code_mode.CodeModel,
        spent=Decimal(0),
        input_tokens=0,
        output_tokens=0,
        work_unknown_eur=Decimal(0),
        work_unknown=False,
    )
    model.estimate = Mock(return_value=Reservation(100, Decimal("0.001")))
    model.complete = AsyncMock(side_effect=complete)
    environment = {
        "ATLAS_PROJECT_MODE": "1",
        "ATLAS_STABLE": "0",
        "ATLAS_WORK_ENGINE": "",
        "ATLAS_HIDDEN_PROFILES": "",
        "ATLAS_PROVIDER": "",
        "ATLAS_EXAMINER_PROFILE": "",
        "ATLAS_EXAMINER_SECOND_PROFILE": "",
        "ATLAS_SKILLS_ENABLED": "0",
        "ATLAS_MODEL_ROUTER": "0",
        "ATLAS_REMOTE_RUNNERS": "0",
        "ATLAS_EXPERIMENT_ACCOUNTS": "measure-",
    }
    if setting is not None:
        environment["ATLAS_EXAMINER"] = setting
    made = tempfile.TemporaryDirectory()
    environment["ATLAS_DATA_DIR"] = folder or made.name
    patches: list[Any] = [
        patch.dict(os.environ, environment),
        patch.object(code_mode, "execution_broker", return_value=broker),
        patch.object(code_mode, "WorkExecution", return_value=execution),
        patch.object(
            examiner_turn,
            "_complete",
            gateway(
                outcome,
                judged,
                checks=checks or CHECKS,
                refuse=refuse,
                exam_gate=exam_gate,
                answer=answer,
                judge_timeouts=judge_timeouts,
                actions=actions,
            ),
        ),
        patch.object(code_mode.CodeModel, "connect", AsyncMock(return_value=model)),
    ]
    if script is None:
        patches.append(patch.object(code_mode, "execute_turn", side_effect=scripted))
    else:
        patches.append(patch.object(code_tools.WorkTools, "execute", execute))
    if restore is not None:
        patches.append(
            patch.object(examiner_govern.Governed, "_publish_again", restore)
        )
    with unittest.TestCase().assertLogs("services.orchestrator", "WARNING") as logs:
        for entered in patches:
            entered.start()
        try:
            if setting is None:
                os.environ.pop("ATLAS_EXAMINER", None)
            if header:
                experiments.bind(header, ("measure-one",))
            try:
                await code_mode.process_work(
                    request,
                    outcome.item,
                    subject="editor",
                    org_id=ORG,
                    project_id=PROJECT,
                    session_id=SESSION,
                )
            except BaseException as error:
                if error is not raises:
                    raise
            await examiner_turn.idle()
            outcome.stored = examiner_store.results()
        finally:
            experiments.reset()
            for entered in reversed(patches):
                entered.stop()
            made.cleanup()
    outcome.deliverables = list(request.__dict__.get("work_deliverables") or [])
    outcome.spent = model.spent
    for line in logs.output:
        start = line.find("{")
        if start >= 0:
            try:
                event = json.loads(line[start:])
            except ValueError:
                continue
            if str(event.get("event", "")).startswith("examiner"):
                outcome.events.append(event)
    return outcome


def work_on() -> Any:
    """The settings of an instance where Work runs. The switch is set, never
    the function that reads it: a module first imported under a replaced
    function would keep the replacement for the tests that follow."""
    return patch.dict(os.environ, {"ATLAS_PROJECT_MODE": "1", "ATLAS_STABLE": "0"})


def work_limits(seconds: float = 600, cost: str = "1") -> Any:
    """The limits of a Work turn of a test."""
    with work_on():
        return Limits(
            profile="atlas-qwen",
            tokens=None,
            tool_calls=20,
            wall_clock=seconds,
            cost=Decimal(cost),
            model_calls=20,
            code_mode=True,
        )


def done(text: str = "The tally is ready.") -> Turn:
    return Turn(text)


def publication() -> Turn:
    return Turn("", (PUBLISH,))


class UnchangedTests(unittest.IsolatedAsyncioTestCase):
    """Off and shadow leave the turn as it was: the same loop, the same
    messages to the writer, the same answer, state and deliverables."""

    async def test_off_and_shadow_run_the_same_turn(self) -> None:
        script = [publication(), done()]
        absent = await run_turn(None, script=list(script))
        off = await run_turn("off", script=list(script))
        shadow = await run_turn("shadow", script=list(script))
        for other in (off, shadow):
            self.assertEqual(absent.item.reponse.encode(), other.item.reponse.encode())
            self.assertEqual(absent.item.state, other.item.state)
            self.assertEqual(absent.item.erreurs, other.item.erreurs)
            self.assertEqual(absent.item.work_failure, other.item.work_failure)
            self.assertEqual(absent.item.steps, other.item.steps)
            self.assertEqual(absent.terminal, other.terminal)
            self.assertEqual(
                json.dumps(absent.deliverables, sort_keys=True),
                json.dumps(other.deliverables, sort_keys=True),
            )
            # The writer read the same conversation, round for round.
            self.assertEqual(
                json.dumps(absent.rounds, sort_keys=True),
                json.dumps(other.rounds, sort_keys=True),
            )
            self.assertEqual(
                json.dumps(absent.progress, sort_keys=True, default=str),
                json.dumps(other.progress, sort_keys=True, default=str),
            )
        self.assertIn(NAME, absent.item.reponse)
        self.assertEqual((absent.payloads, off.payloads), ([], []))
        self.assertEqual(off.stored, [])
        # Shadow still judges after the turn, and nothing more.
        self.assertEqual(shadow.events[0]["mode"], "shadow")
        self.assertEqual(shadow.calls(examiner_govern.REPLY_SYS), [])
        self.assertNotIn("Definition of done", shadow.said_to_writer())

    def test_the_setting_names_three_modes(self) -> None:
        for value, expected in (
            ("govern", "govern"),
            (" Govern ", "govern"),
            ("shadow", "shadow"),
            ("off", "off"),
            ("on", "off"),
            ("", "off"),
        ):
            with patch.dict(os.environ, {"ATLAS_EXAMINER": value}):
                self.assertEqual(examiner_turn.mode(), expected)
        self.assertFalse(examiner_turn.governs())


class SwitchTests(unittest.IsolatedAsyncioTestCase):
    def test_a_measurement_account_sets_the_mode_for_its_request(self) -> None:
        environment = {
            "ATLAS_EXPERIMENT_ACCOUNTS": "measure-",
            "ATLAS_EXAMINER": "shadow",
        }
        with patch.dict(os.environ, environment):
            try:
                applied = experiments.bind("ATLAS_EXAMINER=govern", ("measure-one",))
                self.assertEqual(applied, ("ATLAS_EXAMINER=govern",))
                self.assertEqual(examiner_turn.mode(), "govern")
                experiments.reset()
                # Another account's header changes nothing.
                self.assertEqual(
                    experiments.bind("ATLAS_EXAMINER=govern", ("someone",)), ()
                )
                self.assertEqual(examiner_turn.mode(), "shadow")
                # A value that is no mode is not a switch.
                self.assertEqual(
                    experiments.bind("ATLAS_EXAMINER=on", ("measure-one",)), ()
                )
                self.assertEqual(
                    experiments.bind("ATLAS_EXAMINER=off", ("measure-one",)),
                    ("ATLAS_EXAMINER=off",),
                )
                self.assertEqual(examiner_turn.mode(), "off")
            finally:
                experiments.reset()

    async def test_the_header_governs_one_turn_of_an_instance_in_shadow(self) -> None:
        governed = await run_turn(
            "shadow",
            script=[publication(), done()],
            header="ATLAS_EXAMINER=govern",
        )
        self.assertEqual(governed.events[-1]["mode"], "govern")
        self.assertIn("Evidence reply.", governed.item.reponse)


class GovernedLoopTests(unittest.IsolatedAsyncioTestCase):
    """The real loop with a scripted writer and invented files."""

    async def test_the_writer_receives_the_exam_as_its_definition_of_done(
        self,
    ) -> None:
        outcome = await run_turn("govern", script=[publication(), done()])
        told = outcome.said_to_writer()
        self.assertIn("Definition of done", told)
        for check in CHECKS:
            self.assertIn(check["statement"], told)
        self.assertIn("12 + 9 = 21", told)
        self.assertIn('"critical": true', told)
        # Given once, by the channel of the turn's other context.
        definitions = [
            message
            for message in outcome.rounds[-1]
            if "Definition of done" in str(message.get("content"))
        ]
        self.assertEqual(len(definitions), 1)
        self.assertEqual(definitions[0]["role"], "system")

    async def test_an_exam_written_after_the_first_round_comes_at_the_next(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern", script=[publication(), done()], late_exam=True
        )
        first, second = outcome.rounds[0], outcome.rounds[1]
        self.assertNotIn("Definition of done", json.dumps(first))
        self.assertIn("Definition of done", json.dumps(second))
        self.assertEqual(outcome.item.state, "done")

    async def test_a_proven_result_completes_with_a_reply_from_the_evidence(
        self,
    ) -> None:
        outcome = await run_turn("govern", script=[publication(), done()])
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        # One examination before the answer, none repeated after the loop.
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 1)
        self.assertEqual(len(outcome.rounds), 2)
        (given,) = outcome.replies()
        self.assertEqual(given["person_messages"], [ASKED])
        self.assertEqual(given["delivered_files"], [NAME])
        self.assertEqual(given["examination"]["state"], "proven")
        self.assertEqual(
            [
                (check["must_be_true"], check["status"])
                for check in given["examination"]["checks"]
            ],
            [(SUM, "proven"), (ROWS, "proven"), (HEADER, "proven")],
        )
        self.assertEqual(given["examination"]["checks"][0]["evidence"], "Seen for C1")
        self.assertEqual(given["draft"], "The tally is ready.")
        # The reply is the one written from the evidence, then the links,
        # then the status block of code.
        text = outcome.item.reponse
        self.assertTrue(text.startswith("Evidence reply."))
        self.assertNotIn("The tally is ready.", text)
        self.assertIn(f"/deliverables/{DELIVERABLE}/download", text)
        self.assertTrue(
            text.endswith(
                "**Checked against the request**: 3 of 3 proven, 0 failed, "
                "0 not verified."
            )
        )
        self.assertLess(text.index("/deliverables/"), text.index("**Checked"))
        # The person saw the check as a step, and the plan may close on it.
        steps = [
            (event["status"], event["output"].get("verification", {}).get("status"))
            for event in outcome.progress
            if event.get("tool") == examiner_govern.STATUS_TOOL
        ]
        self.assertEqual(steps, [("running", None), ("completed", "passed")])
        self.assertEqual(
            outcome.item.steps[-1],
            {
                "phase": "examiner",
                "mode": "govern",
                "state": "proven",
                "decides": True,
                "examinations": 1,
                "repairs": 0,
                "restored": 0,
            },
        )
        # Every call of the examiner is in the turn's spend: exam, audit,
        # judgement and reply.
        self.assertEqual(outcome.spent, Decimal("0.008"))
        self.assertAlmostEqual(outcome.item.cout_eur, 0.008)

    async def test_a_confirmed_failure_goes_back_and_the_repair_is_examined(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern",
            script=[publication(), done(), publication(), done("Repaired.")],
            versions=[WRONG, RIGHT],
        )
        self.assertEqual(len(outcome.rounds), 4)
        handed = outcome.rounds[2][-1]
        self.assertEqual(handed["role"], "user")
        self.assertEqual(outcome.rounds[2][-2]["content"], "The tally is ready.")
        back = json.loads(
            handed["content"].split("delivered files.\n", 1)[1].split("\nRepair", 1)[0]
        )
        self.assertEqual(
            back,
            [
                {
                    "id": "C1",
                    "must_be_true": SUM,
                    "expected": "12 + 9 = 21",
                    "observed": "Seen for C1",
                    "second_reader": "Second reading",
                    "critical": True,
                }
            ],
        )
        self.assertIn("examined again in full", handed["content"])
        # The failure was read a second time before it went back, and the
        # repaired file was examined again.
        self.assertEqual(len(outcome.calls(examiner.CONFIRM_SYS)), 1)
        graded = outcome.calls(examiner.GRADE_SYS)
        self.assertEqual(len(graded), 2)
        self.assertIn("sum,20", graded[0]["messages"][1]["content"])
        self.assertIn("sum,21", graded[1]["messages"][1]["content"])
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        self.assertEqual(outcome.replies()[0]["draft"], "Repaired.")
        self.assertIn("3 of 3 proven", outcome.item.reponse)
        (stored,) = outcome.stored
        self.assertEqual((stored["state"], stored["repairs"]), ("proven", 1))
        self.assertEqual(stored["examinations"], 2)

    async def test_repair_stops_when_no_critical_check_is_gained(self) -> None:
        outcome = await run_turn(
            "govern",
            script=[publication(), done(), publication(), done("Still wrong.")],
            versions=[WRONG, WRONG + b"\n"],
        )
        # One repair was asked; the second examination proved no more
        # critical check, and the turn ended there.
        self.assertEqual(len(outcome.rounds), 4)
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 2)
        stops = [e for e in outcome.events if e["event"] == "examiner_repair_stopped"]
        self.assertEqual(stops[0]["reason"], "no_critical_check_gained")
        # A failed critical check is a failed turn, its file still delivered.
        self.assertEqual((outcome.item.state, outcome.terminal), ("failed", "failed"))
        self.assertEqual(outcome.item.work_failure["category"], "result_failed")
        self.assertEqual(outcome.item.erreurs, ["result_failed"])
        self.assertEqual(len(outcome.deliverables), 1)
        answer = outcome.item.work_failure["answer"]
        self.assertIn(f"/deliverables/{DELIVERABLE}/download", answer)
        self.assertIn("2 of 3 proven, 1 failed, 0 not verified", answer)
        self.assertIn(f"- Failed: {SUM}", answer)
        reply = code_mode.work_failure_reply(outcome.item, "en")
        assert reply is not None
        self.assertIn(
            "The work did not complete: the result does not pass the check "
            "against the request.",
            reply,
        )

    async def test_a_worse_repair_is_replaced_by_the_earlier_better_version(
        self,
    ) -> None:
        restored: list[tuple[str, bytes]] = []

        async def restore(self: Any, tools: Any, file: Any, seconds: float) -> None:
            restored.append((file.name, file.content))
            examiner_turn.delivered(file.name, file.content)
            tools.deliverables[:] = [receipt(file.content)]

        outcome = await run_turn(
            "govern",
            # The first version lacks its header (a secondary check); the
            # repair adds it and loses the candidates (a critical one).
            script=[publication(), done(), publication(), done("Header added.")],
            versions=[BARE, EMPTY],
            judged=lambda text: {
                "C1": "proven" if "sum,21" in text else "failed",
                "C2": "proven" if "Lindqvist,12" in text else "failed",
                "C3": "proven" if "candidate,votes" in text else "failed",
            },
            restore=restore,
        )
        self.assertEqual(restored, [(NAME, BARE)])
        self.assertEqual(
            outcome.deliverables[0]["sha256"], hashlib.sha256(BARE).hexdigest()
        )
        # The evidence is the kept version's: partly proven, delivered.
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        (given,) = outcome.replies()
        self.assertEqual(given["examination"]["state"], "partial")
        self.assertEqual(given["earlier_version_put_back_for"], [NAME])
        text = outcome.item.reponse
        self.assertIn("2 of 3 proven, 1 failed, 0 not verified", text)
        self.assertIn(f"- Failed: {HEADER}", text)
        self.assertIn(
            "The earlier version of tally.csv was kept: the later one passed "
            "fewer points.",
            text,
        )
        (stored,) = outcome.stored
        self.assertEqual((stored["state"], stored["restored"]), ("partial", [NAME]))
        self.assertEqual(outcome.item.steps[-1]["restored"], 1)

    async def test_a_better_version_that_cannot_be_put_back_is_said(self) -> None:
        async def refused(self: Any, tools: Any, file: Any, seconds: float) -> None:
            raise ValueError("version_not_approved")

        outcome = await run_turn(
            "govern",
            script=[publication(), done(), publication(), done("Header added.")],
            versions=[BARE, EMPTY],
            restore=refused,
        )
        # The last version stays delivered, with its own evidence.
        self.assertEqual(
            outcome.deliverables[0]["sha256"], hashlib.sha256(EMPTY).hexdigest()
        )
        self.assertEqual(outcome.item.state, "failed")
        (stored,) = outcome.stored
        self.assertEqual(stored["not_restored"], [NAME])
        self.assertEqual(stored["restored"], [])
        self.assertIn("restore:ValueError", stored["could_not_run"])
        self.assertIn(
            "An earlier version of tally.csv passed more points and could not "
            "be put back.",
            outcome.item.work_failure["answer"],
        )

    async def test_nothing_delivered_although_asked_ends_failed(self) -> None:
        outcome = await run_turn(
            "govern", script=[done("Here are the votes: 12 and 9.")] * 4, versions=[]
        )
        # The turn's own guard carried the missing file; the examiner did not
        # ask a second time.
        self.assertNotIn("definition of done expects one", outcome.said_to_writer())
        self.assertIn("no file has been published", outcome.said_to_writer())
        self.assertEqual(outcome.calls(examiner.GRADE_SYS), [])
        self.assertEqual((outcome.item.state, outcome.terminal), ("failed", "failed"))
        (given,) = outcome.replies()
        self.assertEqual(given["delivered_files"], [])
        self.assertEqual(given["examination"]["state"], "failed")
        self.assertEqual(given["examination"]["note"], "nothing_delivered")
        answer = outcome.item.work_failure["answer"]
        self.assertIn("0 of 3 proven, 3 failed, 0 not verified", answer)
        for statement in (SUM, ROWS, HEADER):
            self.assertIn(f"- Failed: {statement}", answer)
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["state"], stored["reason"]), ("failed", "nothing_delivered")
        )
        self.assertEqual(stored["delivered"], [])

    async def test_a_partial_result_completes_with_what_is_not_proven_named(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern",
            script=[publication(), done(), done("It is as it is.")],
            versions=[BARE],
            judged=lambda text: {"C1": "proven", "C2": "not_proven", "C3": "failed"},
        )
        # The repair asked changed nothing: the same version is not examined
        # twice, and nothing more is asked.
        self.assertEqual(len(outcome.rounds), 3)
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 1)
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        self.assertEqual(outcome.item.work_failure, {})
        text = outcome.item.reponse
        self.assertIn("1 of 3 proven, 1 failed, 1 not verified", text)
        self.assertIn(f"- Failed: {HEADER}", text)
        self.assertIn(f"- Not verified: {ROWS}", text)
        self.assertNotIn(f"Failed: {SUM}", text)
        # The plan's check step does not close on a result partly proven.
        last = [
            event
            for event in outcome.progress
            if event.get("tool") == examiner_govern.STATUS_TOOL
        ][-1]
        self.assertEqual(last["output"]["verification"]["status"], "failed")

    async def test_the_status_block_is_in_the_persons_language(self) -> None:
        outcome = await run_turn(
            "govern",
            script=[publication(), done("Le fichier est prêt."), done("Tel quel.")],
            versions=[BARE],
            asked=ASKED_FR,
            lang="fr",
        )
        text = outcome.item.reponse
        self.assertIn(
            "**Vérifié par rapport à la demande** : 2 sur 3 prouvés, 1 en échec, "
            "0 non vérifiés.",
            text,
        )
        self.assertIn(f"- En échec : {HEADER}", text)
        # The reply is asked in the person's language by the usual instruction.
        system = outcome.calls(examiner_govern.REPLY_SYS)[0]["messages"][0]["content"]
        from packages.addressing import answer_instruction

        self.assertTrue(system.endswith(answer_instruction("fr")))

    async def test_a_reply_that_misses_its_own_requirement_is_rewritten_once(
        self,
    ) -> None:
        checks: list[dict[str, Any]] = [
            *CHECKS,
            {"id": "A1", "statement": "The reply names the winner", "on": "answer"},
        ]
        outcome = await run_turn(
            "govern",
            script=[publication(), done()],
            checks=checks,
            answer={"A1": "failed"},
        )
        first, second = outcome.replies()
        self.assertEqual(
            first["requirements_for_the_reply"],
            [{"must_say": "The reply names the winner", "expected": ""}],
        )
        self.assertEqual(second["reply_already_written"], "Evidence reply.")
        self.assertEqual(
            second["requirements_the_reply_does_not_meet"][0]["must_say"],
            "The reply names the winner",
        )
        self.assertEqual(len(outcome.calls(examiner.ANSWER_SYS)), 1)
        self.assertTrue(outcome.item.reponse.startswith("Evidence reply. Rewritten."))
        (stored,) = outcome.stored
        self.assertTrue(stored["answer_rewritten"])
        self.assertEqual(stored["answer_verdicts"][0]["status"], "failed")
        # The checks about the reply never enter the state of the files.
        self.assertEqual(stored["state"], "proven")
        self.assertIn("3 of 3 proven", outcome.item.reponse)

    async def test_a_missing_file_no_guard_carries_is_asked_for_once(self) -> None:
        # Code does not read this request as a file request, so no guard of
        # the turn holds the answer; the exam expects a file.
        outcome = await run_turn(
            "govern",
            script=[done("The sum is 21."), publication(), done()],
            asked="A tally of the allotment committee's votes: Lindqvist 12, "
            "Abara 9, with the sum",
        )
        (asked,) = [
            message
            for message in outcome.rounds[1]
            if "definition of done expects one" in str(message.get("content"))
        ]
        self.assertEqual(asked["role"], "user")
        self.assertIn(SUM, asked["content"])
        self.assertIn(ROWS, asked["content"])
        self.assertNotIn(HEADER, asked["content"])
        self.assertEqual(len(outcome.rounds), 3)
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        self.assertIn("3 of 3 proven", outcome.item.reponse)

    async def test_an_examiner_that_cannot_be_called_proves_nothing(self) -> None:
        plain = await run_turn("off", script=[publication(), done()])
        outcome = await run_turn("govern", script=[publication(), done()], refuse=True)
        # Completed as before, with the turn's own answer, and said as not
        # verified.
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        self.assertTrue(outcome.item.reponse.startswith(plain.item.reponse))
        self.assertTrue(
            outcome.item.reponse.endswith(
                "**This result was not verified**: the independent check could not run."
            )
        )
        self.assertEqual(outcome.replies(), [])
        (stored,) = outcome.stored
        self.assertEqual((stored["state"], stored["reason"]), ("not_proven", "no_exam"))
        self.assertFalse(stored["decides"])
        self.assertFalse(outcome.item.steps[-1]["decides"])


class AfterAFailedTurnTests(unittest.IsolatedAsyncioTestCase):
    """A project turn that follows a failed or stopped one: its own history
    holds the completed turns only, and the transcript every question."""

    RESUME = "The previous turn stopped. Resume and deliver the requested result."

    async def test_the_exam_and_the_writer_get_the_request_of_the_failed_turn(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as folder:
            # The first turn stopped before anything was delivered.
            first = await run_turn(
                "govern", stopped="wall_clock", versions=[], folder=folder
            )
            self.assertEqual(first.stored[0]["person_messages"], [ASKED])
            second = await run_turn(
                "govern",
                script=[publication(), done()],
                asked=self.RESUME,
                transcript=[("failed", ASKED)],
                folder=folder,
            )
        # The exam is written from every message of the person in this work.
        exam = second.calls(examiner.EXAM_SYS)[0]["messages"][1]["content"]
        self.assertIn("Message 1:\n" + ASKED, exam)
        self.assertIn("Message 2:\n" + self.RESUME, exam)
        # The writer's first round reads the request its history lacks, and
        # what the stopped turn left.
        told = "\n".join(
            str(message["content"])
            for message in second.rounds[0]
            if message["role"] == "system"
        )
        self.assertIn("whose turns did not complete", told)
        self.assertIn(ASKED, told)
        self.assertIn('"previous_turn_ended": "failed"', told)
        self.assertIn('"previous_turn_stopped_because": "time_limit"', told)
        self.assertIn("Definition of done", second.said_to_writer())
        self.assertEqual((second.item.state, second.terminal), ("done", "completed"))
        self.assertIn("3 of 3 proven", second.item.reponse)
        # The second turn is the session's second, not a new first one.
        self.assertEqual([entry["turn"] for entry in second.stored], [2, 1])
        self.assertEqual(second.stored[0]["person_messages"], [ASKED, self.RESUME])
        self.assertEqual(second.events[-1]["person_messages"], 2)

    async def test_the_request_is_found_without_any_record_of_the_failed_turn(
        self,
    ) -> None:
        for setting in ("govern", "shadow"):
            with self.subTest(setting):
                # Nothing was ever stored for this session: the transcript alone
                # says what was asked.
                outcome = await run_turn(
                    setting,
                    script=[publication(), done()],
                    asked=self.RESUME,
                    transcript=[("cancelled", ASKED)],
                )
                exam = outcome.calls(examiner.EXAM_SYS)[0]["messages"][1]["content"]
                self.assertIn(ASKED, exam)
                self.assertEqual(outcome.stored[0]["state"], "proven")
                self.assertEqual(outcome.stored[0]["turn"], 2)
                told = outcome.said_to_writer()
                # Shadow changes nothing of what the writer reads.
                self.assertEqual(ASKED in told, setting == "govern")

    async def test_a_completed_turn_is_read_by_the_exam_and_not_told_again(
        self,
    ) -> None:
        older = "Keep the amounts in euros, without cents."
        outcome = await run_turn(
            "govern",
            script=[publication(), done()],
            asked=self.RESUME,
            # The older turn completed: the history or the session's state
            # holds it. Only the request of the failed turn is lost.
            transcript=[("completed", older), ("failed", ASKED)],
        )
        exam = outcome.calls(examiner.EXAM_SYS)[0]["messages"][1]["content"]
        self.assertIn("Message 1:\n" + older, exam)
        self.assertIn("Message 3:\n" + self.RESUME, exam)
        told = outcome.said_to_writer()
        self.assertIn(ASKED, told)
        self.assertNotIn(older, told)
        self.assertEqual(outcome.stored[0]["turn"], 3)

    def test_the_parts_of_the_project_context_are_not_the_persons_messages(
        self,
    ) -> None:
        from packages import context_usage

        request = ChatRequest.model_validate(
            dict(
                messages=[
                    dict(role="user", content='{"project_instructions":"Be brief"}'),
                    dict(role="user", content=ASKED),
                    dict(role="assistant", content="Done."),
                    dict(role="user", content='{"document_passages":[]}'),
                    dict(role="user", content=self.RESUME),
                ],
                model="atlas-glm",
            )
        )
        token = context_usage.parts.set({})
        try:
            context_usage.register('{"project_instructions":"Be brief"}', {})
            context_usage.register('{"document_passages":[]}', {})
            self.assertEqual(examiner_turn.person_texts(request), [ASKED, self.RESUME])
        finally:
            context_usage.parts.reset(token)
        self.assertEqual(len(examiner_turn.person_texts(request)), 4)


class UnderLoadTests(unittest.IsolatedAsyncioTestCase):
    """A provider that is slow or silent, and an account with many turns."""

    async def test_a_judge_that_times_out_once_is_asked_again(self) -> None:
        outcome = await run_turn(
            "govern", script=[publication(), done()], judge_timeouts=1
        )
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        self.assertIn("3 of 3 proven", outcome.item.reponse)
        event = outcome.events[-1]
        self.assertEqual((event["retries"], event["failed_calls"]), (1, 0))
        self.assertEqual(event["retry_causes"], ["judge:timeout"])
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 2)

    async def test_a_judge_that_cannot_answer_ends_the_examination_once(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern", script=[publication(), done()], judge_timeouts=5
        )
        # Two attempts, in the loop; the end of the turn does not spend the
        # same time on the same version to learn the same thing.
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 2)
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        self.assertIn("**This result was not verified**", outcome.item.reponse)
        (stored,) = outcome.stored
        self.assertEqual((stored["state"], stored["examinations"]), ("not_proven", 1))
        # What code observed of the file is kept, whatever the judge could do.
        self.assertIn("sum,21", stored["observation"])
        self.assertEqual(stored["standing"][0]["name"], NAME)
        event = outcome.events[-1]
        self.assertEqual(event["failed_call_causes"], ["judge:timeout"])
        self.assertEqual(event["retries"], 1)

    async def test_checks_settled_before_the_judge_fails_stand(self) -> None:
        look = {
            "verdicts": [
                {"id": "C1", "status": "proven", "evidence": "sum,21"},
                {"id": "C3", "status": "failed", "evidence": "no header line"},
            ],
            "what_if": {"file": NAME, "read": ["A1"]},
        }

        def late(observation: str) -> dict[str, str]:
            raise TimeoutError

        outcome = await run_turn(
            "govern",
            script=[publication(), done(), done("As it is.")],
            actions=[look],
            judged=late,
        )
        (stored,) = outcome.stored
        statuses = {verdict["id"]: verdict["status"] for verdict in stored["verdicts"]}
        # The round that settled two checks stands; the one the judge never
        # reached is not proven, and the failure it had found was read again.
        self.assertEqual(statuses, {"C1": "proven", "C2": "not_proven", "C3": "failed"})
        self.assertEqual(stored["state"], "partial")
        self.assertEqual(len(outcome.calls(examiner.CONFIRM_SYS)), 1)
        self.assertIn(f"- Failed: {HEADER}", outcome.item.reponse)
        self.assertIn(f"- Not verified: {ROWS}", outcome.item.reponse)

    async def test_the_examiner_takes_no_slot_and_starts_no_workspace(self) -> None:
        asks = {"what_if": {"file": NAME, "read": ["A1"]}}

        def forbidden(self: Any) -> Any:
            raise AssertionError("a second workspace beside a running turn")

        with patch.object(examiner_govern.Governed, "_scratch", forbidden):
            outcome = await run_turn(
                "govern", script=[publication(), done()], actions=[asks]
            )
        plain = await run_turn("off", script=[publication(), done()])
        self.assertEqual(outcome.stored[0]["state"], "proven")
        # The task slot of the organization is taken once, by the turn itself
        # (the acquisition of its Work session): the examination asks the
        # broker for nothing that counts as a job.
        self.assertEqual(outcome.operations.count("acquire"), 1)
        self.assertEqual(sorted(set(outcome.operations)), sorted(set(plain.operations)))
        # The what-if the judge asked ran on a private copy in the area of the
        # turn's own workspace that the harness owns.
        (placed,) = outcome.workspace_writes
        self.assertTrue(placed.startswith("out/use/examiner/"))
        self.assertEqual(len(outcome.stored[0]["rounds"]), 1)

    async def test_delivered_files_whose_bytes_are_not_at_hand_are_not_missing(
        self,
    ) -> None:
        outcome = await run_turn("govern", kept=False)
        # A file was delivered; the examiner has no bytes to read: nothing is
        # proven, and nothing says that nothing was delivered.
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["state"], stored["reason"]),
            ("not_proven", "delivered_bytes_not_kept"),
        )
        self.assertIn(NAME, outcome.item.reponse)

    async def test_the_event_says_where_the_time_went(self) -> None:
        outcome = await run_turn(
            "govern",
            script=[publication(), done(), publication(), done("Repaired.")],
            versions=[WRONG, RIGHT],
        )
        phases = outcome.events[-1]["phase_seconds"]
        for phase in ("exam", "observation", "judgement", "repair", "reply", "save"):
            self.assertIn(phase, phases)
            self.assertGreaterEqual(phases[phase], 0)
        self.assertEqual(outcome.stored[0]["phase_seconds"], phases)


class ClosingTests(unittest.IsolatedAsyncioTestCase):
    """The end of a turn whose loop is replaced by its outcome."""

    async def test_a_turn_an_error_ended_is_examined_and_its_state_stored(
        self,
    ) -> None:
        from services.orchestrator.model import GatewayError

        refused = GatewayError("provider_quota", 402, "The account has no credit.")
        outcome = await run_turn("govern", raises=refused)
        # The error is the turn's outcome; what it had delivered is examined
        # on the time left, and stored for the run that follows.
        self.assertEqual(outcome.terminal, "failed")
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 1)
        self.assertEqual(outcome.replies(), [])
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["state"], stored["stop_reason"], stored["terminal"]),
            ("proven", "error", "failed"),
        )
        self.assertEqual(stored["delivered"][0]["name"], NAME)
        self.assertIsNone(examiner_turn.governing.get())
        self.assertIsNone(examiner_turn.current.get())

    async def test_a_cancelled_turn_leaves_its_state_without_waiting(self) -> None:
        outcome = await run_turn("govern", raises=asyncio.CancelledError())
        self.assertEqual(outcome.terminal, "cancelled")
        # No call of the judge for a turn the person stopped.
        self.assertEqual(outcome.calls(examiner.GRADE_SYS), [])
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["state"], stored["stop_reason"], stored["terminal"]),
            ("not_proven", "cancelled", "cancelled"),
        )
        self.assertEqual(stored["delivered"][0]["name"], NAME)
        self.assertIsNone(examiner_turn.governing.get())

    async def test_a_turn_stopped_by_a_limit_is_examined_and_its_state_stored(
        self,
    ) -> None:
        plain = await run_turn("off", stopped="tool_calls")
        self.assertEqual((plain.item.state, plain.terminal), ("failed", "failed"))
        outcome = await run_turn("govern", stopped="tool_calls")
        # What exists was examined, and it is proven: the file is delivered
        # as done, whatever stopped the work.
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 1)
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        (given,) = outcome.replies()
        self.assertEqual(given["draft"], "")
        self.assertEqual(given["work_stopped_because"], "the step limit was reached")
        text = outcome.item.reponse
        self.assertNotIn("Explicit stop", text)
        self.assertIn("3 of 3 proven", text)
        self.assertTrue(
            text.endswith(
                "The work stopped before its end: the step limit was reached."
            )
        )
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["state"], stored["stop_reason"], stored["terminal"]),
            ("proven", "step_limit", "completed"),
        )
        self.assertEqual(stored["delivered"][0]["name"], NAME)
        self.assertEqual(stored["delivered"][0]["file_id"], DELIVERABLE)

    async def test_a_stopped_turn_with_a_failed_result_stays_failed(self) -> None:
        outcome = await run_turn("govern", stopped="wall_clock", versions=[WRONG])
        self.assertEqual((outcome.item.state, outcome.terminal), ("failed", "failed"))
        self.assertEqual(outcome.item.work_failure["category"], "result_failed")
        self.assertIn(
            "The work stopped before its end: the time limit was reached.",
            outcome.item.work_failure["answer"],
        )
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["state"], stored["stop_reason"]), ("failed", "time_limit")
        )

    async def test_an_examination_the_envelope_cannot_afford_proves_nothing(
        self,
    ) -> None:
        with patch.object(examiner_govern, "MIN_EXAMINE_SECONDS", 10_000.0):
            outcome = await run_turn("govern")
        self.assertEqual(outcome.calls(examiner.GRADE_SYS), [])
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        self.assertTrue(outcome.item.reponse.startswith("The tally is ready."))
        self.assertIn("**This result was not verified**", outcome.item.reponse)
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["state"], stored["reason"]), ("not_proven", "envelope_time")
        )

    async def test_a_level_that_forbids_the_examiner_leaves_the_turn_as_it_was(
        self,
    ) -> None:
        plain = await run_turn("off", script=[publication(), done()], level="strict")
        outcome = await run_turn(
            "govern", script=[publication(), done()], level="strict"
        )
        # No word left for a shared provider.
        self.assertEqual(outcome.payloads, [])
        # The writer read the same conversation as without the examiner.
        self.assertEqual(
            json.dumps(plain.rounds, sort_keys=True),
            json.dumps(outcome.rounds, sort_keys=True),
        )
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        self.assertEqual(
            outcome.item.reponse,
            plain.item.reponse
            + "\n\n**This result was not verified**: the independent check "
            "could not run.",
        )
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["state"], stored["reason"], stored["privacy"]),
            ("not_proven", "privacy_level", "strict"),
        )
        self.assertEqual(outcome.spent, Decimal(0))

    async def test_the_next_turn_starts_with_the_state_of_the_work(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            first = await run_turn(
                "govern", stopped="wall_clock", versions=[WRONG], folder=folder
            )
            self.assertEqual(first.item.state, "failed")
            later = "Correct the sum, please"
            second = await run_turn(
                "govern",
                script=[publication(), done("Corrected.")],
                asked=later,
                earlier=[ASKED],
                folder=folder,
            )
        told = [
            str(message["content"])
            for message in second.rounds[0]
            if "State of the work so far" in str(message.get("content"))
        ]
        self.assertEqual(len(told), 1)
        state = json.loads(told[0].split("missing.\n", 1)[1])
        self.assertEqual(state["files_delivered_so_far"], [NAME])
        self.assertEqual(state["state_of_the_result"], "failed")
        self.assertEqual(state["checks_proven"], [ROWS, HEADER])
        self.assertEqual(
            state["checks_failed"],
            [
                {
                    "must_be_true": SUM,
                    "expected": "12 + 9 = 21",
                    "observed": "Seen for C1",
                }
            ],
        )
        self.assertEqual(state["previous_turn_stopped_because"], "time_limit")
        # The exam of the second turn is written from both messages.
        exam = second.calls(examiner.EXAM_SYS)[0]["messages"][1]["content"]
        self.assertIn(ASKED, exam)
        self.assertIn(later, exam)
        self.assertEqual([entry["turn"] for entry in second.stored], [2, 1])

    async def test_a_turn_run_again_after_a_failure_starts_with_its_state(
        self,
    ) -> None:
        """The chat runs a failed Work turn again in the same session, with
        the same messages (chat_work.py): the new run reads what the failed
        one left."""
        with tempfile.TemporaryDirectory() as folder:
            await run_turn(
                "govern", stopped="provider_error", versions=[], folder=folder
            )
            again = await run_turn(
                "govern", script=[publication(), done()], folder=folder
            )
        told = again.said_to_writer()
        self.assertIn("State of the work so far", told)
        self.assertIn('"previous_turn_stopped_because": "provider"', told)
        self.assertIn('"state_of_the_result": "failed"', told)
        # The run that succeeded replaces the failed one in the store.
        (stored,) = again.stored
        self.assertEqual((stored["turn"], stored["state"]), (1, "proven"))


@contextmanager
def ruling(rules: bool = True) -> Any:
    """A Work turn the examiner governs, for the code that asks."""
    token = examiner_turn.governing.set(
        Mock(rules=rules, available=True, propose=Mock(return_value=None))
    )
    try:
        yield
    finally:
        examiner_turn.governing.reset(token)


class StandAsideTests(unittest.IsolatedAsyncioTestCase):
    """While the examiner rules, each existing judging layer stands aside at
    the one predicate, and works as before when it does not."""

    def test_the_predicate_follows_the_turn_and_the_interaction(self) -> None:
        self.assertFalse(examiner_turn.governs())
        with ruling():
            self.assertTrue(examiner_turn.governs())
        with ruling(False):
            self.assertFalse(examiner_turn.governs())
        item = Interaction()
        self.assertFalse(examiner_turn.governs(item))
        item.steps.append({"phase": "examiner", "decides": False})
        self.assertFalse(examiner_turn.governs(item))
        item.steps.append({"phase": "examiner", "decides": True})
        self.assertTrue(examiner_turn.governs(item))

    async def test_the_file_check_neither_reads_refuses_nor_verifies(self) -> None:
        from services.orchestrator import deliverable_check

        tools = Mock(
            request_text="A note on the orchard rota",
            deliverable_refused=False,
            deliverable_checks=0,
            pictures_pending=[],
        )
        gaps = deliverable_check.Outcome(
            gaps=["the rota lacks Thursday"],
            certain=["the rota lacks Thursday"],
            measured=["the rota lacks Thursday"],
            checked=True,
        )
        with self.assertRaises(ValueError):
            deliverable_check.decide(tools, gaps)
        self.assertEqual(deliverable_check.verification(gaps)["status"], "failed")
        tools.deliverable_refused = False
        call = AsyncMock()
        with ruling():
            outcome = await deliverable_check.review(
                tools, ".docx", None, b"bytes", b"preview", [], complete=call
            )
            self.assertEqual(outcome, deliverable_check.Outcome())
            self.assertEqual(deliverable_check.decide(tools, gaps), "")
            self.assertEqual(deliverable_check.verification(gaps)["status"], "not_run")
        call.assert_not_awaited()
        self.assertFalse(tools.deliverable_refused)

    async def test_a_publication_is_neither_checked_nor_refused(self) -> None:
        """The whole publication path, with the publisher replaced."""
        from types import SimpleNamespace
        from uuid import uuid4

        from services.orchestrator import deliverable_check
        from services.orchestrator.project_document_tools import execute
        from services.orchestrator.terminal_client import ProjectPublisher

        def publishing_tools() -> Mock:
            execution = Mock()
            execution.check = AsyncMock()

            async def public(method: str, path: str) -> tuple[int, dict[str, Any]]:
                if path == "folders":
                    return 200, dict(items=[dict(id="folder", revision=0)])
                return 200, dict(deliverables_folder_id="folder")

            execution.broker.public = AsyncMock(side_effect=public)
            tools = Mock(execution=execution)
            tools.deliverables = []
            tools.requested_suffix = None
            tools.numbered_copies = False
            tools.calculation_refusals = set()
            tools.selection = None
            tools.check_model = SimpleNamespace(
                profile="atlas-qwen",
                strict=False,
                spent=Decimal(0),
                allowance=Decimal("0.1"),
            )
            tools.request_text = "A Word rota of the orchard with a line for Friday"
            tools.earlier_requests = []
            tools.deliverable_checks = 0
            tools.deliverable_refused = False
            return tools

        arguments = json.dumps(
            dict(
                path="rota.docx",
                content="# Rota\n\nThursday: Lindqvist waters the trees.",
                sources=[],
            )
        )
        lacking = {
            "text": json.dumps({"gaps": ["The rota has no line for Friday"]}),
            "cost_eur": "0.001",
        }
        written = AsyncMock(
            side_effect=lambda document, name, *rest: dict(
                id=str(uuid4()), file_version_id=str(uuid4()), relative_path=name
            )
        )
        judge = AsyncMock(return_value=lacking)
        with (
            patch.object(ProjectPublisher, "publish", written),
            patch.object(deliverable_check, "_complete", judge),
            patch(
                "services.orchestrator.file_results.project_deliverable_links",
                return_value="links",
            ),
        ):
            with self.assertRaisesRegex(ValueError, "no line for Friday"):
                await execute(publishing_tools(), "publish_document", arguments, 120)
            self.assertEqual(written.await_count, 0)
            judge.reset_mock()
            tools = publishing_tools()
            with ruling():
                result = await execute(tools, "publish_document", arguments, 120)
        # Published as built: no model read it, nothing was refused or noted,
        # and the publication does not say whether the file is right.
        self.assertEqual(written.await_count, 1)
        judge.assert_not_awaited()
        self.assertEqual(result["deliverable"]["relative_path"], "rota.docx")
        self.assertEqual(result["verification"]["status"], "not_run")
        self.assertNotIn("gaps", result)
        self.assertNotIn("note", result)
        self.assertFalse(tools.deliverable_refused)

    async def test_the_ledger_is_neither_checked_nor_a_refusal(self) -> None:
        from services.orchestrator import expectations

        tools = Mock(
            request_text="A note on the orchard rota",
            check_model=Mock(profile="atlas-glm"),
            expectations=None,
            deliverable_refused=False,
        )
        complete = AsyncMock()
        tools.expectations_complete = complete
        with ruling():
            results = await expectations.document_check(
                tools, "rota.docx", ".docx", None, "Rota of the orchard", 30
            )
            self.assertEqual(results, [])
            turn = Mock(spec=expectations.TurnLedger, repairs=0)
            tools.expectations = turn
            unmet = expectations.Result("R1", False, "the rota lacks Thursday")
            expectations.document_refusal(tools, [unmet])
        complete.assert_not_awaited()
        self.assertEqual(turn.repairs, 0)
        self.assertFalse(tools.deliverable_refused)

    def test_a_workbook_is_not_refused_for_its_calculations(self) -> None:
        from packages.doc_render.calculated import MISSING
        from services.orchestrator import project_document_tools as documents

        found = Mock(reason="missing", code=MISSING, columns=[])
        found.name = "Total"
        tools = Mock(
            request_text="Totals calculated automatically",
            calculation_refusals=set(),
            substance_refusals={},
            turn_deadline=None,
        )
        finding = Mock(code="formula_reads_only_empty_cells")
        with (
            patch.object(documents, "finding", return_value=found),
            patch(
                "packages.doc_render.references.findings", return_value=[finding]
            ) as read,
            patch.object(documents, "substance_refusal", return_value="refused"),
        ):
            with self.assertRaises(ValueError):
                documents.calculation_check(tools, Mock())
            with self.assertRaises(ValueError):
                documents.substance_check(tools, b"workbook", 1.0)
            read.reset_mock()
            tools.calculation_refusals.clear()
            with ruling():
                self.assertEqual(documents.calculation_check(tools, Mock()), "")
                self.assertEqual(documents.substance_check(tools, b"other", 1.0), "")
            read.assert_not_called()
        self.assertEqual(tools.calculation_refusals, set())

    async def test_an_image_is_not_reviewed(self) -> None:
        from services.orchestrator import deliverable_check, image_deliverables

        facts = Mock()
        with (
            ruling(),
            patch.object(image_deliverables, "certain_gaps") as certain,
        ):
            outcome = await image_deliverables.review(Mock(), facts, b"png", 30)
        self.assertEqual(outcome, deliverable_check.Outcome())
        certain.assert_not_called()

    async def loop(
        self, governed: bool, turns: list[Turn], **hooks: Any
    ) -> tuple[Any, list[list[dict[str, Any]]]]:
        from services.orchestrator.loop import Query, run

        seen: list[list[dict[str, Any]]] = []

        async def complete(messages: list[dict[str, Any]], timeout: float) -> Turn:
            seen.append([dict(message) for message in messages])
            return turns[len(seen) - 1]

        model = Mock(
            estimate=Mock(return_value=Reservation(100, Decimal("0.001"))),
            complete=AsyncMock(side_effect=complete),
            tools=[{"type": "function", "function": {"name": "publish_document"}}],
        )
        published = {
            "deliverable": {"relative_path": "rota.pdf"},
            "text": "[Download rota.pdf](/d)",
        }
        tools = Mock(
            estimate=Mock(return_value=Reservation(0, Decimal(0))),
            execute=AsyncMock(return_value=published),
            file_unverified=True,
        )
        limits = work_limits()
        with work_on(), ruling(governed):
            result = await run(
                Query(question="A PDF of the orchard rota", lang="en"),
                model,
                tools,
                "",
                limits,
                final_only=True,
                after_tools=lambda executed: "The file is published.",
                **hooks,
            )
        return result, seen

    async def test_the_loop_end_checks_stand_aside(self) -> None:
        from services.orchestrator import (
            answer_numbers,
            file_claims,
            handoff_review,
            number_provenance,
        )

        turns = [Turn("", (PUBLISH,)), Turn("The rota has been restored.")]
        environment = {
            "ATLAS_MODEL_ROUTER": "1",
            "ATLAS_HANDOFF_REVIEW": "on",
            "ATLAS_NUMBER_PROVENANCE": "revise",
        }
        for governed in (False, True):
            examined = AsyncMock(return_value=(None, Decimal("0.01")))
            tracked = number_provenance.current.set(number_provenance.Provenance())
            self.addCleanup(number_provenance.current.reset, tracked)
            with (
                patch.dict(os.environ, environment),
                patch.object(answer_numbers, "load", AsyncMock()),
                patch.object(answer_numbers, "missing", return_value=[]),
                patch.object(answer_numbers, "checked", return_value=[]) as numbers,
                patch.object(
                    handoff_review,
                    "handed_back",
                    AsyncMock(return_value=(None, Decimal(0))),
                ) as handed,
                patch.object(
                    file_claims, "held_to_file", return_value=("Held.", [])
                ) as held,
                patch.object(file_claims, "with_unmet", return_value="Unmet said."),
                patch.object(
                    file_claims, "without_unproven_status", return_value="Edited."
                ),
            ):
                result, _ = await self.loop(governed, list(turns), examine=examined)
            examined.assert_awaited_once()
            self.assertEqual(result.cost, Decimal("0.012"))
            if governed:
                handed.assert_not_awaited()
                numbers.assert_not_called()
                held.assert_not_called()
                # The writer's words reach the end of the loop as written.
                self.assertEqual(result.text, "The rota has been restored.")
            else:
                handed.assert_awaited_once()
                numbers.assert_called_once()
                held.assert_called_once()
                self.assertEqual(result.text, "Edited.")

    async def test_the_guards_come_first_and_a_failed_check_goes_back(self) -> None:
        order: list[str] = []
        steps = iter(["Publish the file first.", None, None])

        def before_final(executed: list[str]) -> str | None:
            order.append("guard")
            return next(steps)

        answers = iter([("Repair the rota.", Decimal(0)), (None, Decimal(0))])

        async def examine(
            answer: str, executed: list[str], seconds: float
        ) -> tuple[str | None, Decimal]:
            order.append("examiner")
            self.assertEqual(executed, ["publish_document"])
            self.assertGreater(seconds, 500)
            return next(answers)

        result, seen = await self.loop(
            True,
            [Turn("", (PUBLISH,)), Turn("One."), Turn("Two."), Turn("Three.")],
            before_final=before_final,
            examine=examine,
        )
        self.assertEqual(order, ["guard", "guard", "examiner", "guard", "examiner"])
        self.assertEqual(seen[2][-1]["content"], "Publish the file first.")
        self.assertEqual(
            seen[3][-2:],
            [
                {"role": "assistant", "content": "Two."},
                {"role": "user", "content": "Repair the rota."},
            ],
        )
        self.assertEqual((result.state, result.text), ("done", "Three."))

    async def test_context_of_the_turn_is_added_before_each_round(self) -> None:
        given = iter([[{"role": "system", "content": "State."}], [], []])
        result, seen = await self.loop(
            False,
            [Turn("", (PUBLISH,)), Turn("Done.")],
            context_messages=lambda: next(given),
        )
        self.assertEqual(seen[0][-1], {"role": "system", "content": "State."})
        self.assertEqual(json.dumps(seen[1]).count("State."), 1)
        self.assertEqual(result.text, "Done.")

    async def test_the_turn_adds_neither_notice_nor_test_note(self) -> None:
        from services.orchestrator.code_tools import WorkTools
        from services.orchestrator.work_delivery import MISSING_KEY

        for governed in (False, True):
            request = ChatRequest.model_validate(
                {"messages": [{"role": "user", "content": "A PDF of the orchard rota"}]}
            )
            tools = WorkTools(Mock(), Mock())
            tools.emit = AsyncMock()  # type: ignore[method-assign]
            tools.selection = Mock(deliverable_pending=Mock(return_value=True))
            model = Mock(file_requested=True, produces_files=True)
            finished = CodeResult()
            finished.state, finished.text = "done", "The rota is ready."
            limits = work_limits()
            with (
                work_on(),
                patch.object(code_mode, "run", AsyncMock(return_value=finished)),
                patch.object(
                    code_mode, "annotate", return_value=("Noted.", True)
                ) as noted,
                ruling(governed),
            ):
                result = await code_mode.execute_turn(request, model, tools, limits)
            if governed:
                self.assertEqual(result.text, "The rota is ready.")
                noted.assert_not_called()
                self.assertNotIn(MISSING_KEY, request.__dict__)
            else:
                self.assertEqual(result.text, "Noted.")
                self.assertTrue(request.__dict__[MISSING_KEY])

    async def test_a_reply_from_the_evidence_is_not_rewritten_by_the_chat(
        self,
    ) -> None:
        from services.orchestrator import chat_pipeline
        from services.orchestrator.constraints import pipeline

        request = ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": "A PDF of the orchard rota"}]}
        )
        for decides in (False, True):
            item = Interaction(reponse="Evidence reply.", state="done")
            item.steps.append({"phase": "examiner", "decides": decides})
            enforced = AsyncMock(
                return_value=Mock(constraints=[], log_line=Mock(return_value="line"))
            )
            with (
                patch.object(pipeline, "mode", return_value="code"),
                patch.object(pipeline, "enforce", enforced),
            ):
                await chat_pipeline._answer_constraints(request, item, None)
            self.assertEqual(enforced.await_count, 0 if decides else 1)


class PartsTests(unittest.IsolatedAsyncioTestCase):
    def test_the_check_step_has_its_status_in_every_language(self) -> None:
        from services.orchestrator import work_plan, work_progress

        for language in ("fr", "en", "de", "es", "it"):
            progress = work_progress.WorkProgress(language, lambda: True)
            shown = progress.step(
                {
                    "type": "tool",
                    "tool": examiner_govern.STATUS_TOOL,
                    "status": "running",
                }
            )
            self.assertEqual(
                shown, ("work_step", work_progress.LABELS[language]["checking"])
            )
            labels = work_progress.PLAN_LABELS[language]
            self.assertEqual(set(labels), set(work_progress.PLAN_LABELS["en"]))
            self.assertIn("examined_counts", labels)
        # A proven result closes the plan's check step; another one does not.
        for status, expected in (("passed", "completed"), ("failed", "in_progress")):
            plan = work_plan.ChatPlan("en", "atlas-glm", route="work-file")
            plan.propose(
                [
                    ("Write it", "document"),
                    ("Check it", "test"),
                    ("Hand it", "deliver"),
                ],
                source="code",
            )
            plan.tool("publish_document", "completed", "not_run")
            plan.tool(examiner_govern.STATUS_TOOL, "completed", status)
            self.assertEqual(plan.steps[1].status, expected)

    def test_the_state_of_the_work_is_compact_and_empty_without_a_past(self) -> None:
        self.assertEqual(examiner_govern.state_of_work(None), "")
        self.assertEqual(examiner_govern.state_of_work({"state": "not_applicable"}), "")
        long = "x" * 2000
        text = examiner_govern.state_of_work(
            {
                "state": "partial",
                "exam": {"checks": [{"id": "C1", "statement": SUM, "expected": "21"}]},
                "verdicts": [{"id": "C1", "status": "not_proven", "evidence": long}],
                "standing": [{"name": "ledger.xlsx"}],
            }
        )
        state = json.loads(text.split("missing.\n", 1)[1])
        self.assertEqual(state["files_delivered_so_far"], ["ledger.xlsx"])
        self.assertEqual(len(state["checks_not_proven"][0]["observed"]), 300)

    async def test_the_examiner_rules_only_while_it_can_judge(self) -> None:
        governed = examiner_govern.Governed.__new__(examiner_govern.Governed)
        governed.available, governed.idle, governed.unable = True, False, False
        governed.told_state = governed.told_exam = True

        async def written() -> Any:
            return examiner.Exam([examiner.Check("C1", SUM)])

        async def unwritten() -> Any:
            return None

        governed.exam = asyncio.ensure_future(asyncio.sleep(30))
        # Until the exam is known, and once it is written, the examiner rules.
        self.assertTrue(governed.rules)
        governed.exam.cancel()
        governed.exam = asyncio.ensure_future(written())
        await governed.exam
        self.assertTrue(governed.rules)
        # A final answer with nothing to judge leaves the layers their work,
        # until the writer works again.
        governed.idle = True
        self.assertFalse(governed.rules)
        self.assertEqual(governed.context(), [])
        self.assertTrue(governed.rules)
        # Nor does it rule while it could not judge, without a level that
        # allows it, or without an exam.
        governed.unable = True
        self.assertFalse(governed.rules)
        governed.unable, governed.available = False, False
        self.assertFalse(governed.rules)
        governed.available = True
        governed.exam = asyncio.ensure_future(unwritten())
        await governed.exam
        self.assertFalse(governed.rules)

    async def test_a_repair_must_fit_the_envelope(self) -> None:
        import time

        governed = examiner_govern.Governed.__new__(examiner_govern.Governed)
        examined = examiner_govern.Examined(
            examiner.Result("failed"), [], frozenset(), 0, 40.0, Decimal("0.02")
        )
        roomy = Mock(
            turn_deadline=time.monotonic() + 400,
            writing_seconds=30.0,
            model_calls_left=5,
            turn_cost_left=Decimal("0.50"),
            round_cost=Decimal("0.05"),
        )
        self.assertTrue(governed.affordable(roomy, examined))
        cases: dict[str, dict[str, Any]] = {
            "time": dict(turn_deadline=time.monotonic() + 120),
            "cost": dict(turn_cost_left=Decimal("0.11")),
            "model calls": dict(model_calls_left=1),
        }
        for name, change in cases.items():
            with self.subTest(name):
                tight = Mock(
                    **{
                        "turn_deadline": roomy.turn_deadline,
                        "writing_seconds": 30.0,
                        "model_calls_left": 5,
                        "turn_cost_left": Decimal("0.50"),
                        "round_cost": Decimal("0.05"),
                        **change,
                    }
                )
                self.assertFalse(governed.affordable(tight, examined))

    def test_the_loop_keeps_a_reserve_of_the_turn(self) -> None:
        governed = examiner_govern.Governed.__new__(examiner_govern.Governed)
        governed.available = True
        limits = work_limits(900, "3")
        with work_on():
            kept = governed.loop_limits(limits)
            self.assertEqual((kept.wall_clock, kept.cost), (720, Decimal("2.70")))
            self.assertEqual((kept.tool_calls, kept.model_calls), (20, 20))
            governed.available = False
            self.assertIs(governed.loop_limits(limits), limits)


if __name__ == "__main__":
    unittest.main()
