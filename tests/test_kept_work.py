"""The work a Work turn did is kept when one of its own limits, or a failure of
its checks, ends it: it is proposed to the person, and the next turn of the
conversation starts from what the project does not hold (kept_work.py). The
projects, the files and the requests are invented."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from collections.abc import Callable
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest import mock
from uuid import uuid4

import test_examiner_changes as turns
import test_workspace_copies as sessions
from test_examiner_changes import FOLDER, Outcome, run_turn, said

from services.orchestrator import (
    code_mode,
    examiner,
    examiner_govern,
    examiner_turn,
    file_states,
    kept_work,
    turn_end,
    waiting_changes,
    work_save,
    workspace_copies,
)
from services.orchestrator.loop import (
    Call,
    CodeResult,
    Limits,
    Query,
    Reservation,
    Turn,
    run,
)

FERRY, BUOY = "ferry.py", "buoy.py"
OLD_FERRY = b"def seats(rows):\n    return rows * 4 + 1\n"
NEW_FERRY = b"def seats(rows):\n    return rows * 4\n"
OLD_BUOY = b"COLOURS = ['red']\n"
NEW_BUOY = b"COLOURS = ['red', 'green']\n"
HALF = b"def seats(rows):\n    return (rows *\n"
PROJECT = {FERRY: OLD_FERRY, BUOY: OLD_BUOY}


def edit(name: str, number: int = 1) -> Call:
    path = FOLDER + "/" + name
    return Call(f"{name}{number}", "edit_file", json.dumps({"path": path, "n": number}))


BOTH = [Turn("", (edit(FERRY), edit(BUOY)))]


def seen(observation: str) -> dict[str, str]:
    """The judge of these tests: both files are as they were asked (the
    observation shows the earlier versions too, as given data)."""
    right = "'green'" in observation and "return rows * 4\n" in observation
    return dict.fromkeys(("C1", "C2"), "proven" if right else "failed")


async def stopped(**changes: Any) -> Outcome:
    """A turn that changes both files, then is stopped by the given limit."""
    given: dict[str, Any] = dict(
        project=dict(PROJECT),
        edits=[NEW_FERRY, NEW_BUOY],
        judge=seen,
        stored=True,
    )
    script = changes.pop("script", BOTH)
    return await run_turn("govern", list(script), **{**given, **changes})


def told(outcome: Outcome) -> dict[str, Any]:
    """The workspace context the writer's first round was given."""
    for message in outcome.rounds[0]:
        text = str(message.get("content"))
        if text.startswith('{"code_workspace"'):
            found: dict[str, Any] = json.loads(text)["code_workspace"]
            return found
    raise AssertionError("no workspace context")


