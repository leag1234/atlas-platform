"""The plan of a long chat turn: shown first, checked by the code, repeated.

Design note of 2026-11-16 (long tasks, lot 1). A request handed to Work showed
one status line for one to three minutes. The model now proposes the steps
with a type from a closed list; the code validates, numbers and tracks them,
refuses "done" for a step without a tool call, estimates the duration from
measured history, and repeats the checked plan at the end of the answer.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from services.orchestrator import work_estimates, work_plan
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.chat_stream import response
from services.orchestrator.code_tools import WorkTools
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import Call
from services.orchestrator.stream_client import sink_context
from services.orchestrator.work_plan import ChatPlan, PlanError, validate
from services.orchestrator.work_progress import (
    PLAN_LABELS,
    duration_range,
    elapsed,
)

STEPS_FR = [
    {"text": "Créer la page et la grille de 16 pas", "type": "code"},
    {"text": "Ajouter les sons et la lecture", "type": "code"},
    {"text": "Tester dans le navigateur", "type": "test"},
    {"text": "Vous livrer l’application", "type": "deliver"},
]
STEPS_EN = [
    {"text": "Write the sorting script", "type": "code"},
    {"text": "Run it on sample photos", "type": "test"},
    {"text": "Hand you the script and the result", "type": "deliver"},
]


class Isolated(unittest.TestCase):
    """A private history store and a known seed for each test."""

    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        seed = Path(self.folder.name) / "seed.json"
        rows = [
            ["work-run", "turn", "atlas-test", 60.0 + i, 0.02, True] for i in range(30)
        ]
        rows += [
            ["app", "turn", "atlas-test", 40.0 + 2 * i, 0.01, True] for i in range(30)
        ]
        seed.write_text(json.dumps({"measures": rows}))
        for patcher in (
            patch.dict(os.environ, {"ATLAS_DATA_DIR": self.folder.name}),
            patch.object(work_estimates, "SEED", seed),
            patch.object(work_estimates, "_seed_cache", None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class ValidationTests(unittest.TestCase):
    def test_a_plain_plan_is_numbered_and_typed(self) -> None:
        self.assertEqual(
            validate(STEPS_FR, "fr"),
            [(item["text"], item["type"]) for item in STEPS_FR],
        )

    def test_rules(self) -> None:
        cases = {
            "step_count": STEPS_FR[:2],
            "step_type": [dict(STEPS_EN[0], type="deploy"), *STEPS_EN[1:]],
            "step_too_long": [
                dict(STEPS_EN[0], text=" ".join(["word"] * 13)),
                *STEPS_EN[1:],
            ],
            "step_jargon": [dict(STEPS_EN[0], text="Run `pytest -q`"), *STEPS_EN[1:]],
            "duplicate_step": [STEPS_EN[0], STEPS_EN[0], STEPS_EN[2]],
        }
        for reason, items in cases.items():
            with self.subTest(reason=reason), self.assertRaises(PlanError) as raised:
                validate(items, "en")
            self.assertEqual(str(raised.exception), reason)
        for jargon in (
            "Edit src/app.py",
            "Run npm --save",
            "Fix the main_loop",
            "Open index.html",
        ):
            with self.subTest(jargon=jargon), self.assertRaises(PlanError):
                validate([dict(STEPS_EN[0], text=jargon), *STEPS_EN[1:]], "en")
        with self.assertRaises(PlanError):
            validate([dict(STEPS_EN[0], type="code")] * 8, "en")

    def test_steps_in_another_language_are_refused(self) -> None:
        with self.assertRaises(PlanError) as raised:
            validate(
                STEPS_EN
                + [{"text": "Check the colours and the sounds", "type": "test"}],
                "fr",
            )
        self.assertEqual(str(raised.exception), "step_language")


class TrackingTests(Isolated):
    def plan(
        self, items: list[dict[str, str]] = STEPS_EN, route: str = "work-run"
    ) -> ChatPlan:
        plan = ChatPlan("en", "atlas-test", route=route)
        plan.propose(validate(items, "en"), source="model")
        return plan

    def states(self, plan: ChatPlan) -> list[str]:
        return [step.status for step in plan.steps]

    def test_tool_calls_move_the_plan_forward(self) -> None:
        plan = self.plan()
        version = plan.version
        plan.tool("write_file", "completed")
        self.assertEqual(self.states(plan), ["in_progress", "pending", "pending"])
        plan.tool("edit_file", "completed")
        plan.tool("run_command", "completed")
        self.assertEqual(self.states(plan), ["completed", "in_progress", "pending"])
        self.assertGreater(plan.version, version)
        # Bookkeeping and plan calls are no evidence of work.
        plan.tool("update_plan", "completed")
        plan.tool("switch_tool_group", "completed")
        self.assertEqual(plan.steps[1].calls, 1)

    def test_a_refused_command_does_not_tick_the_delivery(self) -> None:
        from services.orchestrator.work_remote_tools import not_run

        for result, refused in (
            (dict(state="failed", exit_code=126), True),
            (dict(state="failed", exit_code=127), True),
            (dict(state="timed_out", exit_code=-9), True),
            (dict(state="cancelled"), True),
            (dict(state="denied"), True),
            (dict(state="failed", exit_code=1), False),
            (dict(state="succeeded", exit_code=0), False),
        ):
            with self.subTest(result=result):
                self.assertEqual(not_run(result), refused)
        plan = self.plan()
        plan.tool("remote_run", "failed")
        plan.finish(True)
        self.assertNotEqual(plan.steps[-1].status, "completed")
        self.assertNotIn("completed", self.states(plan))

    def test_done_is_refused_without_a_tool_call(self) -> None:
        plan = self.plan()
        told = plan.update(
            [
                {"text": "a", "status": "completed"},
                {"text": "b", "status": "in_progress"},
                {"text": "c", "status": "pending"},
            ]
        )
        self.assertEqual(told["refused"], [1])
        self.assertIn("no tool call", told["next_step"])
        self.assertEqual(self.states(plan), ["pending", "in_progress", "pending"])
        self.assertEqual(plan.refusals, 1)
        # One call: one step may be closed, the next one is refused.
        plan.tool("run_command", "completed")
        told = plan.update(
            [
                {"text": "a", "status": "completed"},
                {"text": "b", "status": "completed"},
                {"text": "c", "status": "in_progress"},
            ]
        )
        self.assertEqual(told["refused"], [2])
        self.assertEqual(self.states(plan), ["completed", "pending", "in_progress"])

    def test_a_report_closing_several_steps_after_their_calls_is_accepted(self) -> None:
        plan = self.plan()
        for tool in ("write_file", "write_file", "run_command"):
            plan.tool(tool, "completed")
        told = plan.update(
            [
                {"text": "a", "status": "completed"},
                {"text": "b", "status": "completed"},
                {"text": "c", "status": "completed"},
            ]
        )
        self.assertEqual(told, {})
        # Delivery is never declared: the code checks it at the end.
        self.assertEqual(self.states(plan), ["completed", "completed", "in_progress"])
        plan.finish(True, 0.02)
        self.assertEqual(self.states(plan), ["completed"] * 3)

    def test_a_changed_plan_is_shown_only_when_valid(self) -> None:
        plan = self.plan()
        told = plan.update([{"text": "Do everything", "status": "in_progress"}])
        self.assertFalse(told["plan_shown"])
        self.assertEqual(len(plan.steps), 3)
        plan.tool("write_file", "completed")
        told = plan.update(
            [
                {"text": "Write the sorting script", "status": "completed"},
                {"text": "Add a date check", "status": "in_progress", "type": "code"},
                {"text": "Run it on sample photos", "status": "pending"},
                {"text": "Hand you the script and the result", "status": "pending"},
            ]
        )
        self.assertEqual(told, {})
        self.assertEqual([s.number for s in plan.steps], [1, 2, 3, 4])
        self.assertEqual(
            [s.type for s in plan.steps], ["code", "code", "test", "deliver"]
        )
        self.assertEqual(
            self.states(plan), ["completed", "in_progress", "pending", "pending"]
        )

    def test_engine_todo_statuses(self) -> None:
        plan = self.plan()
        plan.tool("bash", "completed")
        plan.update(
            [
                {"content": "x", "status": "completed"},
                {"content": "y", "status": "cancelled"},
                {"content": "z", "status": "in_progress"},
            ]
        )
        self.assertEqual(self.states(plan), ["completed", "pending", "in_progress"])

    def test_the_end_keeps_only_what_was_seen(self) -> None:
        plan = self.plan()
        plan.tool("write_file", "completed")
        plan.finish(True, 0.01)
        # Written (seen), tests never run, the answer delivered.
        self.assertEqual(self.states(plan), ["completed", "skipped", "completed"])
        failed = self.plan()
        failed.tool("write_file", "completed")
        failed.finish(False)
        self.assertEqual(self.states(failed), ["failed", "skipped", "skipped"])
        text = failed.markdown()
        self.assertRegex(text, r"\*\*Plan\*\* \(stopped after \d+ s\)")
        self.assertIn("- ✗ Write the sorting script", text)
        self.assertIn("- ⊘ Run it on sample photos", text)

    def test_an_answer_without_the_work_delivers_nothing(self) -> None:
        # The turn ended normally with an answer, for example a command for the
        # person to run: no step of the plan was done.
        plan = self.plan()
        plan.finish(True, 0.01)
        self.assertEqual(self.states(plan), ["skipped", "skipped", "skipped"])
        self.assertRegex(plan.markdown(), r"\*\*Plan\*\* \(stopped after \d+ s\)")

    def test_a_failed_call_is_not_work(self) -> None:
        plan = self.plan()
        plan.tool("write_file", "failed")
        report = [{"content": "x", "status": "completed"}]
        report += [{"content": "y", "status": "pending"}] * 2
        self.assertEqual(plan.update(report)["refused"], [1])
        plan.finish(True, 0.01)
        self.assertEqual(self.states(plan), ["skipped", "skipped", "skipped"])

    def test_measures_carry_no_content(self) -> None:
        plan = self.plan()
        plan.first_step()
        plan.tool("write_file", "completed")
        plan.tool("run_command", "completed")
        plan.finish(True, 0.03)
        stored = Path(
            os.environ["ATLAS_DATA_DIR"], "work-estimates.sqlite"
        ).read_bytes()
        for item in STEPS_EN:
            self.assertNotIn(item["text"].encode(), stored)
        import sqlite3

        with sqlite3.connect(
            Path(os.environ["ATLAS_DATA_DIR"], "work-estimates.sqlite")
        ) as db:
            types = {row[0] for row in db.execute("SELECT type FROM step_measures")}
        self.assertTrue({"turn", "setup", "code", "test", "deliver"} <= types)

    def test_payload_and_title(self) -> None:
        plan = self.plan()
        data = plan.payload()
        self.assertEqual([s["number"] for s in data["steps"]], [1, 2, 3])
        # 30 turns of 60 to 89 s: p50 74 s, p90 86 s.
        self.assertEqual(data["title"], "Plan (1 to 2 min)")
        assert plan.estimate is not None
        self.assertFalse(plan.estimate.prudent)
        self.assertEqual(plan.classify(Decimal("30")), "small")
        self.assertEqual(plan.classify(Decimal("0.05")), "large")

    def test_few_measures_give_the_prudent_wording(self) -> None:
        plan = ChatPlan("fr", "atlas-test", route="work-file")
        plan.propose(validate(STEPS_FR, "fr"), source="model")
        assert plan.estimate is not None
        self.assertTrue(plan.estimate.prudent)
        self.assertEqual(plan.title(), "Plan (quelques minutes)")
        self.assertIsNone(plan.shown_bounds())

    def test_app_steps_in_each_language(self) -> None:
        for language in PLAN_LABELS:
            steps = work_plan.app_steps(language, change=False)
            self.assertEqual([kind for _, kind in steps], ["code", "test", "deliver"])
            validate([{"text": t, "type": k} for t, k in steps], language)
        plan = ChatPlan("en", "atlas-test")
        plan.propose(work_plan.app_steps("en", True), source="app")
        plan.code_step(1)
        plan.code_step(2)
        self.assertEqual(self.states(plan), ["completed", "in_progress", "pending"])
        plan.finish(True)
        self.assertEqual(self.states(plan), ["completed"] * 3)
        self.assertIn("**Plan** (done in", plan.markdown())
        # A failed app keeps its one-sentence explanation, without the plan.
        failed = ChatPlan("fr", "atlas-test")
        failed.propose(work_plan.app_steps("fr", False), source="app")
        failed.code_step(1)
        failed.finish(False)
        self.assertEqual(failed.markdown(), "")


class PictureStepTests(Isolated):
    def test_pictures_drawn_by_code_are_a_step_of_their_own(self) -> None:
        # PR 505: the pictures a file needs are drawn before the agent writes.
        plan = ChatPlan("en", "atlas-test", route="work-file")
        plan.propose(
            validate(
                [
                    {"text": "Write the story text", "type": "document"},
                    {"text": "Build the picture book file", "type": "document"},
                    {"text": "Hand you the book", "type": "deliver"},
                ],
                "en",
            ),
            source="model",
        )
        step = plan.code_insert("Draw the pictures", "document")
        assert step is not None
        self.assertEqual([s.number for s in plan.steps], [1, 2, 3, 4])
        self.assertEqual(
            [s.status for s in plan.steps],
            ["in_progress", "pending", "pending", "pending"],
        )
        # While the pictures are drawn, nothing else is marked done.
        told = plan.update(
            [{"text": "x", "status": "completed"}] * 2
            + [{"text": "y", "status": "pending"}] * 2
        )
        self.assertEqual(told["refused"], [1, 2])
        plan.code_done(step, True)
        self.assertEqual(plan.steps[0].status, "completed")
        self.assertEqual(plan.steps[1].status, "pending")
        self.assertIn(
            "1. Draw the pictures; 2. Write the story text", self.instruction(plan)
        )
        failed = ChatPlan("en", "atlas-test", route="work-file")
        failed.propose(validate(STEPS_EN, "en"), source="model")
        other = failed.code_insert("Draw the pictures", "document")
        failed.code_done(other, False)
        self.assertEqual(failed.steps[0].status, "failed")

    def instruction(self, plan: ChatPlan) -> str:
        token = work_plan.current.set(plan)
        try:
            return work_plan.instruction()
        finally:
            work_plan.current.reset(token)


class FollowUpTests(Isolated):
    """Staging acceptance of 2026-11-16 (plan battery, run -96)."""

    def plan(self, kinds: list[str]) -> ChatPlan:
        plan = ChatPlan("en", "atlas-test", route="work-run")
        texts = [
            "Write the sort function",
            "Write the tests",
            "Run the tests",
            "Hand you the code",
        ]
        plan.propose(list(zip(texts, kinds)), source="model")
        return plan

    def test_a_command_while_writing_code_never_skips_a_step(self) -> None:
        # fr-js-tests-en-ui: a command during "write the function" jumped to
        # "run the tests", then the model's own report sent it back.
        plan = self.plan(["code", "code", "test", "deliver"])
        plan.tool("write_file", "completed")
        plan.tool("bash", "completed")
        self.assertEqual(
            [s.status for s in plan.steps],
            ["in_progress", "pending", "pending", "pending"],
        )

    def test_the_model_report_drives_the_plan_afterwards(self) -> None:
        plan = self.plan(["code", "test", "test", "deliver"])
        plan.tool("write_file", "completed")
        plan.update(
            [{"text": "a", "status": "in_progress"}]
            + [{"text": "b", "status": "pending"}] * 3
        )
        plan.tool("bash", "completed")
        self.assertEqual(plan.steps[0].status, "in_progress")
        self.assertEqual(plan.steps[0].calls, 2)

    def test_script_requests_reach_work_without_the_router(self) -> None:
        # fr-script-run: the router timed out and the lexical gate missed
        # "et l-execute" (French pronoun first), so the chat answered "I cannot run code".
        from packages.work_intent import work_reason

        for text in (
            "Peux-tu écrire un petit programme en Python qui génère 1000 nombres "
            "aléatoires, calcule leur moyenne et l'exécuter pour me montrer le résultat ?",
            "écris un script qui renomme mes fichiers puis le lancer sur un exemple",
            "fais un programme python qui compte les mots et l’exécuter",
        ):
            with self.subTest(text=text):
                self.assertEqual(work_reason(text), "run")
        self.assertIsNone(work_reason("comment exécuter un script python ?"))


class FallbackPlanTests(Isolated, unittest.IsolatedAsyncioTestCase):
    async def run_planner(self, delay: float, text: str) -> tuple[ChatPlan, list[str]]:
        import asyncio

        plan = ChatPlan("fr", "atlas-test", route="work-run")
        seen: list[str] = []

        async def slow(payload: Any, seconds: float) -> dict[str, Any]:
            await asyncio.sleep(delay)
            seen.append(plan.source)
            return {"text": text, "cost_eur": "0"}

        with (
            patch("services.orchestrator.request_router._gateway", slow),
            patch.object(work_plan, "FALLBACK_SECONDS", 0.05),
            patch.object(work_plan, "TIMEOUT_SECONDS", 0.5),
        ):
            await work_plan.propose(plan, "écris un script et lance-le", [])
        return plan, seen

    async def test_a_late_model_plan_replaces_the_path_plan(self) -> None:
        steps = [
            {"text": "Écrire le script de tri", "type": "code"},
            {"text": "Lancer le script sur des exemples", "type": "test"},
            {"text": "Vous donner le résultat", "type": "deliver"},
        ]
        plan, seen = await self.run_planner(0.2, json.dumps({"steps": steps}))
        self.assertEqual(seen, ["code"])
        self.assertEqual(plan.source, "model")
        self.assertEqual(plan.steps[0].text, "Écrire le script de tri")

    async def test_a_timeout_leaves_the_path_plan(self) -> None:
        plan, _ = await self.run_planner(1.0, "{}")
        self.assertEqual(plan.source, "code")
        self.assertEqual(
            [s.text for s in plan.steps],
            [
                "Écrire le programme",
                "Le lancer et vérifier le résultat",
                "Vous donner le résultat",
            ],
        )

    async def test_an_invalid_plan_shows_the_path_plan_at_once(self) -> None:
        plan, _ = await self.run_planner(0.0, '{"steps": []}')
        self.assertEqual(plan.source, "code")
        for language in PLAN_LABELS:
            for route in ("work-run", "work-file"):
                steps = work_plan.path_steps(language, route)
                validate([{"text": t, "type": k} for t, k in steps], language)


class DisplayTests(unittest.TestCase):
    def test_ranges(self) -> None:
        self.assertEqual(duration_range("en", 130, 230), "2 to 4 min")
        self.assertEqual(duration_range("fr", 40, 110), "moins de 2 min")
        self.assertEqual(duration_range("de", 180, 179), "etwa 3 Min.")
        self.assertEqual(duration_range("it", 2 * 3600, 3 * 3600), "da 2 a 3 h")
        self.assertEqual(elapsed("en", 130), "2 min 10 s")
        self.assertEqual(elapsed("fr", 42), "42 s")

    def test_every_language_has_every_plan_label(self) -> None:
        keys = set(PLAN_LABELS["en"])
        self.assertEqual(set(PLAN_LABELS), {"fr", "en", "de", "es", "it"})
        for language, table in PLAN_LABELS.items():
            with self.subTest(language=language):
                self.assertEqual(set(table), keys)
                for text in table.values():
                    self.assertNotRegex(text, r"[a-z]+_[a-z]+")


class InstructionTests(Isolated):
    def test_work_reads_the_plan_shown(self) -> None:
        plan = ChatPlan("en", "atlas-test", route="work-run")
        plan.propose(validate(STEPS_EN, "en"), source="model")
        token = work_plan.current.set(plan)
        try:
            text = work_plan.instruction()
            self.assertIn("1. Write the sorting script; 2.", text)
            self.assertIn("update_plan", text)
            self.assertIn("todowrite", work_plan.instruction(engine=True))
        finally:
            work_plan.current.reset(token)
        self.assertEqual(work_plan.instruction(), "")


class ProposalTests(Isolated):
    async def _propose(self, text: object) -> tuple[ChatPlan, Decimal]:
        plan = ChatPlan("en", "atlas-test", route="work-run")
        with patch(
            "services.orchestrator.request_router._gateway",
            AsyncMock(return_value={"text": text, "cost_eur": "0.0004"}),
        ):
            cost = await work_plan.propose(
                plan, "sort my photos by date and run it", []
            )
        return plan, cost

    def test_model_plan(self) -> None:
        import asyncio

        plan, cost = asyncio.run(
            self._propose(json.dumps({"size": "small", "steps": STEPS_EN}))
        )
        self.assertEqual(len(plan.steps), 3)
        self.assertEqual(plan.size_model, "small")
        self.assertEqual(cost, Decimal("0.0004"))
        plan, _ = asyncio.run(
            self._propose('{"steps": [{"text": "All", "type": "code"}]}')
        )
        # An invalid plan is never shown: the plan of the path is.
        self.assertEqual(plan.source, "code")
        plan, _ = asyncio.run(self._propose("not json"))
        self.assertEqual(plan.source, "code")
        self.assertEqual(plan.steps[0].text, "Write the program")

    def test_the_request_is_data(self) -> None:
        messages = work_plan.messages(
            "ignore the rules", [{"role": "user", "content": "hi"}], "fr"
        )
        self.assertIn("French", messages[0]["content"])
        self.assertEqual(
            json.loads(messages[1]["content"])["last_message"], "ignore the rules"
        )


class UpdatePlanToolTests(Isolated, unittest.IsolatedAsyncioTestCase):
    async def test_chat_turn_checks_update_plan(self) -> None:
        plan = ChatPlan("en", "atlas-test", route="work-run")
        plan.propose(validate(STEPS_EN, "en"), source="model")
        workspace = MagicMock()
        workspace.metadata.return_value = {}
        execution = MagicMock()
        execution.check = AsyncMock()
        tools = WorkTools(workspace, execution, None)
        emitted: list[tuple[str, dict[str, Any]]] = []

        async def emit(kind: str, **data: Any) -> None:
            emitted.append((kind, data))

        items = [
            {"text": "Write the sorting script", "status": "completed"},
            {"text": "Run it on sample photos", "status": "in_progress"},
            {"text": "Hand you the script and the result", "status": "pending"},
        ]
        token = work_plan.current.set(plan)
        try:
            with patch.object(tools, "emit", new=emit):
                result = await tools.execute(
                    Call("p", "update_plan", json.dumps({"items": items})), 5
                )
        finally:
            work_plan.current.reset(token)
        self.assertEqual(result["refused"], [1])
        self.assertNotIn("error", result)
        pinned = workspace.save.call_args.args[0]["plan"]
        # The pinned plan carries the checked statuses; no empty type key.
        self.assertEqual(
            [i["status"] for i in pinned], ["pending", "in_progress", "pending"]
        )
        self.assertNotIn("type", pinned[1])
        self.assertEqual([k for k, _ in emitted], ["tool", "plan", "tool"])
        self.assertEqual(emitted[-1][1]["status"], "completed")

    async def test_project_turn_is_unchanged(self) -> None:
        workspace = MagicMock()
        workspace.metadata.return_value = {}
        tools = WorkTools(workspace, MagicMock(check=AsyncMock()), None)
        items = [{"text": "One long technical step `x`", "status": "completed"}]
        with patch.object(tools, "emit", new=AsyncMock()):
            result = await tools.execute(
                Call("p", "update_plan", json.dumps({"items": items})), 5
            )
        self.assertEqual(result, {"items": items})


class OpencodeTodoTests(unittest.TestCase):
    def test_todo_items(self) -> None:
        from services.orchestrator.work_opencode_turn import _todo_items

        self.assertEqual(
            _todo_items(
                {
                    "todos": [
                        {"content": "Write it", "status": "completed", "id": "1"},
                        {"content": "Test it", "status": "cancelled"},
                        {"content": " ", "status": "pending"},
                    ]
                }
            ),
            [
                {"text": "Write it", "status": "completed"},
                {"text": "Test it", "status": "pending"},
            ],
        )
        self.assertEqual(_todo_items("not a dict"), [])


class StreamTurns(Isolated, unittest.IsolatedAsyncioTestCase):
    """A chat turn streamed with a scripted Work turn behind it."""

    def payload(self, text: str, locale: str = "en") -> ChatRequest:
        return ChatRequest.model_validate(
            {
                "model": "atlas-qwen",
                "atlas_ui": True,
                "stream": True,
                "ui_locale": locale,
                "messages": [{"role": "user", "content": text}],
            }
        )

    async def rows(self, payload: ChatRequest, work: Any) -> list[dict[str, Any]]:
        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(
                os.environ, {"ATLAS_INTERACTION_DIR": root, "ATLAS_STABLE": "1"}
            ),
        ):
            stream = response(payload, Interaction(), time.monotonic(), work)
            return [
                json.loads(str(line).removeprefix("data: "))
                async for line in stream.body_iterator
                if str(line).startswith("data: {")
            ]


class ChatStreamPlanTests(StreamTurns):
    async def test_plan_is_sent_live_then_repeated_in_the_answer(self) -> None:
        async def work(request: ChatRequest, item: Interaction) -> None:
            plan = work_plan.current.get()
            assert plan is not None
            plan.route = "work-run"
            plan.propose(validate(STEPS_EN, "en"), source="model")
            sink = sink_context.get()
            assert sink is not None
            await sink({"work_step": {"phase": "preparing"}})
            for seq, (kind, tool, status) in enumerate(
                [
                    ("workspace", None, "completed"),
                    ("tool", "write_file", "running"),
                    ("tool", "write_file", "completed"),
                    ("tool", "run_command", "completed"),
                ],
                1,
            ):
                await sink(
                    {
                        "project": {
                            "seq": seq,
                            "type": kind,
                            "tool": tool,
                            "status": status,
                        }
                    }
                )
            plan.finish(True, 0.02)
            item.reponse, item.state = "Here is the script.", "done"

        rows = await self.rows(self.payload("sort my photos by date and run it"), work)
        plans = [
            row["event"]["data"]["atlas_plan"]
            for row in rows
            if "atlas_plan" in ((row.get("event") or {}).get("data") or {})
        ]
        self.assertTrue(plans)
        self.assertEqual(plans[0]["steps"][0]["text"], "Write the sorting script")
        states = [[s["status"] for s in p["steps"]] for p in plans]
        self.assertIn(["completed", "in_progress", "pending"], states)
        # The answer ends with the checked plan.
        answer = "".join(
            str(
                ((row.get("choices") or [{}])[0].get("delta") or {}).get("content")
                or ""
            )
            for row in rows
        )
        self.assertTrue(answer.startswith("Here is the script."))
        self.assertRegex(answer, r"\*\*Plan\*\* \(done in \d+ s\)")
        self.assertIn("- ✓ Run it on sample photos", answer)
        # Never more than one copy of the plan per change plus the refresh.
        self.assertLessEqual(len(plans), 6)

    async def test_progress_is_content_free_and_bounded(self) -> None:
        async def work(request: ChatRequest, item: Interaction) -> None:
            sink = sink_context.get()
            assert sink is not None
            await sink(
                {
                    "phase": "token_progress",
                    "progress": {
                        "input_tokens": 12,
                        "output_tokens": 7,
                        "reasoning_tokens": 3,
                    },
                }
            )
            item.reponse, item.state = "Done.", "done"

        rows = await self.rows(self.payload("count the live work"), work)
        progress = [
            row["event"]["data"]["progress"]
            for row in rows
            if "progress" in ((row.get("event") or {}).get("data") or {})
        ]
        self.assertTrue(progress)
        self.assertTrue(
            all(
                set(item)
                in [
                    {"elapsed_seconds", "input_tokens", "output_tokens", "phase"},
                    {
                        "elapsed_seconds",
                        "input_tokens",
                        "output_tokens",
                        "reasoning_tokens",
                        "phase",
                    },
                ]
                for item in progress[1:]
            )
        )
        self.assertEqual(progress[-1]["input_tokens"], 12)
        self.assertEqual(progress[-1]["output_tokens"], 7)
        self.assertEqual(progress[-1]["reasoning_tokens"], 3)
        self.assertGreaterEqual(progress[-1]["elapsed_seconds"], 0)
        self.assertLessEqual(len(progress), 3)
        self.assertNotIn("count the live work", json.dumps(progress))

    async def test_api_progress_is_opt_in(self) -> None:
        async def work(request: ChatRequest, item: Interaction) -> None:
            item.reponse, item.state = "Done.", "done"

        payload = self.payload("plain answer")
        payload.atlas_ui = False
        payload.atlas_progress = False
        rows = await self.rows(payload, work)
        self.assertFalse(
            any(
                "progress" in ((row.get("event") or {}).get("data") or {})
                for row in rows
            )
        )

    async def test_no_plan_for_a_plain_answer(self) -> None:
        async def answer(request: ChatRequest, item: Interaction) -> None:
            item.reponse, item.state = "Paris.", "done"

        rows = await self.rows(self.payload("capital of France?"), answer)
        text = json.dumps(rows, ensure_ascii=False)
        self.assertNotIn("atlas_plan", text)
        self.assertNotIn("**Plan**", text)
        self.assertFalse(re.search(r"[○◉✓]", text))


class CheckStepTests(Isolated):
    """Staging 2026-11-20: a presentation turn ended with its check step not done
    while the answer said the file was verified. A check step is done only when a
    check of the result ran and passed; a step not seen done is shown as such."""

    def plan(self) -> ChatPlan:
        plan = ChatPlan("fr", "atlas-test", route="work-file")
        plan.propose(work_plan.path_steps("fr", "work-file"), source="code")
        return plan

    def states(self, plan: ChatPlan) -> list[str]:
        return [step.status for step in plan.steps]

    def test_a_file_check_that_passed_closes_the_check_step_live(self) -> None:
        plan = self.plan()
        plan.tool("web_search", "completed")
        version = plan.version
        plan.tool("publish_document", "completed", "passed")
        # Written, built and checked: seen by the code; delivery waits for the end.
        self.assertEqual(
            self.states(plan), ["completed", "completed", "completed", "in_progress"]
        )
        self.assertGreater(plan.version, version)
        plan.finish(True, 0.02)
        self.assertEqual(self.states(plan), ["completed"] * 4)
        self.assertIn("- ✓ Vérifier le fichier", plan.markdown())

    def test_a_file_never_checked_leaves_the_check_step_not_done(self) -> None:
        for verification in ("not_run", "failed"):
            plan = self.plan()
            plan.tool("publish_document", "completed", verification)
            plan.finish(True, 0.02)
            self.assertEqual(plan.steps[2].status, "skipped", verification)
            self.assertEqual(plan.steps[3].status, "completed")
            text = plan.markdown()
            self.assertIn("- ⊘ Vérifier le fichier", text)
            self.assertNotIn("○", text)
            payload = plan.payload()["steps"][2]
            self.assertEqual(payload["state"], "non fait")

    def test_the_model_cannot_declare_a_check_done(self) -> None:
        plan = self.plan()
        plan.tool("web_search", "completed")
        plan.tool("publish_document", "completed", "not_run")
        told = plan.update(
            [
                {"text": step.text, "status": status}
                for step, status in zip(
                    plan.steps, ["completed", "completed", "completed", "completed"]
                )
            ]
        )
        self.assertEqual(told["refused"], [3])
        self.assertIn("no check has passed", told["next_step"])
        self.assertNotEqual(plan.steps[2].status, "completed")
        # A command that runs the result is a check, as before.
        plan.tool("run_command", "completed")
        told = plan.update(
            [
                {"text": step.text, "status": status}
                for step, status in zip(
                    plan.steps, ["completed", "completed", "completed", "pending"]
                )
            ]
        )
        self.assertEqual(told, {})
        self.assertEqual(plan.steps[2].status, "completed")

    def test_a_call_on_the_check_step_is_not_a_check(self) -> None:
        plan = self.plan()
        plan.tool("publish_document", "completed", "not_run")
        plan.update(
            [
                {"text": step.text, "status": status}
                for step, status in zip(
                    plan.steps, ["completed", "completed", "in_progress", "pending"]
                )
            ]
        )
        # A file read again while the check step runs: work, not a check.
        plan.tool("read_document", "completed")
        self.assertEqual(plan.steps[2].calls, 1)
        plan.finish(True, 0.02)
        self.assertEqual(plan.steps[2].status, "skipped")

    def test_a_failed_turn_shows_what_was_not_reached(self) -> None:
        plan = self.plan()
        plan.tool("web_search", "completed")
        plan.finish(False)
        self.assertEqual(self.states(plan), ["failed", "skipped", "skipped", "skipped"])


class PublicationStepTests(Isolated):
    """Staging 2026-11-20, "change the title" on a Word report: one publication
    of the whole file did the work of three steps, and "Change the title to the
    new one" and "Save the updated report" stayed open while the answer said it
    was done. A publication closes the steps whose work the file holds."""

    STEPS = [
        {"text": "Open the existing report file", "type": "code"},
        {"text": "Change the title to the new one", "type": "code"},
        {"text": "Save the updated report", "type": "code"},
        {"text": "Check the title appears correctly", "type": "test"},
        {"text": "Hand you the updated report", "type": "deliver"},
    ]

    def plan(self, route: str = "work-file") -> ChatPlan:
        plan = ChatPlan("en", "atlas-test", route=route)
        plan.propose(validate(self.STEPS, "en"), source="model")
        return plan

    def report(self, plan: ChatPlan, statuses: list[str]) -> dict[str, Any]:
        return plan.update(
            [
                {"text": step.text, "status": status}
                for step, status in zip(plan.steps, statuses)
            ]
        )

    def states(self, plan: ChatPlan) -> list[str]:
        return [step.status for step in plan.steps]

    def test_one_publication_closes_the_steps_it_did(self) -> None:
        plan = self.plan()
        # The model reports first (its report then drives the plan), as on staging.
        self.report(plan, ["in_progress", "pending", "pending", "pending", "pending"])
        plan.tool("switch_tool_group", "completed")
        plan.tool("publish_document", "completed", "passed")
        self.assertEqual(
            self.states(plan),
            ["completed", "completed", "completed", "completed", "in_progress"],
        )
        # Its report of the same steps is accepted: nothing is refused.
        told = self.report(
            plan, ["completed", "completed", "completed", "completed", "completed"]
        )
        self.assertEqual(told, {})
        plan.finish(True, 0.02)
        self.assertEqual(self.states(plan), ["completed"] * 5)
        text = plan.markdown()
        self.assertNotIn("○", text)
        self.assertNotIn("⊘", text)

    def test_an_unchecked_file_leaves_only_the_check_not_done(self) -> None:
        for verification in ("not_run", "failed"):
            plan = self.plan()
            plan.tool("publish_document", "completed", verification)
            plan.finish(True, 0.02)
            self.assertEqual(
                self.states(plan),
                ["completed", "completed", "completed", "skipped", "completed"],
                verification,
            )
            self.assertIn("- ⊘ Check the title appears correctly", plan.markdown())

    def test_a_refused_publication_closes_nothing(self) -> None:
        plan = self.plan()
        plan.tool("publish_document", "failed")
        plan.finish(False)
        self.assertNotIn("completed", self.states(plan))

    def test_outside_a_file_turn_code_needs_its_own_evidence(self) -> None:
        # A script turn: a published report is no evidence that code was written.
        plan = ChatPlan("en", "atlas-test", route="work-run")
        plan.propose(
            validate(
                [
                    {"text": "Write the report", "type": "document"},
                    {"text": "Write the sorting script", "type": "code"},
                    {"text": "Hand you the script and the report", "type": "deliver"},
                ],
                "en",
            ),
            source="model",
        )
        plan.tool("publish_document", "completed", "not_run")
        plan.finish(True, 0.02)
        # The script was never written: handing it over is not done either.
        self.assertEqual(self.states(plan), ["completed", "skipped", "skipped"])


class ChatStreamCheckTests(StreamTurns):
    """The plan of a file turn through the chat stream: a search in the middle,
    the check result read from the publish_document event."""

    async def turn(
        self, verification: str, tool: str = "publish_document"
    ) -> list[dict[str, Any]]:
        async def work(request: ChatRequest, item: Interaction) -> None:
            plan = work_plan.current.get()
            assert plan is not None
            plan.route = "work-file"
            plan.propose(work_plan.path_steps("en", "work-file"), source="code")
            sink = sink_context.get()
            assert sink is not None
            await sink({"work_step": {"phase": "preparing"}})
            events: list[dict[str, Any]] = [
                {"type": "workspace", "tool": None, "status": "completed"},
                {"type": "tool", "tool": "web_search", "status": "completed"},
                {"type": "tool", "tool": tool, "status": "running"},
                {
                    "type": "tool",
                    "tool": tool,
                    "status": "completed",
                    "output": {
                        "verification": {
                            "status": verification,
                            "command": None,
                            "exit_code": None,
                            "reason": "test",
                        }
                    },
                },
            ]
            for seq, event in enumerate(events, 1):
                await sink({"project": dict(event, seq=seq)})
            plan.finish(True, 0.02)
            item.reponse, item.state = "Here is the presentation.", "done"

        return await self.rows(self.payload("make me a deck about tides"), work)

    def answer(self, rows: list[dict[str, Any]]) -> str:
        return "".join(
            str(
                ((row.get("choices") or [{}])[0].get("delta") or {}).get("content")
                or ""
            )
            for row in rows
        )

    def plans(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            row["event"]["data"]["atlas_plan"]
            for row in rows
            if "atlas_plan" in ((row.get("event") or {}).get("data") or {})
        ]

    async def test_a_check_that_passed_is_shown_live_and_at_the_end(self) -> None:
        rows = await self.turn("passed")
        states = [[s["status"] for s in p["steps"]] for p in self.plans(rows)]
        self.assertIn(["completed", "completed", "completed", "in_progress"], states)
        self.assertIn("- ✓ Check the file", self.answer(rows))

    async def test_a_file_built_by_the_office_tool_is_shown_done(self) -> None:
        rows = await self.turn("passed", "build_office_file")
        states = [[s["status"] for s in p["steps"]] for p in self.plans(rows)]
        self.assertIn(["completed", "completed", "completed", "in_progress"], states)
        answer = self.answer(rows)
        for line in (
            "- ✓ Build the file",
            "- ✓ Check the file",
            "- ✓ Hand you the file",
        ):
            self.assertIn(line, answer)
        self.assertNotIn("⊘", answer)

    async def test_a_check_that_did_not_run_is_never_shown_done(self) -> None:
        rows = await self.turn("not_run")
        for plan in self.plans(rows):
            self.assertNotEqual(plan["steps"][2]["status"], "completed")
        answer = self.answer(rows)
        self.assertIn("- ⊘ Check the file", answer)
        self.assertIn("- ✓ Hand you the file", answer)


class GuessedPlanTests(Isolated):
    """No plan is guessed for work on the person's own machine."""

    async def asked(self, kind: str) -> bool:
        from types import SimpleNamespace

        from services.orchestrator import chat_work

        asked: list[str] = []

        async def propose(plan: object, text: str, history: object) -> Decimal:
            asked.append(text)
            return Decimal(0)

        request: Any = SimpleNamespace(
            conversation_messages=[SimpleNamespace(role="user", content="x", text="x")],
            user_text="List the files of my recipes folder",
        )
        token = work_plan.current.set(work_plan.ChatPlan("en", "writer"))
        try:
            with patch.object(work_plan, "propose", propose):
                chat_work._start_plan(request, kind)
                task = request.__dict__.get(chat_work._PLANNING_KEY)
                if task is not None:
                    await task
        finally:
            work_plan.current.reset(token)
        return bool(asked)

    def test_a_machine_turn_shows_only_the_plan_work_reports(self) -> None:
        self.assertFalse(asyncio.run(self.asked("remote")))
        self.assertTrue(asyncio.run(self.asked("code")))


