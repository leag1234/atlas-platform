"""A writer that repeats itself is relayed once, in the same turn, by a model of
another family (takeover.py). The requests, the files and the tools are invented;
the loop, the turn and the client of the models are the real ones."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
import json
import os
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock

from packages import privacy
from packages.limits import ProviderFailure, unusable_answer
from services.orchestrator.code_mode import code_profile
from services.orchestrator import (
    code_mode,
    examiner,
    examiner_turn,
    project_document_tools,
    takeover,
    work_pictures,
    work_progress,
)
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.code_tools import WorkTools
from services.orchestrator.loop import CodeResult, GatewayError, Limits
from services.orchestrator.loop import Turn as Round
from services.orchestrator.model import Configuration, GatewayModel
from services.orchestrator.work_progress import WorkProgress
from services.retrieval.project_identity import ProjectError
import test_examiner_changes as turns

ASKED = "Write the lighthouse visit sheet as a Word document from the opening hours."
FAILED = {"error": "script_error: SyntaxError: Unexpected identifier. Correct it."}
DELIVERED = {"deliverable": {"relative_path": "visit.docx"}}
MISTRAL, GLM, QWEN = "atlas-mistral", "atlas-glm", "atlas-qwen"
SERVED = {
    "ATLAS_PROJECT_MODE": "1",
    "ATLAS_STABLE": "0",
    "ATLAS_HIDDEN_PROFILES": "atlas-mistral,atlas-examiner",
    "ATLAS_DEFAULT_PROFILE": MISTRAL,
    "ATLAS_PROVIDER": "",
    "ATLAS_WRITER_TAKEOVERS": "",
    # These turns are written by atlas-glm; the default writer has its own test.
    "ATLAS_WORK_PROFILE": GLM,
    "ATLAS_PRIVACY_MINIMUM": "",
    "ATLAS_EXAMINER_PROFILE": "",
    "ATLAS_EXAMINER_SECOND_PROFILE": "",
}


def limits(**changes: Any) -> Limits:
    given: dict[str, Any] = dict(
        profile=GLM,
        tokens=None,
        code_mode=True,
        tool_calls=20,
        wall_clock=600,
        cost=Decimal("1"),
        model_calls=21,
    )
    return Limits(**{**given, **changes})


Step = tuple[str, dict[str, Any]] | str | Exception


def build(number: int) -> Step:
    """The build of the first writer, its script a little different each time."""
    return "build_office_file", {"path": "visit.docx", "script": f"var a {number}"}


def unusable(code: str = "incomplete_provider_answer") -> GatewayError:
    return GatewayError(
        "provider_error", 502, ProviderFailure(code, "length", 1).detail
    )


class Turn:
    """One Work turn: each profile answers with its own script, in order."""

    def __init__(self, scripts: dict[str, list[Step]], **changes: Any) -> None:
        self.scripts = {name: list(steps) for name, steps in scripts.items()}
        self.limits: Limits = changes.pop("limits", None) or limits()
        self.cost: str = changes.pop("cost", "0.01")
        self.examination: Any = changes.pop("examination", None)
        self.change: Callable[[ChatRequest], None] = changes.pop(
            "change", lambda request: None
        )
        self.relayed: bool = changes.pop("relayed", True)
        assert not changes
        self.payloads: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.events: list[dict[str, Any]] = []
        self.steps: list[dict[str, Any]] = []
        self.result: Any = None
        self.failure: GatewayError | None = None

    async def post(
        self, url: str, payload: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        self.payloads.append(json.loads(json.dumps(payload)))
        step = self.scripts[payload["profile"]].pop(0)
        if isinstance(step, Exception):
            raise step
        calls = (
            []
            if isinstance(step, str)
            else [
                {
                    "id": f"call{len(self.payloads)}",
                    "name": step[0],
                    "arguments": json.dumps(step[1]),
                }
            ]
        )
        return {
            "text": step if isinstance(step, str) else "",
            "calls": calls,
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            "cost_eur": self.cost,
            "provider_model": payload["profile"],
        }

    async def execute(self, call: Any, timeout: float) -> dict[str, Any]:
        arguments = json.loads(call.arguments)
        self.calls.append((call.name, arguments))
        if call.name == "build_office_file":
            self.tools.validation_failures[call.name] = FAILED["error"]
            return dict(FAILED)
        if call.name == "publish_document":
            self.tools.deliverables.append(dict(DELIVERED["deliverable"]))
            return dict(DELIVERED)
        return {"output": "Open from 10 to 16, closed in fog."}

    async def emit(self, kind: str, **data: Any) -> None:
        self.steps.append({"kind": kind, **data})

    async def run(self) -> Turn:
        workspace = SimpleNamespace(
            invoke=mock.AsyncMock(return_value={"entries": ["hours.csv"]})
        )
        self.tools = WorkTools(workspace, mock.MagicMock())  # type: ignore[arg-type]
        self.tools.execute = self.execute  # type: ignore[method-assign]
        self.tools.emit = self.emit  # type: ignore[method-assign]
        request = ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": ASKED}], "lang": "en"}
        )
        self.change(request)
        self.request = request
        self.model = code_mode.CodeModel(
            "http://gateway",
            Configuration(
                input_eur_per_mtok=Decimal(1),
                output_eur_per_mtok=Decimal(1),
                max_tokens=2048,
                gateway_reserves_quality=True,
            ),
        )
        code_mode.configure_work_model(self.model, request)
        self.model.work_cost = self.limits.cost
        self.model.work_tools = lambda: [
            {"type": "function", "function": {"name": name, "parameters": {}}}
            for name in ("build_office_file", "publish_document", "read_file")
        ]
        if self.relayed:
            self.tools.takeover = takeover.Takeover(
                request, self.model, self.tools, self.examination
            )
        with (
            mock.patch.object(GatewayModel, "post", self.post),
            mock.patch.object(
                takeover.log,
                "warning",
                lambda text, *rest: self.events.append(json.loads(text)),
            ),
        ):
            try:
                self.result = await code_mode.execute_turn(
                    request, self.model, self.tools, self.limits, {"root": "/workspace"}
                )
            except GatewayError as error:
                self.failure = error
            if self.relayed:
                state = getattr(self.result, "state", "")
                self.tools.takeover.ended(
                    "completed" if state == "done" else "failed", False
                )
        return self

    def writers(self) -> list[str]:
        return [str(payload["profile"]) for payload in self.payloads]

    def opening(self, profile: str) -> list[dict[str, Any]]:
        """The messages of the first call a profile got."""
        found = next(p for p in self.payloads if p["profile"] == profile)
        messages: list[dict[str, Any]] = found["messages"]
        return messages

    def told(self, profile: str) -> tuple[str, dict[str, Any]]:
        """What the next writer was told: the note, and what it holds."""
        note, _, state = str(self.opening(profile)[-1]["content"]).partition("\n\n")
        return note, json.loads(state)


class Served(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, SERVED))


READ: Step = ("read_file", {"path": "hours.csv"})
PUBLISH: Step = ("publish_document", {"path": "visit.docx", "content": "# Visit"})
# The same failure of the same tool, then twice a call it had already sent.
STUCK = [READ, build(1), build(2), build(3), build(1), build(2)]


class RelayTests(Served):
    async def test_a_tool_that_keeps_failing_then_another_way(self) -> None:
        turn = await Turn({MISTRAL: STUCK, GLM: [PUBLISH, "Here is the sheet."]}).run()
        self.assertEqual(turn.writers(), [MISTRAL] * 6 + [GLM] * 2)
        self.assertEqual((turn.result.state, turn.result.reason), ("done", ""))
        self.assertEqual(turn.result.text, "Here is the sheet.")
        self.assertEqual(len(turn.tools.deliverables), 1)
        # The abandoned way is no open failure of the turn that delivered.
        self.assertEqual(
            code_mode.open_failures(
                turn.tools.validation_failures, turn.tools.deliverables
            ),
            {},
        )
        # Both writers are in the turn's cost and in its counts.
        self.assertEqual(turn.result.cost, Decimal("0.08"))
        self.assertEqual(turn.model.spent, Decimal("0.08"))
        self.assertEqual(turn.result.model_calls, 8)
        self.assertEqual(turn.result.tool_calls, 7)
        self.assertEqual(turn.result.limit_stop, {})

    async def test_what_the_second_writer_receives(self) -> None:
        turn = await Turn({MISTRAL: STUCK, GLM: [PUBLISH, "Done."]}).run()
        messages = turn.opening(GLM)
        # The person's request, and none of the first conversation: no call
        # and no result to go on from.
        self.assertIn(ASKED, json.dumps(messages))
        self.assertEqual({m["role"] for m in messages}, {"system", "user"})
        self.assertFalse(any(m.get("tool_calls") for m in messages))
        self.assertEqual(messages[:-1], turn.opening(MISTRAL))
        note, state = turn.told(GLM)
        self.assertIn("build_office_file kept failing the same way", note)
        self.assertIn("another way", note)
        self.assertIn("Do not begin with build_office_file", note)
        read, failed = state["tried"]
        self.assertEqual((read["tool"], read["times"]), ("read_file", 1))
        self.assertIn("closed in fog", read["result"])
        # Five failures with one outcome are one entry, with the exact error.
        self.assertEqual((failed["tool"], failed["times"]), ("build_office_file", 5))
        self.assertIn(FAILED["error"], failed["error"])
        self.assertIn("var a 2", failed["last_arguments"])
        self.assertNotIn("repeated_failure", failed["error"])
        self.assertEqual(state["workspace"], ["hours.csv"])
        self.assertEqual(state["delivered"], [])

    async def test_the_same_call_again_and_again(self) -> None:
        turn = await Turn({MISTRAL: [READ] * 4, GLM: [PUBLISH, "Done."]}).run()
        self.assertEqual(turn.result.state, "done")
        note, state = turn.told(GLM)
        self.assertIn("the same read_file call", note)
        (read,) = state["tried"]
        self.assertEqual(read["times"], 3)
        self.assertEqual(turn.events[0]["reason"], "loop_detected")
        self.assertEqual(turn.events[0]["error"], "")

    async def test_the_same_plan_again_and_again(self) -> None:
        plan: Step = ("update_plan", {"items": []})
        turn = await Turn({MISTRAL: [plan] * 6, GLM: ["Done."]}).run()
        self.assertEqual(turn.result.text, "Done.")
        self.assertEqual(turn.events[0]["tool"], "update_plan")

    async def test_the_second_repeats_itself_too(self) -> None:
        turn = await Turn({MISTRAL: STUCK, GLM: STUCK[1:]}).run()
        self.assertEqual(turn.writers(), [MISTRAL] * 6 + [GLM] * 5)
        self.assertEqual(
            (turn.result.state, turn.result.reason),
            ("stopped", "repeated_tool_failure"),
        )
        self.assertEqual(turn.result.limit_stop["kind"], "repeated_tool_failure")
        self.assertEqual(
            code_mode.work_failure_category(turn.result.reason, tool_failure=False),
            "repeated_failure",
        )
        (taken, ended) = turn.events
        self.assertTrue(taken["taken"])
        self.assertFalse(ended["delivered"])

    async def test_a_turn_started_again_is_not_relayed_twice(self) -> None:
        def taken(request: ChatRequest) -> None:
            request.__dict__[takeover.TAKEN_KEY] = True

        turn = await Turn({MISTRAL: STUCK}, change=taken).run()
        self.assertEqual(turn.result.reason, "repeated_tool_failure")
        self.assertEqual(turn.events[0]["why"], "already_taken")

    async def test_the_events(self) -> None:
        turn = await Turn({MISTRAL: STUCK, GLM: [PUBLISH, "Done."]}).run()
        taken, ended = turn.events
        self.assertLessEqual(taken.pop("seconds_left"), 600)
        self.assertEqual(
            taken,
            {
                "event": "writer_takeover",
                "taken": True,
                "from_profile": MISTRAL,
                "to_profile": GLM,
                "reason": "repeated_tool_failure",
                "tool": "build_office_file",
                "error": "script_error",
                "cost_left_eur": "0.94",
                "steps_left": 14,
            },
        )
        self.assertGreaterEqual(ended.pop("seconds"), 0)
        self.assertEqual(
            ended,
            {
                "event": "writer_takeover_ended",
                "from_profile": MISTRAL,
                "to_profile": GLM,
                "reason": "repeated_tool_failure",
                "tool": "build_office_file",
                "delivered": True,
                "terminal": "completed",
                "files": 1,
                "turn_cost_eur": "0.08",
            },
        )

    async def test_without_a_relay_the_turn_ends_as_before(self) -> None:
        turn = await Turn({MISTRAL: STUCK}, relayed=False).run()
        self.assertEqual(turn.result.reason, "repeated_tool_failure")


class RefusedTests(Served):
    async def refused(self, why: str, **changes: Any) -> Turn:
        turn = await Turn({MISTRAL: STUCK, GLM: STUCK, QWEN: STUCK}, **changes).run()
        self.assertEqual(len(set(turn.writers())), 1)
        self.assertEqual(
            (turn.result.state, turn.result.reason),
            ("stopped", "repeated_tool_failure"),
        )
        (event,) = turn.events
        self.assertEqual((event["taken"], event["why"]), (False, why))
        self.assertEqual([s for s in turn.steps if s["kind"] == "tool"], [])
        return turn

    async def test_no_cost_left(self) -> None:
        await self.refused(
            "not_affordable", limits=limits(cost=Decimal("0.19")), cost="0.03"
        )

    async def test_no_time_left(self) -> None:
        await self.refused("not_affordable", limits=limits(wall_clock=15))

    async def test_no_step_left(self) -> None:
        await self.refused("not_affordable", limits=limits(tool_calls=7))

    async def test_owned_servers_only(self) -> None:
        token = privacy.elevate("strict")
        self.addCleanup(privacy.reset, token)
        await self.refused("privacy_level")

    async def test_a_profile_the_api_client_names(self) -> None:
        def named(request: ChatRequest) -> None:
            request._profile_named = True

        await self.refused("profile_named", change=named)

    async def test_a_profile_the_person_chose(self) -> None:
        def chosen(request: ChatRequest) -> None:
            request.model = QWEN

        await self.refused("profile_named", change=chosen)

    async def test_the_profile_of_the_projects_is_nobodys_choice(self) -> None:
        """The project's page and its scheduled runs ask for their own profile;
        behind the chat, the same one was chosen by the person."""

        def asked(request: ChatRequest) -> None:
            request.model = GLM

        turn = await Turn({GLM: STUCK, MISTRAL: [PUBLISH, "Done."]}, change=asked).run()
        self.assertEqual(turn.result.state, "done")
        self.assertEqual(turn.events[0]["to_profile"], MISTRAL)

        def chosen(request: ChatRequest) -> None:
            request.model = GLM
            request.__dict__["approvals_unattended"] = True

        await self.refused("profile_named", change=chosen)

    async def test_the_default_writer_of_the_projects_is_relayed(self) -> None:
        def asked(request: ChatRequest) -> None:
            request.model = QWEN

        with mock.patch.dict(os.environ, {"ATLAS_WORK_PROFILE": ""}):
            self.assertEqual(code_profile(), QWEN)
            finished = [PUBLISH, "Done."]
            scripts = {QWEN: STUCK, GLM: finished, MISTRAL: finished}
            turn = await Turn(scripts, change=asked).run()
        self.assertEqual(turn.result.state, "done")
        self.assertEqual(turn.events[0]["from_profile"], QWEN)
        self.assertIn(turn.events[0]["to_profile"], (GLM, MISTRAL))

    async def test_nobody_configured(self) -> None:
        with mock.patch.dict(os.environ, {"ATLAS_WRITER_TAKEOVERS": "off"}):
            await self.refused("no_other_profile")

    async def test_one_model_behind_every_profile(self) -> None:
        single = {
            "ATLAS_PROVIDER": "scaleway",
            "ATLAS_HIDDEN_PROFILES": "",
            "ATLAS_DEFAULT_PROFILE": "",
        }
        with mock.patch.dict(os.environ, single):
            self.assertIsNone(takeover.successor("atlas-qwen"))


class UnusableTests(Served):
    async def test_answers_cut_without_content(self) -> None:
        turn = await Turn({MISTRAL: [READ, unusable()], GLM: [PUBLISH, "Done."]}).run()
        self.assertEqual(turn.result.state, "done")
        note, state = turn.told(GLM)
        self.assertIn("could not be used (incomplete_provider_answer)", note)
        self.assertIn("closed in fog", state["tried"][0]["result"])
        # A failed call keeps its reservation, in the loop and in the client.
        self.assertEqual(turn.result.cost, Decimal("0.13"))
        self.assertEqual(turn.model.spent, turn.result.cost)

    async def test_tool_arguments_that_are_no_json(self) -> None:
        turn = await Turn(
            {MISTRAL: [unusable("invalid_tool_arguments")], GLM: ["Done."]}
        ).run()
        self.assertEqual(turn.result.text, "Done.")
        self.assertEqual(turn.events[0]["reason"], "invalid_tool_arguments")

    async def test_the_second_gives_nothing_usable_either(self) -> None:
        turn = await Turn({MISTRAL: [unusable()], GLM: [unusable()]}).run()
        assert turn.failure is not None
        self.assertEqual(turn.failure.code, "provider_error")
        self.assertEqual(turn.writers(), [MISTRAL, GLM])

    async def test_an_outage_or_a_limit_keeps_its_own_path(self) -> None:
        for error in (
            GatewayError("provider_error", 502, ProviderFailure("x", None, 1).detail),
            GatewayError("provider_quota", 402, "The account has no credit left."),
        ):
            turn = await Turn({MISTRAL: [error]}).run()
            self.assertIs(turn.failure, error)
            self.assertEqual(turn.events, [])

    def test_the_code_of_a_failure(self) -> None:
        for code, expected in (
            ("empty_content_after_retry", "empty_content_after_retry"),
            ("malformed_tool_call", "malformed_tool_call"),
            ("provider_error", ""),
        ):
            detail = ProviderFailure(code, "stop", 1).detail
            self.assertEqual(unusable_answer(detail), expected)
        self.assertEqual(unusable_answer("Conversation: 9 tokens, limit 8"), "")


class SuccessorTests(Served):
    def test_another_family_and_none_of_the_readers(self) -> None:
        for writer in (MISTRAL, GLM, QWEN):
            readers = examiner_turn.independent_profiles(writer)
            taken = takeover.successor(writer, readers)
            families = [takeover.family_of(name) for name in (writer, taken, *readers)]
            self.assertEqual(len(set(families)), 4, (writer, taken, readers))

    def test_the_readers_when_the_writer_changes(self) -> None:
        def after(judge: str, second: str, writers: tuple[str, str]) -> Any:
            caller = SimpleNamespace(
                writer=writers[0], judge_profile=judge, second_profile=second
            )
            examination = SimpleNamespace(caller=caller, available=True)
            takeover.keep_independent(examination, writers)
            self.assertEqual(caller.writer, writers[1])
            return caller.judge_profile, caller.second_profile, examination.available

        pair = (MISTRAL, GLM)
        self.assertEqual(
            after("atlas-deepseek", QWEN, pair), ("atlas-deepseek", QWEN, True)
        )
        self.assertEqual(
            after("atlas-deepseek", GLM, pair),
            ("atlas-deepseek", "atlas-deepseek", True),
        )
        self.assertEqual(after(GLM, QWEN, pair), (QWEN, QWEN, True))
        # Nobody independent of both writers: no judgement, never a partial one.
        self.assertEqual(after(GLM, GLM, pair), (None, None, False))


class ShownTests(Served):
    async def test_the_person_sees_that_another_way_is_tried(self) -> None:
        turn = await Turn({MISTRAL: STUCK, GLM: [PUBLISH, "Done."]}).run()
        steps = [(s["tool"], s["status"]) for s in turn.steps if s["kind"] == "tool"]
        self.assertEqual(
            steps,
            [(takeover.STATUS_TOOL, "running"), (takeover.STATUS_TOOL, "completed")],
        )
        shown = set()
        for language in work_progress.LABELS:
            event = {"type": "tool", "tool": takeover.STATUS_TOOL, "status": "running"}
            step = WorkProgress(language, lambda: True).step(event)
            assert step is not None
            shown.add(step[1])
        self.assertEqual(len(shown), 5)
        self.assertIn("Trying another way…", shown)


class BriefingTests(unittest.TestCase):
    def test_results_are_bounded_the_latest_first(self) -> None:
        trace: list[dict[str, object]] = []
        for number in [*range(1, 10)] * 2:
            path = json.dumps({"path": f"log{number}.txt"})
            output = {"output": f"{number}" * 9000}
            trace.append({"tool": "read_file", "arguments": path, "output": output})
        entries = takeover.attempts(trace)
        self.assertEqual([entry["times"] for entry in entries], [2] * 9)
        self.assertLess(len(json.dumps(entries)), takeover.RESULTS_CHARS + 3000)
        self.assertEqual(entries[0]["result"], "(not repeated here)")
        self.assertIn("999", str(entries[-1]["result"]))


class ProjectTurnTests(Served):
    """The whole Work turn, its files saved and examined, the examiner governing."""

    def setUp(self) -> None:
        super().setUp()
        listed = {
            "ATLAS_WRITER_TAKEOVERS": f"{GLM},{MISTRAL},{QWEN}",
            # The writer is the projects' own profile, not the default one.
            "ATLAS_DEFAULT_PROFILE": "",
        }
        self.enterContext(mock.patch.dict(os.environ, listed))
        self.events: list[dict[str, Any]] = []
        self.enterContext(
            mock.patch.object(
                takeover.log,
                "warning",
                lambda text, *rest: self.events.append(json.loads(text)),
            )
        )

    async def turn(
        self, script: list[Any], edits: list[bytes] | None = None
    ) -> turns.Outcome:
        return await turns.run_turn(
            "govern",
            script,
            project={turns.SETTINGS: turns.OLD},
            edits=edits or [turns.RIGHT] * 4,
            stored=True,
        )

    @staticmethod
    def wrong(count: int) -> list[bytes]:
        """As many versions, each different and none as it was asked."""
        return [turns.WRONG + b"# %d\n" % number for number in range(count)]

    # The first writer changes the file, corrects it once and gains nothing.
    WASTED = [Round("", (turns.EDIT,)), turns.said()] * 2

    async def test_a_correction_that_gains_nothing_then_another_writer(self) -> None:
        outcome = await self.turn(
            [*self.WASTED, Round("", (turns.EDIT,)), turns.said()],
            [*self.wrong(2), turns.RIGHT],
        )
        self.assertEqual(outcome.world.posted, [(turns.SETTINGS, turns.RIGHT)])
        self.assertIn("2 of 2 proven", outcome.item.reponse)
        taken, ended = self.events
        self.assertEqual((taken["reason"], taken["tool"]), (takeover.UNREPAIRED, ""))
        self.assertEqual((taken["from_profile"], taken["to_profile"]), (GLM, QWEN))
        self.assertTrue(ended["delivered"])
        # It has the failed check, what was expected and what was observed.
        note = str(outcome.rounds[4][-1]["content"])
        for part in ("gained nothing", turns.RAISED, "Seen for C1", "edit_file"):
            self.assertIn(part, note)
        (stored,) = outcome.stored
        self.assertEqual((stored["state"], stored["repair_stop"]), ("proven", ""))

    async def test_the_best_version_is_kept_when_nobody_corrects_it(self) -> None:
        edit = Round("", (turns.EDIT,))
        for script in ([edit, turns.said()], [edit] * 4):
            self.events.clear()
            outcome = await self.turn([*self.WASTED, *script], self.wrong(4))
            ((name, content),) = outcome.world.posted
            self.assertEqual(name, turns.SETTINGS)
            self.assertTrue(content.startswith(turns.WRONG))
            self.assertEqual(outcome.item.state, "done")
            # The work had ended before the relay: nothing says it stopped.
            self.assertNotIn("stopped before its end", outcome.item.reponse)
            self.assertEqual(outcome.stored[0]["stop_reason"], "")
            self.assertEqual(len(self.events), 2)

    async def test_one_relay_in_all(self) -> None:
        stuck = [Round("", (turns.EDIT,))] * 4
        outcome = await self.turn([*stuck, *self.WASTED], self.wrong(4))
        self.assertEqual(len([e for e in self.events if e.get("taken")]), 1)
        self.assertEqual(outcome.stored[0]["repair_stop"], "no_critical_check_gained")

    async def test_the_result_of_the_second_writer_is_examined(self) -> None:
        stuck = [Round("", (turns.NEW_NOTE,))] * 4
        outcome = await self.turn([*stuck, Round("", (turns.EDIT,)), turns.said()])
        self.assertEqual(
            (outcome.item.state, outcome.world.terminal), ("done", "completed")
        )
        taken, ended = self.events
        self.assertEqual((taken["from_profile"], taken["to_profile"]), (GLM, QWEN))
        self.assertTrue(ended["delivered"])
        # The second reader was of the family that took over: the judge alone
        # reads the result, and the exam reaches the second writer as well.
        readers = {p["profile"] for p in outcome.calls(examiner.GRADE_SYS)}
        self.assertEqual(readers, {"atlas-deepseek"})
        self.assertIn(turns.RAISED, json.dumps(outcome.rounds[4]))
        self.assertIn("2 of 2 proven", outcome.item.reponse)

    async def test_both_repeat_themselves_and_the_work_is_kept(self) -> None:
        stuck = [Round("", (turns.NEW_NOTE,))] * 4
        outcome = await self.turn([Round("", (turns.EDIT,)), *stuck, *stuck])
        self.assertEqual(outcome.world.posted, [(turns.SETTINGS, turns.RIGHT)])
        self.assertIn("The work stopped before its end", outcome.item.reponse)
        self.assertEqual(len(self.events), 2)
        self.assertEqual(outcome.stored[0]["stop_reason"], "repeated_failure")


class UnknownInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_refusal_says_what_exists(self) -> None:
        session = {
            "base_file_versions": [{"file_id": "f-1", "version_id": "v-1"}],
        }
        execution = SimpleNamespace(session=session, request_id="turn")
        made = {
            "relative_path": "tides.csv",
            "id": "f-2",
            "file_version_id": "v-2",
            "turn_id": "turn",
        }
        asked = {
            "file_id": "11111111-1111-4111-8111-111111111111",
            "version": "22222222-2222-4222-8222-222222222222",
        }
        with self.assertRaises(ProjectError) as refused:
            await project_document_tools.resolve(execution, asked, [made])
        body = refused.exception.body
        self.assertEqual((body["error"], body["status"]), ("not_found", 404))
        for part in (
            asked["file_id"],
            asked["version"],
            "file_id f-1, version v-1",
            "tides.csv: file_id f-2, version v-2",
        ):
            self.assertIn(part, str(body["message"]))


class MessageTests(unittest.IsolatedAsyncioTestCase):
    """Refusals that made a writer repeat itself."""

    def test_a_long_description_of_a_picture_is_cut_at_a_word(self) -> None:
        long = "a red lantern on the quay, " * 60
        items = [{"label": "Quay", "description": long}]
        found = work_pictures.arguments_of(json.dumps({"items": items, "style": long}))
        self.assertTrue(long.startswith(found.items[0].description))
        self.assertGreater(len(found.items[0].description), 580)
        self.assertLessEqual(len(found.items[0].description), 600)
        self.assertLessEqual(len(found.style), 300)
        with self.assertRaises(ValueError):
            work_pictures.arguments_of(json.dumps({"items": items, "layout": "strip"}))

    async def test_a_source_file_needs_no_publication(self) -> None:
        call = json.dumps({"path": "tide.py", "sources": []})
        for saved in ("1", "0"):
            with (
                mock.patch.dict(os.environ, {"ATLAS_WORK_SAVE": saved}),
                self.assertRaises(ValueError) as refused,
            ):
                await project_document_tools.execute(
                    mock.MagicMock(file_versions=None), "publish_document", call, 10
                )
            said = str(refused.exception)
            self.assertTrue(said.startswith("unsupported_format"))
            self.assertEqual("when the turn ends" in said, saved == "1")


class StoppedReasonTests(Served):
    def test_the_stops_that_are_relayed(self) -> None:
        """A limit of the turn is never a reason to change its writer."""
        for reason in ("cost", "wall_clock", "tool_calls", "model_calls", "tokens"):
            self.assertNotIn(reason, takeover.REPEATS | {takeover.NO_ANSWER})

    async def test_the_same_plan_is_named_as_what_it_is(self) -> None:
        plan: Step = ("update_plan", {"items": []})
        turn = await Turn({MISTRAL: [plan] * 6}, relayed=False).run()
        self.assertEqual(turn.result.reason, "loop_detected")

    def test_a_stop_without_a_name_is_logged_with_its_code(self) -> None:
        with self.assertLogs("services.orchestrator.code_mode", "WARNING") as logs:
            found = code_mode.work_failure_category("new_stop", tool_failure=False)
        self.assertEqual(found, "other")
        self.assertIn("new_stop", logs.output[0])

    async def test_a_limit_ends_the_turn(self) -> None:
        relay = takeover.Takeover(SimpleNamespace(model=MISTRAL), None, None)
        stopped = CodeResult(state="stopped", reason="cost")
        work = mock.AsyncMock(return_value=stopped)
        self.assertIs(await relay.run(limits(), work), stopped)
        work.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