class StoppedTurnTests(unittest.IsolatedAsyncioTestCase):
    """Each limit, with the real loop where it can reach it."""

    def assert_applied(self, outcome: Outcome) -> None:
        self.assertEqual(
            [approval["effects"]["path"] for approval in outcome.world.approvals],
            [FERRY, BUOY],
        )
        self.assertEqual(outcome.world.posted, [(FERRY, NEW_FERRY), (BUOY, NEW_BUOY)])
        self.assertEqual(
            (outcome.item.state, outcome.world.terminal), ("done", "completed")
        )
        for name in PROJECT:
            self.assertIn(f"Project file updated: [{name}]", outcome.item.reponse)

    async def test_the_cost_limit_after_two_changed_files(self) -> None:
        outcome = await stopped(
            script=[*BOTH, Turn("", (edit(BUOY, 2),))],
            edits=[NEW_FERRY, OLD_BUOY + b"\n", NEW_BUOY],
            round_cost="0.3",
        )
        self.assert_applied(outcome)
        self.assertEqual(len(outcome.rounds), 2)
        text = outcome.item.reponse
        self.assertIn("2 of 2 proven", text)
        self.assertIn(
            "The work stopped before its end: the budget limit for this turn was "
            "reached.",
            text,
        )
        self.assertEqual(outcome.stored[0]["stop_reason"], "budget")

    async def test_the_judge_fails_twice(self) -> None:
        outcome = await stopped(script=[*BOTH, Turn("", ())], round_cost="0.5", cut=2)
        self.assert_applied(outcome)
        text = outcome.item.reponse
        self.assertTrue(
            text.startswith(
                "The work stopped before its end: the budget limit for this turn "
                "was reached. What was done is delivered as it stands."
            ),
            text,
        )
        self.assertIn("**This result was not verified**", text)
        self.assertNotIn("Explicit stop", text)
        self.assertNotIn("No usable result", text)
        (stored,) = outcome.stored
        self.assertEqual(stored["reported"], "delivered_not_verified")
        self.assertEqual(outcome.item.work_failure, {})
        # Examined once: a version the judge could not read is not read again.
        self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 2)

    async def test_the_step_limit(self) -> None:
        outcome = await stopped(
            script=[*BOTH, Turn("", (edit(BUOY, 2),))], tool_calls=2
        )
        self.assert_applied(outcome)
        self.assertIn("the step limit was reached", outcome.item.reponse)

    async def test_the_time_and_the_output_limits(self) -> None:
        for reason, words in (
            ("wall_clock", "the time limit was reached"),
            ("output_budget", "the budget limit for this turn was reached"),
            ("provider_error", "the AI model service returned an error"),
        ):
            with self.subTest(reason=reason):
                outcome = await stopped(stop=reason)
                self.assert_applied(outcome)
                self.assertIn(words, outcome.item.reponse)

    async def test_declined_nothing_is_written_and_it_is_said(self) -> None:
        for cut in (0, 2):
            with self.subTest(cut=cut):
                outcome = await stopped(
                    stop="cost", answers=["denied", "denied"], cut=cut
                )
                self.assertEqual(len(outcome.world.approvals), 2)
                self.assertEqual(outcome.world.posted, [])
                self.assertEqual(outcome.world.project, PROJECT)
                self.assertNotIn("Project file updated", outcome.item.reponse)
                self.assertNotIn("The change is kept", outcome.item.reponse)
                if cut:
                    # Nobody judged it and nothing is applied: the turn failed,
                    # and its answer says what is not saved.
                    self.assertEqual(outcome.world.terminal, "failed")
                    reply = code_mode.work_failure_reply(outcome.item, "en") or ""
                    self.assertIn("This change was declined", reply)
                    self.assertIn("the budget limit for this turn", reply)
                else:
                    for name in PROJECT:
                        self.assertEqual(outcome.item.reponse.count(f"[{name}]"), 1)
                    self.assertIn("This change was declined", outcome.item.reponse)

    async def test_an_answer_that_does_not_come_leaves_the_changes_waiting(
        self,
    ) -> None:
        outcome = await stopped(stop="cost", answers=["waiting", "waiting"])
        self.assertEqual(outcome.world.posted, [])
        # One line for each file: what waits, and until when.
        lines = [
            line for line in outcome.item.reponse.split("\n") if "Proposed: " in line
        ]
        self.assertEqual(len(lines), 2)
        for name, line in zip(PROJECT, lines, strict=True):
            self.assertIn(f"[{name}](", line)
            self.assertIn("waits for your approval on its card", line)
            self.assertNotIn("ask Atlas", line)

    async def test_no_time_left_to_ask(self) -> None:
        outcome = await stopped(stop="wall_clock", wall_seconds=5, cut=2)
        self.assertEqual(outcome.world.approvals, [])
        self.assertEqual(outcome.world.terminal, "failed")
        reply = code_mode.work_failure_reply(outcome.item, "en") or ""
        self.assertIn("before your approval could be asked", reply)
        self.assertNotIn("expired", reply)

    async def test_nobody_attends_the_turn(self) -> None:
        """Behind the chat the overwrite is approved on the person's behalf, a
        few seconds before the end too."""
        outcome = await stopped(stop="wall_clock", wall_seconds=60, unattended=True)
        self.assertEqual(outcome.world.posted, [(FERRY, NEW_FERRY), (BUOY, NEW_BUOY)])

    async def test_a_turn_the_person_stopped_proposes_nothing(self) -> None:
        outcome = await stopped(stop="cancelled")
        self.assertEqual(outcome.world.terminal, "cancelled")
        self.assertEqual(outcome.world.approvals, [])
        self.assertEqual(outcome.world.project, PROJECT)
        self.assertEqual(outcome.world.written, [])

    async def test_a_file_left_in_the_middle_of_a_change(self) -> None:
        outcome = await stopped(stop="cost", edits=[HALF, NEW_BUOY])
        (approval,) = outcome.world.approvals
        self.assertEqual(approval["effects"]["path"], BUOY)
        self.assertEqual(outcome.world.posted, [(BUOY, NEW_BUOY)])
        self.assertIn("Not proposed: [ferry.py](", outcome.item.reponse)
        self.assertNotIn("Not saved", outcome.item.reponse)

    async def test_the_same_when_no_examiner_runs(self) -> None:
        outcome = await run_turn(
            "off",
            list(BOTH),
            project=dict(PROJECT),
            edits=[NEW_FERRY, NEW_BUOY],
            stop="cost",
            stored=True,
        )
        self.assertEqual(outcome.world.posted, [(FERRY, NEW_FERRY), (BUOY, NEW_BUOY)])
        reply = code_mode.work_failure_reply(outcome.item, "en") or ""
        self.assertIn("Project file updated: [ferry.py]", reply)
        self.assertIn("the budget limit for this turn was reached", reply)

    def test_what_opens(self) -> None:
        for name, content, expected in (
            ("a.py", NEW_FERRY, True),
            ("a.py", HALF, False),
            ("a.json", b'{"a": 1}', True),
            ("a.json", b'{"a": ', False),
            ("a.toml", b"a = 1\n", True),
            ("a.toml", b"a = \n", False),
            ("a.md", b"# A (", True),
            ("a.md", b"\xff\xfe", False),
            ("a.xlsx", b"PK", False),
            ("a.xlsx", turns.workbook(600), True),
            ("a.png", b"no picture", False),
        ):
            with self.subTest(name=name, content=content[:12]):
                self.assertEqual(work_save.opens(name, content), expected)