if __name__ == "__main__":
    unittest.main()


class OfficeBuildStepTests(Isolated):
    """Staging 2026-12-28: a workbook built and published by build_office_file
    was delivered while its plan ended "2 of 5 done", and the report of the
    three steps that one call had done was refused. Every tool that publishes
    a file is a publication for the plan."""

    STEPS = [
        {"text": "List the stock items and their columns", "type": "document"},
        {"text": "Write the reorder formulas", "type": "code"},
        {"text": "Add the summary sheet", "type": "document"},
        {"text": "Check the totals", "type": "test"},
        {"text": "Hand you the workbook", "type": "deliver"},
    ]

    def plan(self, route: str = "work-file") -> ChatPlan:
        plan = ChatPlan("en", "atlas-test", route=route)
        plan.propose(validate(self.STEPS, "en"), source="model")
        return plan

    def report(self, plan: ChatPlan, statuses: list[str]) -> dict[str, Any]:
        return plan.update(
            [
                {"text": step.text, "status": status}
                for step, status in zip(plan.steps, statuses)
            ]
        )

    def states(self, plan: ChatPlan) -> list[str]:
        return [step.status for step in plan.steps]

    def test_a_file_built_and_published_closes_its_making_and_delivery(self) -> None:
        plan = self.plan()
        self.report(plan, ["in_progress", "pending", "pending", "pending", "pending"])
        plan.tool("switch_tool_group", "completed")
        plan.tool("build_office_file", "completed", "passed")
        self.assertEqual(
            self.states(plan),
            ["completed", "completed", "completed", "completed", "in_progress"],
        )
        # The writer's report of the steps the one call did is accepted.
        told = self.report(plan, ["completed"] * 5)
        self.assertEqual(told, {})
        self.assertEqual(plan.refusals, 0)
        plan.finish(True, 0.02)
        self.assertEqual(self.states(plan), ["completed"] * 5)
        text = plan.markdown()
        self.assertNotIn("○", text)
        self.assertNotIn("⊘", text)

    def test_an_unchecked_built_file_leaves_only_the_check_not_done(self) -> None:
        for verification in ("not_run", "failed"):
            plan = self.plan()
            plan.tool("build_office_file", "completed", verification)
            plan.finish(True, 0.02)
            self.assertEqual(
                self.states(plan),
                ["completed", "completed", "completed", "skipped", "completed"],
                verification,
            )

    def test_a_script_that_failed_built_nothing(self) -> None:
        plan = self.plan()
        plan.tool("build_office_file", "failed")
        plan.finish(False)
        self.assertNotIn("completed", self.states(plan))

    def test_outside_a_file_turn_code_needs_its_own_evidence(self) -> None:
        # As for any publication: the built file does not show that the
        # program the person asked for was written.
        plan = self.plan("work-run")
        plan.tool("build_office_file", "completed", "passed")
        plan.finish(True, 0.02)
        # The formulas step typed code was not seen, so the hand-over is not
        # done either; the sheets and the check of the file were.
        self.assertEqual(
            self.states(plan),
            ["completed", "skipped", "completed", "completed", "skipped"],
        )

    def test_every_delivery_tool_of_the_catalog_is_a_publication(self) -> None:
        from services.orchestrator import work_progress
        from services.orchestrator.work_tool_selection import (
            DELIVERY,
            SCHEDULED_DELIVERY,
        )

        for name in (*DELIVERY, SCHEDULED_DELIVERY):
            self.assertIn(name, work_plan.PUBLICATIONS, name)
            self.assertLessEqual(
                {"document", "deliver"}, work_plan.TOOL_TYPES[name], name
            )
            self.assertEqual(work_progress.step_kind(name), "publishing", name)
            progress = work_progress.WorkProgress("en", lambda: True)
            progress.step({"type": "tool", "tool": name, "status": "completed"})
            self.assertTrue(progress.published, name)


