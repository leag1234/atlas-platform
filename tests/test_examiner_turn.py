"""The examiner in a Work turn: shadow mode changes nothing the person gets."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
import functools
import hashlib
import io
import json
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from services.orchestrator import code_mode, examiner, examiner_store, examiner_turn
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import CodeResult

ORG = "123e4567-e89b-12d3-a456-426614174000"
PROJECT = "123e4567-e89b-12d3-a456-426614174002"
SESSION = "123e4567-e89b-12d3-a456-426614174004"
CONVERSATION = "123e4567-e89b-12d3-a456-426614174006"
DELIVERABLE = "123e4567-e89b-12d3-a456-426614174008"
ASKED = (
    "A tally of the allotment committee's votes: Lindqvist 12, Abara 9, with the sum"
)


@functools.cache
def tally_workbook() -> bytes:
    """Built once: a workbook saved twice does not hold the same bytes when a
    second passes in between."""
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.title = "Votes"
    for row in (("Candidate", "Votes"), ("Lindqvist", 12), ("Abara", 9)):
        sheet.append(row)
    sheet["A4"], sheet["B4"] = "Sum", "=SUM(B2:B3)"
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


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
        "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "relative_path": "tally.xlsx",
    }


@dataclass
class Outcome:
    item: Interaction
    deliverables: list[dict[str, Any]]
    events: list[dict[str, Any]]
    payloads: list[dict[str, Any]] = field(default_factory=list)
    stored: list[dict[str, Any]] = field(default_factory=list)
    project_reads: int = 0
    workspace_actions: list[str] = field(default_factory=list)


def gateway(payloads: list[dict[str, Any]], judged: dict[str, str]) -> Any:
    """The gateway of a test: answers each examiner call by its instructions."""

    async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
        payloads.append(payload)
        instructions = payload["messages"][0]["content"]
        checks = [
            {"id": "C1", "statement": "The sum of the votes is 21", "critical": True},
            {"id": "C2", "statement": "Each candidate has a count"},
        ]
        if instructions in (examiner.EXAM_SYS, examiner.AUDIT_SYS):
            answer: dict[str, Any] = {"checks": checks}
        elif instructions == examiner.GRADE_SYS:
            answer = {
                "verdicts": [
                    {"id": name, "status": status, "evidence": "Hidden evidence"}
                    for name, status in judged.items()
                ],
                "summary": "Hidden summary",
            }
        else:
            answer = {"decision": "confirmed", "reason": "Hidden reason"}
        return {"text": json.dumps(answer), "cost_eur": "0.002"}

    return complete


async def run_turn(
    setting: str | None,
    *,
    deliver: bool = True,
    judged: dict[str, str] | None = None,
    stopped: bool = False,
    level: str = "standard",
) -> Outcome:
    """One Work turn through process_work with a scripted loop, the examiner
    set as given (None: the variable is absent)."""
    session = dict(
        id=SESSION,
        conversation_id=CONVERSATION,
        project_id=PROJECT,
        revision=0,
        effective_limits=dict(
            expanded_bytes=100,
            tool_calls=10,
            model_calls=11,
            wall_seconds=600,
            cost_eur=0.3,
            per_call_eur=0.1,
        ),
        base_file_versions=[],
        environment={},
    )
    outcome = Outcome(Interaction(), [], [])

    async def public(method: str, tail: str, *args: Any, **kwargs: Any) -> Any:
        if tail.startswith("work-sessions/"):
            return 200, session
        if tail == "":
            outcome.project_reads += 1
            return 200, {"privacy": level}
        return 200, {"items": []}

    broker = MagicMock(org=ORG, project=PROJECT)
    broker.public = AsyncMock(side_effect=public)
    broker.call = AsyncMock(return_value=dict(session=session, events=[]))

    async def invoke(action: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        outcome.workspace_actions.append(action)
        return {"entries": []}

    workspace = MagicMock()
    workspace.prepare = AsyncMock()
    workspace.cleanup = AsyncMock()
    workspace.invoke = AsyncMock(side_effect=invoke)
    execution = MagicMock(session=session)
    execution.broker = broker
    execution.fence = MagicMock(return_value={})
    execution.workspace.return_value = workspace
    execution.snapshot = AsyncMock()
    execution.turn = AsyncMock()
    request = ChatRequest.model_validate(
        dict(
            messages=[dict(role="user", content=ASKED)],
            conversation_id=CONVERSATION,
            project_id=PROJECT,
            model="atlas-glm",
        )
    )
    content = tally_workbook()

    async def turn(req: Any, model: Any, tools: Any, *args: Any, **kw: Any) -> Any:
        # The work takes time: the exam, asked at the start, is written meanwhile.
        await asyncio.sleep(0.05)
        if deliver:
            # What the publisher does when the loop publishes a file.
            examiner_turn.delivered("tally.xlsx", content)
            tools.deliverables.append(receipt(content))
        if stopped:
            return CodeResult(text="", state="tool_calls", reason="tool_calls")
        return CodeResult(text="The tally is ready.", state="done")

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
    }
    if setting is not None:
        environment["ATLAS_EXAMINER"] = setting
    with tempfile.TemporaryDirectory() as folder:
        environment["ATLAS_DATA_DIR"] = folder
        with (
            unittest.TestCase().assertLogs("services.orchestrator", "WARNING") as logs,
            # Work runs by its switches (ATLAS_PROJECT_MODE, ATLAS_STABLE), set
            # above: replacing the function that reads them would leave the
            # replacement in a module first imported during this turn.
            patch.dict(os.environ, environment),
            patch.object(code_mode, "execution_broker", return_value=broker),
            patch.object(code_mode, "WorkExecution", return_value=execution),
            patch.object(code_mode, "execute_turn", side_effect=turn),
            patch.object(
                examiner_turn,
                "_complete",
                gateway(outcome.payloads, judged or {"C1": "proven", "C2": "proven"}),
            ),
            patch.object(
                code_mode.CodeModel,
                "connect",
                AsyncMock(
                    return_value=MagicMock(
                        spec=code_mode.CodeModel,
                        spent=Decimal(0),
                        input_tokens=0,
                        output_tokens=0,
                        work_unknown_eur=Decimal(0),
                        work_unknown=False,
                    )
                ),
            ),
        ):
            if setting is None:
                os.environ.pop("ATLAS_EXAMINER", None)
            await code_mode.process_work(
                request,
                outcome.item,
                subject="editor",
                org_id=ORG,
                project_id=PROJECT,
                session_id=SESSION,
            )
            await examiner_turn.idle()
            outcome.stored = examiner_store.results() if os.listdir(folder) else []
    outcome.deliverables = list(request.__dict__.get("work_deliverables") or [])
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


class ShadowTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_off_runs_nothing(self) -> None:
        for setting in (None, "off", "anything"):
            outcome = await run_turn(setting)
            self.assertEqual(outcome.payloads, [])
            self.assertEqual(outcome.events, [])
            self.assertEqual(outcome.stored, [])
            self.assertNotIn("recalculate", outcome.workspace_actions)
            # The project is read once, by the turn itself.
            self.assertEqual(outcome.project_reads, 1)
            self.assertIsNone(examiner_turn.current.get())
            self.assertEqual(examiner_turn.tasks, set())

    async def test_shadow_leaves_the_answer_state_and_deliverables_identical(
        self,
    ) -> None:
        off = await run_turn(None)
        shadow = await run_turn("shadow")
        self.assertEqual(off.item.reponse.encode(), shadow.item.reponse.encode())
        self.assertIn("tally.xlsx", off.item.reponse)
        self.assertEqual(off.item.state, shadow.item.state)
        self.assertEqual(off.item.erreurs, shadow.item.erreurs)
        self.assertEqual(off.item.work_failure, shadow.item.work_failure)
        self.assertEqual(off.item.images, shadow.item.images)
        self.assertEqual(off.item.verification, shadow.item.verification)
        self.assertEqual(
            json.dumps(off.deliverables, sort_keys=True).encode(),
            json.dumps(shadow.deliverables, sort_keys=True).encode(),
        )
        # The examiner ran in the shadow turn, and only there.
        self.assertEqual(off.events, [])
        self.assertEqual(len(shadow.events), 1)
        # What the exam cost during the turn is in the turn's spend.
        self.assertEqual(off.item.cout_eur, 0.0)
        self.assertAlmostEqual(shadow.item.cout_eur, 0.004)

    async def test_a_shadow_turn_records_an_event_and_the_full_result(self) -> None:
        outcome = await run_turn("shadow")
        (event,) = outcome.events
        self.assertEqual(event["event"], "examiner")
        self.assertEqual((event["mode"], event["state"]), ("shadow", "proven"))
        self.assertEqual((event["session"], event["turn"]), (SESSION, 1))
        self.assertEqual((event["checks"], event["proven"]), (2, 2))
        self.assertEqual((event["files"], event["formats"]), (1, [".xlsx"]))
        self.assertEqual((event["calls"], event["failed_calls"]), (3, 0))
        self.assertEqual(event["cost_eur"], "0.006")
        self.assertEqual(event["cost_in_turn_eur"], "0.004")
        self.assertEqual(event["terminal"], "completed")
        self.assertEqual(
            (event["writer_profile"], event["judge_profile"], event["second_profile"]),
            ("atlas-glm", "atlas-deepseek", "atlas-qwen"),
        )
        # The journal holds no word of the person, of the file or of the judge.
        line = json.dumps(event)
        for word in ("Lindqvist", "Abara", "allotment", "Votes", "Hidden", "SUM"):
            self.assertNotIn(word, line)
        # The exam was written from the person's message, before the work.
        self.assertEqual(
            outcome.payloads[0]["messages"][0]["content"], examiner.EXAM_SYS
        )
        self.assertIn(ASKED, outcome.payloads[0]["messages"][1]["content"])
        self.assertEqual(outcome.payloads[0]["profile"], "atlas-deepseek")
        self.assertEqual(outcome.payloads[1]["profile"], "atlas-qwen")
        # The observation was made in the turn's workspace, and judged.
        self.assertIn("recalculate", outcome.workspace_actions)
        judged = outcome.payloads[2]["messages"][1]["content"]
        self.assertIn("WORKBOOK tally.xlsx", judged)
        self.assertIn("B4: =SUM(B2:B3)", judged)
        (stored,) = outcome.stored
        self.assertEqual((stored["session"], stored["turn"]), (SESSION, 1))
        self.assertEqual(stored["state"], "proven")
        self.assertEqual(stored["verdicts"][0]["evidence"], "Hidden evidence")
        self.assertEqual(stored["standing"][0]["name"], "tally.xlsx")

    async def test_a_failure_is_recorded_and_changes_nothing_for_the_person(
        self,
    ) -> None:
        off = await run_turn(None)
        shadow = await run_turn("shadow", judged={"C1": "failed", "C2": "proven"})
        self.assertEqual(off.item.reponse, shadow.item.reponse)
        self.assertEqual(off.item.state, shadow.item.state)
        (event,) = shadow.events
        self.assertEqual((event["state"], event["critical_failed"]), ("failed", 1))

    async def test_a_strict_project_sends_nothing_and_proves_nothing(self) -> None:
        off = await run_turn(None, level="strict")
        shadow = await run_turn("shadow", level="strict")
        self.assertEqual(off.item.reponse, shadow.item.reponse)
        self.assertEqual(off.item.state, shadow.item.state)
        # No word left for a shared provider, and no file was described for
        # a judge that cannot be asked.
        self.assertEqual(shadow.payloads, [])
        self.assertNotIn("recalculate", shadow.workspace_actions)
        (event,) = shadow.events
        self.assertEqual((event["state"], event["reason"]), ("not_proven", "no_exam"))
        self.assertEqual(event["privacy"], "strict")
        self.assertEqual(event["failed_call_causes"], ["exam:privacy_level"])
        self.assertEqual((event["proven"], event["cost_eur"]), (0, "0"))

    async def test_a_turn_that_delivered_nothing_is_examined_too(self) -> None:
        off = await run_turn(None, deliver=False, stopped=True)
        shadow = await run_turn("shadow", deliver=False, stopped=True)
        self.assertEqual(off.item.reponse, shadow.item.reponse)
        self.assertEqual(off.item.state, shadow.item.state)
        (event,) = shadow.events
        self.assertEqual(
            (event["state"], event["reason"]), ("failed", "nothing_delivered")
        )
        self.assertEqual(event["terminal"], "failed")
        self.assertEqual((event["failed"], event["files"]), (2, 0))
        # Code is sure of it: no judge was asked.
        self.assertEqual(len(shadow.payloads), 2)


class FakeWorkspace:
    """A workspace of a test: records what is asked and answers from a script."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.written: list[str] = []
        self.prepared = self.cleaned = 0

    async def prepare(self) -> None:
        self.prepared += 1

    async def cleanup(self) -> None:
        self.cleaned += 1

    async def write_bytes(self, path: str, content: bytes, timeout: float) -> int:
        self.written.append(path)
        return len(content)

    async def invoke(
        self, action: str, args: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        self.asked.append((action, args))
        answer = self.answers.get(action, {})
        if isinstance(answer, list):
            answer = answer.pop(0)
        return dict(answer)


class InstrumentTests(unittest.IsolatedAsyncioTestCase):
    async def test_recalculation_returns_the_engine_workbook_or_the_same_bytes(
        self,
    ) -> None:
        import base64

        content = tally_workbook()
        same = FakeWorkspace(recalculate={"recalculated": False, "formula_cells": 1})
        instruments = examiner_turn.ProductInstruments(same)
        self.assertEqual(await instruments.recalculate("t.xlsx", content, 30), content)
        self.assertEqual(same.asked[0][0], "recalculate")
        engine = FakeWorkspace(
            recalculate={
                "recalculated": True,
                "content": base64.b64encode(b"engine bytes").decode(),
            }
        )
        instruments = examiner_turn.ProductInstruments(engine)
        self.assertEqual(
            await instruments.recalculate("t.xlsx", content, 30), b"engine bytes"
        )

    async def test_an_engine_error_is_unavailable_with_a_code_and_no_content(
        self,
    ) -> None:
        for error, cause in (
            ("office_engine_unavailable", "office_engine_unavailable"),
            ("'Votes of the allotment'", "engine_error"),
            ("Lindqvist", "engine_error"),
        ):
            instruments = examiner_turn.ProductInstruments(
                FakeWorkspace(recalculate={"error": error})
            )
            with self.assertRaises(examiner.Unavailable) as raised:
                await instruments.recalculate("t.xlsx", tally_workbook(), 30)
            self.assertEqual(str(raised.exception), cause)

    async def test_after_the_turn_a_what_if_runs_in_the_examiners_own_workspace(
        self,
    ) -> None:
        own = FakeWorkspace(use_file={"changed": [], "changed_count": 0})
        instruments = examiner_turn.ProductInstruments(scratch=lambda: own)
        edits = [{"sheet": "Votes", "cell": "B2", "value": 112}]
        content = tally_workbook()
        for _ in range(2):
            outcome = await instruments.what_if(
                "tally.xlsx", content, edits, ["Votes!B4"], 60
            )
        self.assertEqual(outcome["changed_count"], 0)
        # The file is placed once, in a workspace made for it and erased after.
        self.assertEqual((own.prepared, len(own.written)), (1, 1))
        action, arguments = own.asked[0]
        self.assertEqual(action, "use_file")
        self.assertEqual(arguments["path"], own.written[0])
        self.assertEqual(arguments["edits"], edits)
        self.assertEqual(arguments["read"], ["Votes!B4"])
        await instruments.close()
        self.assertEqual(own.cleaned, 1)

    async def test_a_command_runs_in_a_new_copy_of_the_files_each_time(self) -> None:
        ended = {"output": "lent\n", "exit_code": 0, "timed_out": False}
        own = FakeWorkspace(run_command=[ended, ended, {"error": "no_shell"}])
        turn = FakeWorkspace()
        instruments = examiner_turn.ProductInstruments(turn, scratch=lambda: own)
        instruments.hold([examiner.Delivered("desk/app.py", b"print('lent')")])
        for _ in range(2):
            outcome = await instruments.run("python3 desk/app.py", 20)
            self.assertEqual(outcome["output"], "lent\n")
        # Placed once, never in the turn's workspace, and used in a folder of its own.
        self.assertEqual((own.prepared, len(own.written), turn.asked), (1, 1, []))
        first, second = (asked["command"] for _, asked in own.asked)
        self.assertNotEqual(first, second)
        self.assertTrue(first.endswith("\npython3 desk/app.py"))
        with self.assertRaises(examiner.Unavailable):
            await instruments.run("python3 desk/app.py", 20)
        await instruments.close()
        self.assertEqual(own.cleaned, 1)

    def test_what_a_command_leaves_in_the_background_ends_with_it(self) -> None:
        import subprocess
        import time

        started = time.monotonic()
        ended = subprocess.run(
            [
                "sh",
                "-c",
                examiner_turn.ENDS_WITH_IT + "\nsleep 30 &\necho lent; exit 4",
            ],
            capture_output=True,
            start_new_session=True,
            timeout=20,
        )
        self.assertEqual((ended.returncode, ended.stdout), (4, b"lent\n"))
        self.assertLess(time.monotonic() - started, 10)

    def test_the_files_keep_their_names_and_a_script_can_be_started(self) -> None:
        import tarfile

        files = {"desk/start.sh": b"#!/bin/sh\n", "desk/app.py": b"print(1)"}
        with tarfile.open(fileobj=io.BytesIO(examiner_turn.packed(files))) as tar:
            modes = {item.name: item.mode for item in tar}
        self.assertEqual(modes, {"desk/start.sh": 0o755, "desk/app.py": 0o644})

    async def test_during_a_turn_a_what_if_starts_no_second_workspace(self) -> None:
        from services.orchestrator import use_evidence

        turn = FakeWorkspace(use_file={"changed": [], "changed_count": 0})

        def forbidden() -> Any:
            raise AssertionError("a second workspace beside a running turn")

        instruments = examiner_turn.ProductInstruments(turn, scratch=forbidden)
        edits = [{"sheet": "Votes", "cell": "B2", "value": 112}]
        content = tally_workbook()
        for _ in range(2):
            outcome = await instruments.what_if(
                "tally.xlsx", content, edits, ["Votes!B4"], 60
            )
        self.assertEqual(outcome["changed_count"], 0)
        # A private copy, placed once in the area of the workspace the harness
        # owns: never one of the turn's files, and never saved with them.
        (placed,) = turn.written
        self.assertTrue(placed.startswith(use_evidence.HARNESS_AREA + "examiner/"))
        self.assertTrue(use_evidence.harness_file(placed))
        self.assertEqual(
            [arguments["path"] for action, arguments in turn.asked], [placed, placed]
        )
        self.assertEqual(turn.prepared, 0)
        # The copies are removed when the examination closes.
        await instruments.close()
        action, arguments = turn.asked[-1]
        self.assertEqual(action, "run_command")
        self.assertIn(use_evidence.HARNESS_AREA + "examiner", arguments["command"])
        self.assertEqual(turn.cleaned, 0)

    async def test_a_call_still_receiving_output_runs_to_the_examinations_end(
        self,
    ) -> None:
        import time as clock

        from agent_provider import AgentRequest

        sent: list[tuple[dict[str, Any], float]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            sent.append((payload, seconds))
            return {"text": json.dumps({"verdicts": []})}

        environment = {
            "ATLAS_HIDDEN_PROFILES": "",
            "ATLAS_PROVIDER": "",
            "ATLAS_EXAMINER_PROFILE": "",
            "ATLAS_EXAMINER_SECOND_PROFILE": "",
        }
        with patch.dict(os.environ, environment):
            caller = examiner_turn.GatewayCaller("atlas-glm", complete)
            messages = [{"role": "user", "content": "x"}]
            # Outside an examination a call keeps to its own bound.
            self.assertEqual(caller.bound(120), 120)
            await caller.complete("judge", messages, max_tokens=100, seconds=120)
            # Within one, the gateway keeps a call that still receives output
            # until the examination ends, and cuts one that went silent.
            caller.until = clock.monotonic() + 200
            self.assertAlmostEqual(caller.bound(120), 200, delta=1)
            await caller.complete("judge", messages, max_tokens=100, seconds=120)
            caller.until = clock.monotonic() + 30
            self.assertEqual(caller.bound(120), 120)
        (plain, waited), (extended, longer) = sent
        self.assertNotIn("progress_timeout", plain)
        self.assertEqual((plain["timeout"], waited), (120.0, 125))
        self.assertEqual(extended["timeout"], 120.0)
        self.assertAlmostEqual(extended["progress_timeout"], 200, delta=1)
        self.assertAlmostEqual(longer, 205, delta=1)
        for payload in (plain, extended):
            request = AgentRequest.model_validate(payload)
            # No other model answers in the examiner's place.
            self.assertTrue(request.single_attempt)

    async def test_a_malformed_what_if_is_answered_without_any_workspace(self) -> None:
        instruments = examiner_turn.ProductInstruments()
        outcome = await instruments.what_if(
            "tally.xlsx",
            b"x",
            [{"sheet": None, "cell": "second row", "value": 1}],
            [],
            60,
        )
        self.assertIn("invalid action", outcome["error"])
        with self.assertRaises(examiner.Unavailable):
            await instruments.what_if("tally.xlsx", b"x", [], ["Votes!B4"], 60)

    async def test_the_pages_keep_what_the_renderer_measured(self) -> None:
        from services.retrieval import deliverable_render

        page = deliverable_render.Page(b"\xff\xd8\xff", 10, 14)
        rendered = deliverable_render.Rendered((page, page), 2, False, (0.8, 0.1))
        with patch.object(deliverable_render, "render_pages", return_value=rendered):
            laid_out = await examiner_turn.ProductInstruments().pages(
                "minutes.docx", b"x", 30
            )
        self.assertEqual(laid_out.total, 2)
        self.assertEqual(len(laid_out.images), 2)
        self.assertEqual(laid_out.filled, (0.8, 0.1))

    async def test_an_engine_failure_of_a_what_if_is_marked_unavailable(self) -> None:
        own = FakeWorkspace(use_file={"error": "office_conversion_failed"})
        instruments = examiner_turn.ProductInstruments(scratch=lambda: own)
        outcome = await instruments.what_if("t.xlsx", b"x", [], ["Votes!B4"], 60)
        self.assertTrue(outcome["unavailable"])
        own = FakeWorkspace(use_file={"error": "unknown_sheet: Tally; sheets: Votes"})
        instruments = examiner_turn.ProductInstruments(scratch=lambda: own)
        outcome = await instruments.what_if("t.xlsx", b"x", [], ["Tally!B4"], 60)
        self.assertNotIn("unavailable", outcome)

    async def test_python_tests_run_in_a_copy_of_the_workspace(self) -> None:
        workspace = FakeWorkspace(
            run_command=[
                {"exit_code": 1, "output": "/usr/bin/python3: No module named pytest"},
                {"exit_code": 0, "output": "Ran 3 tests in 0.01s\n\nOK"},
            ]
        )
        instruments = examiner_turn.ProductInstruments(workspace)
        run = await instruments.tests(["tally.py", "tests/test_tally.py"], 60)
        assert run is not None
        self.assertEqual(
            (run.command, run.exit_code), ("python3 -m unittest discover -v", 0)
        )
        self.assertIn("Ran 3 tests", run.output)
        for _, arguments in workspace.asked:
            self.assertIn("cp -a . /tmp/examiner-tree", arguments["command"])
        # No test file among the delivered names: nothing is run.
        idle = FakeWorkspace()
        self.assertIsNone(
            await examiner_turn.ProductInstruments(idle).tests(["tally.py"], 60)
        )
        self.assertEqual(idle.asked, [])

    async def test_tests_nobody_can_run_here_are_said_or_read_from_the_record(
        self,
    ) -> None:
        from services.orchestrator.code_verification import Verification

        answers = [
            {"exit_code": 1, "output": "No module named pytest"},
            {"exit_code": 5, "output": "Ran 0 tests in 0.000s\n\nNO TESTS RAN"},
        ]
        instruments = examiner_turn.ProductInstruments(
            FakeWorkspace(run_command=list(answers))
        )
        with self.assertRaises(examiner.Unavailable):
            await instruments.tests(["test_tally.py"], 60)
        record = Verification()
        record.runs.append(
            dict(command="go test ./...", exit_code=0, failed=False, conclusive=True)
        )
        instruments = examiner_turn.ProductInstruments(
            FakeWorkspace(run_command=list(answers)), verification=record
        )
        run = await instruments.tests(["test_tally.py"], 60)
        assert run is not None
        self.assertEqual((run.command, run.exit_code), ("go test ./...", 0))
        self.assertIn("not run again by the examiner", run.note)

    async def test_the_files_examined_are_the_ones_the_turn_delivered(self) -> None:
        collector = examiner_turn.Collector()
        first, second = b"first draft", tally_workbook()
        collector.add("tally.xlsx", first)
        collector.add("tally.xlsx", second)
        token = examiner_turn.current.set(collector)
        try:
            examiner_turn.delivered("notes.md", b"kept but not delivered")
        finally:
            examiner_turn.current.reset(token)
        examiner_turn.delivered("late.md", b"no examination is running")
        self.assertEqual(len(collector.files), 3)
        examination = examiner_turn.Examination.__new__(examiner_turn.Examination)
        examination.collector, examination.files = collector, None
        examination.turn, examination.not_kept = 3, 0
        tools = MagicMock(deliverables=[receipt(second), {"relative_path": "lost.pdf"}])
        files = examination._delivered(tools)
        self.assertEqual(
            [(file.name, file.content, file.after_message) for file in files],
            [("tally.xlsx", second, 3)],
        )
        self.assertEqual(examination.not_kept, 1)

    def test_only_codes_enter_the_journal(self) -> None:
        self.assertEqual(
            examiner_turn.safe_code("use_file_timeout", "engine_error"),
            "use_file_timeout",
        )
        for text in ("Lindqvist", "file_not_found: votes.xlsx", "Votes_2026", ""):
            self.assertEqual(
                examiner_turn.safe_code(text, "engine_error"), "engine_error"
            )

    def test_the_setting_is_off_unless_shadow(self) -> None:
        for value, expected in (
            ("shadow", "shadow"),
            (" Shadow ", "shadow"),
            ("off", "off"),
            ("1", "off"),
            ("", "off"),
        ):
            with patch.dict(os.environ, {"ATLAS_EXAMINER": value}):
                self.assertEqual(examiner_turn.mode(), expected)


if __name__ == "__main__":
    unittest.main()