class ResumedTurnTests(unittest.IsolatedAsyncioTestCase):
    """The person says to go on: another Work session, the same conversation."""

    async def resume(self, first: Outcome, folder: str, **changes: Any) -> Outcome:
        given: dict[str, Any] = dict(
            project=dict(first.world.project),
            script=[Turn("", (Call("t", "remove_file", '{"path": "x"}'),)), said()],
            earlier=first.world,
            stored=True,
            asked="Go on",
            folder=folder,
            judge=seen,
        )
        script = changes.pop("script", given.pop("script"))
        given.pop("script", None)
        return await run_turn("govern", script, **{**given, **changes})

    async def twice(self, first: dict[str, Any], **later: Any) -> tuple[Any, Any]:
        with tempfile.TemporaryDirectory() as folder:
            one = await stopped(folder=folder, **first)
            script = [Turn("", (edit(BUOY, 9),)), said()]
            two = await self.resume(
                one, folder, **{"script": script, "edits": [NEW_BUOY], **later}
            )
        return one, two

    async def test_after_each_end_the_changes_are_where_the_work_goes_on(
        self,
    ) -> None:
        ends: dict[str, dict[str, Any]] = {
            "cost": dict(stop="cost"),
            "judge": dict(stop="cost", cut=2),
            "steps": dict(stop="tool_calls"),
            "time": dict(stop="wall_clock"),
            "output": dict(stop="output_budget"),
        }
        for name, first in ends.items():
            for answer in ("allowed", "expired"):
                with self.subTest(end=name, answer=answer):
                    one, two = await self.twice(dict(first, answers=[answer, answer]))
                    kept: Any = told(two).get("kept_work")
                    if answer == "allowed":
                        self.assertIsNone(kept)
                        self.assertEqual(two.world.approvals, [])
                    else:
                        self.assertEqual(
                            [item["file"] for item in kept["files"]], [FERRY, BUOY]
                        )
                        self.assertEqual(
                            {item["state"] for item in kept["files"]},
                            {kept_work.IN_PLACE},
                        )
                        # Neither is made again, and each is asked for once.
                        self.assertEqual(len(two.world.approvals), 2)
                    self.assertEqual(two.world.project[FERRY], NEW_FERRY)
                    self.assertEqual(two.world.project[BUOY], NEW_BUOY)
                    state = " ".join(
                        str(message["content"]) for message in two.rounds[0]
                    )
                    self.assertIn("previous_turn_stopped_because", state)
                    self.assertNotIn("The change is kept", two.item.reponse)

    async def test_what_the_person_declined_is_said_and_not_put_back(self) -> None:
        one, two = await self.twice(
            dict(stop="cost", answers=["denied", "allowed"]),
        )
        (item,) = told(two)["kept_work"]["files"]
        self.assertEqual(item["file"], FERRY)
        self.assertEqual(item["state"], kept_work.ASIDE[kept_work.DECLINED])
        self.assertEqual(two.world.workspace[item["path"]], NEW_FERRY)
        self.assertEqual(two.world.workspace[FOLDER + "/" + FERRY], OLD_FERRY)
        self.assertEqual(two.world.approvals, [])
        self.assertEqual(two.world.project[FERRY], OLD_FERRY)

    async def test_a_file_changed_since_keeps_its_current_version(self) -> None:
        current = OLD_FERRY + b"\n# Checked in port.\n"
        one, two = await self.twice(
            dict(stop="cost", answers=["expired", "expired"]),
            project={FERRY: current, BUOY: OLD_BUOY},
        )
        first, second = told(two)["kept_work"]["files"]
        self.assertEqual(first["state"], kept_work.ASIDE["changed_since"])
        self.assertEqual(second["state"], kept_work.IN_PLACE)
        self.assertEqual(two.world.project, {FERRY: current, BUOY: NEW_BUOY})

    async def test_a_turn_that_only_answers_asks_for_nothing(self) -> None:
        one, two = await self.twice(
            dict(stop="cost", answers=["expired", "expired"]),
            script=[said("The ferry sails at nine.")],
        )
        self.assertEqual(two.world.approvals, [])
        self.assertEqual(two.calls(examiner.GRADE_SYS), [])
        self.assertIn("The change is kept", two.item.reponse)
        # And the turn after that one still finds them.
        with tempfile.TemporaryDirectory() as folder:
            three = await self.resume(
                two,
                folder,
                script=[Turn("", (edit(BUOY, 9),)), said()],
                edits=[NEW_BUOY],
            )
        self.assertEqual(three.world.project, {FERRY: NEW_FERRY, BUOY: NEW_BUOY})

    async def test_an_unfinished_file_is_said_as_such(self) -> None:
        one, two = await self.twice(
            dict(stop="cost", edits=[HALF, NEW_BUOY]),
            script=[Turn("", (edit(FERRY, 9),)), said()],
            edits=[NEW_FERRY],
        )
        (item,) = told(two)["kept_work"]["files"]
        self.assertEqual(item["state"], kept_work.UNFINISHED)
        self.assertEqual(two.world.project[FERRY], NEW_FERRY)

    async def test_an_unfinished_file_nobody_ended_is_never_proposed(self) -> None:
        one, two = await self.twice(
            dict(stop="cost", edits=[HALF, NEW_BUOY]),
            script=[Turn("", (edit(BUOY, 9),)), said()],
            edits=[NEW_BUOY + b"\n"],
            judge=lambda text: dict.fromkeys(("C1", "C2"), "proven"),
        )
        self.assertEqual(
            [approval["effects"]["path"] for approval in two.world.approvals], [BUOY]
        )
        self.assertIn("Not proposed: [ferry.py](", two.item.reponse)