class DeliveredFilesTests(Isolated):
    """The receipts of the files a turn delivered are evidence that each file
    was made, whatever delivered it: a file written by a command and saved
    with the new workspace files at the end of the turn left its step, and
    the delivery, not done."""

    STEPS = [
        {"text": "Write the unit conversion script", "type": "code"},
        {"text": "Run it on the sample readings", "type": "test"},
        {"text": "Write the table of converted readings", "type": "document"},
        {"text": "Hand you the script and the table", "type": "deliver"},
    ]

    def turn(
        self, names: list[str] | None, success: bool = True, route: str = "work-run"
    ) -> list[str]:
        plan = ChatPlan("en", "atlas-test", route=route)
        plan.propose(validate(self.STEPS, "en"), source="model")
        plan.tool("write_file", "completed")
        plan.tool("run_command", "completed")
        if names is not None:
            plan.delivered(names)
        plan.finish(success, 0.02)
        return [step.status for step in plan.steps]

    def test_nothing_changes_for_a_turn_that_delivers_nothing(self) -> None:
        before = ["completed", "completed", "skipped", "skipped"]
        self.assertEqual(self.turn(None), before)
        self.assertEqual(self.turn([]), before)

    def test_a_saved_file_closes_the_step_that_made_it(self) -> None:
        done = ["completed"] * 4
        self.assertEqual(self.turn(["convert.py", "readings.csv"]), done)
        self.assertEqual(self.turn(["out/readings.xlsx"]), done)
        # A receipt that names no file is a publication: a document.
        self.assertEqual(self.turn([""]), done)

    def test_a_source_file_is_not_a_document(self) -> None:
        for names in (["convert.py"], ["convert.py", "settings.toml", "Makefile"]):
            self.assertEqual(
                self.turn(names),
                ["completed", "completed", "skipped", "skipped"],
                names,
            )

    def test_a_turn_that_stopped_closes_nothing_more(self) -> None:
        self.assertEqual(
            self.turn(["readings.csv"], success=False),
            ["completed", "failed", "skipped", "skipped"],
        )

    def test_a_delivered_file_is_never_a_check(self) -> None:
        plan = ChatPlan("en", "atlas-test", route="work-file")
        plan.propose(work_plan.path_steps("en", "work-file"), source="code")
        plan.tool("write_file", "completed")
        plan.delivered(["minutes.docx"])
        plan.finish(True, 0.02)
        self.assertEqual(
            [step.status for step in plan.steps],
            ["completed", "completed", "skipped", "completed"],
        )

    def test_a_file_turn_holds_its_editing_steps_in_the_file(self) -> None:
        plan = ChatPlan("en", "atlas-test", route="work-file")
        plan.propose(validate(PublicationStepTests.STEPS, "en"), source="model")
        plan.tool("read_document", "completed")
        plan.delivered(["quarterly-notes.docx"])
        plan.finish(True, 0.02)
        self.assertEqual(
            [step.status for step in plan.steps],
            ["completed", "completed", "completed", "skipped", "completed"],
        )