class RealSession(sessions.SessionCase):
    """Turns on the real workspace, its worker and its carry."""

    async def ended(self, state: str = "stopped") -> None:
        """What process_work does when a turn that did not finish ends."""
        self.report = await work_save.save_turn_files(
            self.execution, self.workspace, self.tools, self.base, state
        )

    async def opened(self, session: str, space: str, earlier: Any) -> None:
        """A turn under this session starts."""
        self.generation += 1
        self.project.proposals.over()
        limits = dict(
            expanded_bytes=10**8,
            archive_entries=1000,
            text_tool_bytes=10**6,
            command_output_bytes=10**4,
        )
        value = dict(
            id=session,
            conversation_id="",
            workspace_id=space,
            lease=dict(generation=self.generation, holder_member_id="member"),
            effective_limits=limits,
            base_file_versions=self.base,
        )
        self.execution = code_mode.WorkExecution(self.project, value, str(uuid4()))
        self.workspace = self.execution.workspace()
        (self.root / self.workspace.key).mkdir(parents=True)
        self.tools = SimpleNamespace(
            workspace=self.workspace,
            execution=self.execution,
            deliverables=[],
            not_published=[],
            not_published_why={},
            emit=mock.AsyncMock(),
            proposed=[],
            approvals_unattended=self.chat,
            numbered_copies=self.chat,
            revises_delivered=self.chat,
            earlier_answers=self.answers,
            request_text="",
        )
        await self.execution.snapshot(self.workspace)
        await kept_work.begin(self.execution, self.workspace, self.tools, earlier)

    def lines(self) -> str:
        """What the answer says of the files, from the report."""
        return file_states.lines(self.report, self.tools, "o", "p", "en")

    async def closed(self) -> None:
        await self.workspace._docker([], self.workspace.carry_script(None), b"", 30)


class SessionTests(RealSession):
    async def test_another_session_starts_from_the_change(self) -> None:
        name = FOLDER_FILE = sessions.FOLDER + "/" + sessions.TABLE
        self.project.write(sessions.TABLE, sessions.FOUR)
        self.base = [
            dict(file_id="id-" + sessions.TABLE, version_id=sessions.TABLE + "@1")
        ]
        first = dict(session=str(uuid4()), workspace=str(uuid4()))
        await self.opened(first["session"], first["workspace"], [])
        await self.write(name, sessions.FIVE)
        self.project.answer = "expired"
        await self.ended()
        self.assertEqual(self.project.files[sessions.TABLE], [sessions.FOUR])
        await self.closed()
        # A session that was opened and never ran is passed over.
        unused = dict(session=str(uuid4()), workspace=str(uuid4()))
        await self.opened(str(uuid4()), str(uuid4()), [unused, first])
        self.assertEqual(self.copy(FOLDER_FILE), sessions.FIVE)
        self.project.answer = "allowed"
        await self.ended("done")
        self.assertEqual(
            self.project.files[sessions.TABLE], [sessions.FOUR, sessions.FIVE]
        )
        self.assertNotIn("kept", [key for key in self.report if self.report[key]])

    async def test_the_same_session_proposes_it_again(self) -> None:
        await self.first_turn()
        self.project.answer = "expired"
        async with self.turn():
            await self.write(sessions.TABLE, sessions.FIVE)
        self.project.answer = "allowed"
        async with self.turn():
            self.assertEqual(self.copy(sessions.TABLE), sessions.FIVE)
        self.assertEqual(
            self.project.files[sessions.TABLE], [sessions.FOUR, sessions.FIVE]
        )
        async with self.turn():
            self.assertEqual(kept_work.context(self.tools), {})
        self.assertEqual(len(self.project.approvals), 2)

    async def test_the_next_turn_starts_from_what_waits(self) -> None:
        """Whether the workspace of the first turn is still there or not."""
        for lost in (False, True):
            with self.subTest(workspace_lost=lost):
                self.setUp()
                name = sessions.FOLDER + "/" + sessions.TABLE
                self.project.write(sessions.TABLE, sessions.FOUR)
                self.base = [
                    dict(
                        file_id="id-" + sessions.TABLE,
                        version_id=sessions.TABLE + "@1",
                    )
                ]
                first = dict(session=str(uuid4()), workspace=str(uuid4()))
                await self.opened(first["session"], first["workspace"], [])
                await self.write(name, sessions.FIVE)
                self.project.answer = "waiting"
                await self.ended()
                await self.closed()
                earlier = [] if lost else [first]
                await self.opened(str(uuid4()), str(uuid4()), earlier)
                self.assertEqual(self.copy(name), sessions.FIVE)
                state = kept_work.context(self.tools)["kept_work"]
                (told,) = state["files"]
                self.assertEqual(told["state"], kept_work.ALREADY_WAITING)
                # Left as it is: the same bytes are not proposed again.
                await self.ended("done")
                self.assertEqual(len(self.project.proposals.items), 1)
                self.assertEqual(self.lines(), "")
                await self.closed()
                # Changed again: the new one takes the place of the first.
                await self.opened(str(uuid4()), str(uuid4()), earlier)
                await self.write(name, sessions.SIX)
                await self.ended("done")
                self.assertEqual(
                    [item["state"] for item in self.project.proposals.items],
                    ["replaced", "waiting"],
                )
                self.assertIn("Proposed: ", self.lines())
                self.assertEqual(self.project.files[sessions.TABLE], [sessions.FOUR])
                await self.closed()

    async def test_a_new_version_held_and_not_answered_is_kept(self) -> None:
        """A file published over a project file has no copy in the workspace."""
        self.project.write(sessions.TABLE, sessions.FOUR)
        self.project.answer = "expired"
        collector = examiner_turn.Collector()
        token = examiner_turn.current.set(collector)
        self.addCleanup(examiner_turn.current.reset, token)
        governs = examiner_turn.governing.set(
            SimpleNamespace(open_checks=lambda *_: [])
        )
        self.addCleanup(examiner_turn.governing.reset, governs)
        async with self.turn():
            examiner_turn.changed(
                sessions.TABLE, sessions.FIVE, "not_applied", "expired"
            )
        collector.changes.clear()
        self.project.answer = "allowed"
        async with self.turn():
            path = sessions.FOLDER + "/" + sessions.TABLE
            self.assertEqual(self.copy(path), sessions.FIVE)
        self.assertEqual(
            self.project.files[sessions.TABLE], [sessions.FOUR, sessions.FIVE]
        )

    async def test_what_an_exception_ended_is_kept(self) -> None:
        self.project.write(sessions.TABLE, sessions.FOUR)
        first = dict(session=str(uuid4()), workspace=str(uuid4()))
        await self.opened(first["session"], first["workspace"], [])
        await self.write(sessions.FOLDER + "/" + sessions.TABLE, sessions.FIVE)
        await self.write("crew.md", b"# Crew\n")
        await kept_work.rescue(
            self.execution, self.workspace, self.tools, self.base, {}
        )
        await self.closed()
        self.assertEqual(self.project.approvals, [])
        await self.opened(str(uuid4()), str(uuid4()), [first])
        self.assertEqual(
            [
                item["file"]
                for item in kept_work.context(self.tools)["kept_work"]["files"]
            ],
            [sessions.TABLE, "crew.md"],
        )
        await self.ended("done")
        self.assertEqual(
            self.project.files,
            {sessions.TABLE: [sessions.FOUR, sessions.FIVE], "crew.md": [b"# Crew\n"]},
        )

    async def test_an_approval_that_cannot_be_asked_keeps_the_change(self) -> None:
        await self.first_turn()
        await self.opened(sessions.SESSION, sessions.SPACE, [])
        await self.write(sessions.TABLE, sessions.FIVE)
        with mock.patch.object(
            waiting_changes, "propose", side_effect=OSError("connection lost")
        ):
            await self.ended()
        self.assertEqual(self.project.files[sessions.TABLE], [sessions.FOUR])
        self.assertIn("The change is kept", self.lines())

    async def test_a_manifest_a_command_wrote_is_only_data(self) -> None:
        entry = dict(
            name="a.md", path="../a.md", digest="0" * 64, base="", reason="", file_id=""
        )
        for changed in (
            entry,
            dict(entry, path="a.md", digest="$(x)" * 16),
            dict(entry, path=kept_work.AREA + "a.md"),
            dict(entry, path=3),
            "a",
        ):
            raw = json.dumps({"files": [changed]}).encode()
            self.assertEqual(kept_work._listed(raw), [])