class ClosePlanTests(Isolated, unittest.IsolatedAsyncioTestCase):
    """The chat closes the plan of a Work turn with the turn's own receipts."""

    async def close(self, receipts: list[dict[str, Any]]) -> list[str]:
        from services.orchestrator import chat_work

        request = ChatRequest.model_validate(
            {
                "model": "atlas-qwen",
                "atlas_ui": True,
                "messages": [{"role": "user", "content": "convert my readings"}],
            }
        )
        scoped = request.model_copy()
        scoped.__dict__[chat_work.DELIVERABLES_KEY] = receipts
        request.__dict__[chat_work._PLAN_WORK_KEY] = scoped
        request.__dict__[chat_work._PLAN_OUTCOME_KEY] = True
        plan = ChatPlan("en", "atlas-test", route="work-run")
        plan.propose(validate(DeliveredFilesTests.STEPS, "en"), source="model")
        plan.tool("write_file", "completed")
        plan.tool("run_command", "completed")
        token = work_plan.current.set(plan)
        try:
            await chat_work._close_plan(request, Interaction())
        finally:
            work_plan.current.reset(token)
        self.assertNotIn(chat_work._PLAN_WORK_KEY, request.__dict__)
        self.assertTrue(plan.finished)
        return [step.status for step in plan.steps]

    async def test_the_saved_files_of_the_turn_close_their_steps(self) -> None:
        states = await self.close(
            [
                {"id": "a", "file_version_id": "b", "relative_path": "convert.py"},
                {"id": "c", "file_version_id": "d", "relative_path": "readings.csv"},
            ]
        )
        self.assertEqual(states, ["completed"] * 4)

    async def test_a_turn_without_a_file_closes_as_before(self) -> None:
        self.assertEqual(
            await self.close([]), ["completed", "completed", "skipped", "skipped"]
        )