class ChatSessionTests(RealSession):
    """Behind the chat: one session, overwrites approved on the person's behalf."""

    chat = True

    async def test_a_stopped_turn_updates_the_file(self) -> None:
        await self.first_turn()
        await self.opened(sessions.SESSION, sessions.SPACE, [])
        await self.write(sessions.TABLE, sessions.FIVE)
        await self.ended()
        self.assertEqual(
            self.project.files[sessions.TABLE], [sessions.FOUR, sessions.FIVE]
        )
        self.assertNotIn("Not saved", self.lines())

    async def test_a_version_that_broke_what_was_verified_stays_aside(self) -> None:
        await self.first_turn()
        governed = SimpleNamespace(
            breaks=lambda sha: sha == workspace_copies.digest(sessions.FIVE)
        )
        token = examiner_turn.governing.set(governed)
        self.addCleanup(examiner_turn.governing.reset, token)
        async with self.turn():
            await self.write(sessions.TABLE, sessions.FIVE)
        self.assertEqual(self.project.files[sessions.TABLE], [sessions.FOUR])
        self.assertIn("Not applied", self.lines())
        self.assertIn("The new version is kept aside", self.lines())
        # The next turn starts from the project's version, and is told.
        async with self.turn():
            self.assertEqual(self.copy(sessions.TABLE), sessions.FOUR)
            told = str(kept_work.context(self.tools))
            self.assertIn("start from this copy and correct it", told)
        self.assertEqual(self.project.files[sessions.TABLE], [sessions.FOUR])
        self.assertNotIn("Not applied", self.lines())
        # Asked for as it is once the person was told: it is applied.
        async with self.turn():
            await self.write(sessions.TABLE, sessions.FIVE)
        self.assertEqual(
            self.project.files[sessions.TABLE], [sessions.FOUR, sessions.FIVE]
        )


class CutAnswerTests(unittest.IsolatedAsyncioTestCase):
    """A judge that spends its whole room before its first word is asked
    otherwise, once."""

    async def test_the_second_attempt_runs_without_reasoning(self) -> None:
        outcome = await run_turn(
            "govern",
            [*BOTH, said()],
            project=dict(PROJECT),
            edits=[NEW_FERRY, NEW_BUOY],
            judge=seen,
            cut=1,
        )
        first, second = outcome.calls(examiner.GRADE_SYS)
        self.assertNotIn("reasoning_disabled", first)
        self.assertTrue(second["reasoning_disabled"])
        self.assertEqual(second["max_tokens"], examiner.WHOLE_TOKENS)
        self.assertIn("2 of 2 proven", outcome.item.reponse)
        (event,) = [e for e in outcome.events if e["event"] == "examiner"]
        self.assertEqual(event["retry_causes"], ["judge:output_limit"])
        self.assertEqual(event["retries_without_reasoning"], 1)
        self.assertEqual(event["failed_calls"], 0)
        # The attempt that failed was paid for, and is counted.
        self.assertGreaterEqual(Decimal(event["cost_eur"]), Decimal("0.004"))

    async def test_every_role_with_a_second_attempt(self) -> None:
        asked: list[dict[str, Any]] = []

        class Caller:
            async def complete(self, role: str, *_: Any, **given: Any) -> Any:
                asked.append(dict(given, role=role))
                if not given.get("whole"):
                    raise examiner.OutputCut("0.001")
                return examiner.Reply("{}")

        for role in ("exam", "audit", "judge", "look"):
            usage = examiner.Usage()
            answer = await examiner._ask(
                Caller(),
                usage,
                role,
                [],
                900,
                60,
                again=60,
            )
            self.assertEqual(answer, "{}")
            self.assertEqual(asked[-1]["max_tokens"], examiner.WHOLE_TOKENS)
            self.assertEqual(usage.cost_eur, Decimal("0.001"))

    async def test_another_failure_is_asked_as_it_was(self) -> None:
        asked: list[dict[str, Any]] = []

        class Caller:
            async def complete(self, role: str, *_: Any, **given: Any) -> Any:
                asked.append(given)
                raise TimeoutError

        usage = examiner.Usage()
        await examiner._ask(Caller(), usage, "judge", [], 900, 60, again=60)
        self.assertEqual([given["max_tokens"] for given in asked], [900, 900])
        self.assertNotIn("whole", asked[1])


class ConcludeTests(unittest.IsolatedAsyncioTestCase):
    """The writer is told once that a limit is near."""

    def setUp(self) -> None:
        enabled = {"ATLAS_PROJECT_MODE": "1", "ATLAS_STABLE": "0"}
        patched = mock.patch.dict(os.environ, enabled)
        patched.start()
        self.addCleanup(patched.stop)

    async def played(self, **limits: Any) -> tuple[list[int], CodeResult]:
        """A loop whose writer calls a tool at every round: the rounds that
        opened with the note, and the result."""
        noted: list[int] = []
        rounds = [0]

        class Writer:
            tools: list[dict[str, Any]] = []

            def estimate(self, messages: list[dict[str, Any]]) -> Reservation:
                return Reservation(10, Decimal("0.1"))

            async def complete(
                self, messages: list[dict[str, Any]], timeout: float
            ) -> Turn:
                rounds[0] += 1
                if "near its" in str(messages[-1]["content"]):
                    noted.append(rounds[0])
                call = Call(str(rounds[0]), "look", json.dumps({"n": rounds[0]}))
                return Turn("", (call,), Reservation(10, Decimal("0.04")))

        class Tools:
            def estimate(self, call: Call) -> Reservation:
                return Reservation(0, Decimal(0))

            async def execute(self, call: Call, timeout: float) -> dict[str, Any]:
                return {"seen": call.arguments}

        given = dict(
            profile="atlas-qwen",
            tokens=None,
            code_mode=True,
            tool_calls=60,
            wall_clock=600.0,
            cost=Decimal("0.8"),
            model_calls=60,
        )
        result = await run(
            Query(question="Count the buoys", lang="en"),
            Writer(),
            Tools(),
            "System",
            Limits(**{**given, **limits}),
        )
        assert isinstance(result, CodeResult)
        return noted, result

    async def test_before_the_cost_limit(self) -> None:
        noted, result = await self.played()
        self.assertEqual(result.reason, "cost")
        self.assertEqual(len(noted), 1)
        # As many rounds were left as the note said.
        self.assertEqual(result.model_calls - noted[0] + 1, turn_end.CONCLUDE_ROUNDS)

    async def test_before_the_step_limits(self) -> None:
        for limits in (dict(tool_calls=10), dict(model_calls=10)):
            with self.subTest(limits=limits):
                noted, result = await self.played(**limits)
                self.assertIn(result.reason, {"tool_calls", "model_calls"})
                self.assertEqual(noted, [7])

    def test_a_limit_that_is_far_says_nothing(self) -> None:
        meter: Callable[..., turn_end.Meter] = turn_end.Meter
        self.assertIsNone(turn_end.told([meter("time", 10, 100, 40)]))
        self.assertIsNone(turn_end.told([meter("time", 60, 100, 5)]))
        self.assertIsNone(turn_end.told([meter("cost", 60, 100, 0)]))
        self.assertIn(
            "near its time limit: about 2",
            turn_end.told([meter("time", 60, 100, 20), meter("step", 50, 100, 1)])
            or "",
        )


class StateTests(unittest.TestCase):
    def test_the_next_turn_is_told_the_last_test_run_and_the_plan(self) -> None:
        from services.orchestrator.code_verification import Verification

        verification = Verification()
        verification.observe(
            "run_command", {"command": "python -m unittest"}, {"exit_code": 1}
        )
        plan = [{"step": "Correct the count", "status": "in_progress"}]
        tools = SimpleNamespace(
            verification=verification,
            workspace=SimpleNamespace(metadata=lambda: {"plan": plan}),
        )
        run = examiner_govern.last_test_run(tools)
        assert run is not None
        self.assertEqual(run["status"], "failed")
        state = examiner_govern.state_of_work(
            {
                "stop_reason": "budget",
                "last_test_run": run,
                "plan": examiner_govern.plan_of(tools),
            }
        )
        self.assertIn('"command": "python -m unittest"', state)
        self.assertIn('"step": "Correct the count"', state)
        self.assertIsNone(examiner_govern.last_test_run(SimpleNamespace()))


if __name__ == "__main__":
    unittest.main()
