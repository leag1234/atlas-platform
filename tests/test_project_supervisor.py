"""The supervisor's minute loop: no model when nothing is new, one bounded
question per ended turn, and turns run as the person's own. Fictional data."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

from packages import privacy
from packages.profiles import PROFILES
from services.orchestrator import project_supervisor as supervisor
from services.retrieval.project_identity import ProjectError

TURN = "80000000-0000-4000-8000-000000000001"


def judge_job(**changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = dict(
        job="judge",
        subject="iris@example.test",
        org_id="10000000-0000-4000-8000-000000000001",
        project_id="20000000-0000-4000-8000-000000000001",
        conversation_id="30000000-0000-4000-8000-000000000001",
        turn_id=TURN,
        root=TURN,
        locale="en",
        budget_eur=0.01,
        request="Chart the tides of the harbour in metres.",
        instructions="Always use metric units.",
        answer="Should I use metres or feet?",
        privacy="standard",
    )
    return {**value, **changes}


def turn_job(**changes: Any) -> dict[str, Any]:
    return judge_job(
        job="turn",
        action="chat",
        model=PROFILES[0],
        session_id=None,
        file_version_ids=[],
        text="Chart the tides. (Finish it.)",
        **changes,
    )


class JudgementTests(unittest.IsolatedAsyncioTestCase):
    async def ask(self, text: str, **changes: Any) -> tuple[Any, Decimal, Any]:
        seen: list[Any] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            seen.append((payload, privacy.current()))
            return dict(text=text, cost_eur="0.0003")

        value, cost = await supervisor.judgement(judge_job(**changes), complete)
        return value, cost, seen

    async def test_how_a_turn_ended_is_one_bounded_call(self) -> None:
        said = json.dumps(dict(verdict="unfinished", basis="x", note="One chart left."))
        value, cost, seen = await self.ask(said, answer="x" * 50_000)
        self.assertEqual(
            value, dict(verdict="unfinished", basis="", note="One chart left.")
        )
        self.assertEqual(cost, Decimal("0.0003"))
        ((payload, level),) = seen
        self.assertEqual((payload["budget_eur"], payload["tools"]), ("0.01", []))
        self.assertEqual(payload["max_tokens"], 400)
        self.assertLess(len(payload["messages"][0]["content"]), 15_000)
        self.assertEqual(level, privacy.STANDARD)

    async def answered(self, basis: str, **settled: Any) -> tuple[str, int, str]:
        """(basis kept, calls made, note) for a question with this passage."""
        calls: list[dict[str, Any]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            calls.append(payload)
            first = dict(verdict="question", question="Metres or feet?", basis=basis)
            return dict(text=json.dumps(first if len(calls) == 1 else settled))

        value, _ = await supervisor.judgement(judge_job(), complete)
        if len(calls) > 1:
            # The second reading sees the two sentences and nothing else.
            text = calls[1]["messages"][0]["content"]
            self.assertIn("Metres or feet?", text)
            self.assertNotIn("Chart the tides", text)
        return value["basis"], len(calls), value["note"]

    async def test_accepting_the_files_is_no_question_once_led(self) -> None:
        sent: list[str] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            sent.append(payload["messages"][0]["content"])
            return dict(text=json.dumps(dict(verdict="done")))

        for led in (False, True):
            await supervisor.judgement(dict(judge_job(), led=led), complete)
        self.assertEqual([supervisor.TAKEN in text for text in sent], [False, True])

    async def test_a_passage_is_kept_only_when_a_second_reading_agrees(self) -> None:
        passage, note = "Always use metric units.", "Metres or feet?"
        yes = dict(answered=True, personal=False)
        self.assertEqual(await self.answered(passage, **yes), (passage, 2, note))
        for settled in (
            dict(answered=False, personal=False),
            dict(answered=True, personal=True),
            dict(answered="true", personal=False),
            dict(answered=True),
            {},
        ):
            self.assertEqual(await self.answered(passage, **settled), ("", 2, note))
        # Not the person's words: nothing to check.
        self.assertEqual(await self.answered("Use feet here.", **yes), ("", 1, note))

    async def test_the_project_s_level_holds(self) -> None:
        _, _, seen = await self.ask('{"verdict": "done"}', privacy="strict")
        self.assertEqual(seen[0][1], privacy.STRICT)
        self.assertEqual(privacy.current(), privacy.STANDARD)

    async def test_an_answer_that_is_not_one_changes_nothing(self) -> None:
        for text in ("", "done", "[]", '{"verdict": "approve"}', '{"note": "x"}'):
            value, cost, _ = await self.ask(text)
            self.assertEqual(value["verdict"], "unknown", text)
            self.assertEqual(cost, Decimal("0.0003"))

        async def broken(*_: Any) -> dict[str, Any]:
            raise ProjectError(502, "provider_failure")

        value, cost = await supervisor.judgement(judge_job(), broken)
        self.assertEqual((value["verdict"], cost), ("unknown", 0))


class TurnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(
            os.environ, dict(ATLAS_DATA_DIR=directory.name, ATLAS_USER_DAILY_EUR="1")
        )
        env.start()
        self.addCleanup(env.stop)
        called = patch.object(
            supervisor.SupervisorBroker, "call", AsyncMock(return_value={})
        )
        self.broker = called.start()
        self.addCleanup(called.stop)

    async def test_a_turn_is_the_person_s_own(self) -> None:
        async def process(request: Any, item: Any) -> None:
            self.assertEqual(request._project_subject, "iris@example.test")
            self.assertEqual(request._transcript_key, "supervisor:" + TURN)
            self.assertEqual(item.request_id, "chatcmpl-" + TURN)
            self.assertEqual(request.messages[-1].text, "Chart the tides. (Finish it.)")
            item.state, item.cout_eur = "done", 0.02

        with patch.object(supervisor, "process_scoped_project", process):
            await supervisor.run_turn(turn_job())
        self.broker.assert_not_awaited()
        from services.orchestrator.budget_identity import person_bucket
        from services.orchestrator.daily_budget import DailyLedger

        ledger = DailyLedger()
        bucket = await person_bucket("iris@example.test", ledger)
        self.assertEqual(ledger.spent_today(bucket)[0], Decimal("0.02"))

    async def test_the_person_s_limit_stops_it_and_is_said(self) -> None:
        ran = AsyncMock()
        with (
            patch.dict(os.environ, dict(ATLAS_USER_DAILY_EUR="0.01")),
            patch.object(supervisor, "process_scoped_project", ran),
        ):
            await supervisor.run_turn(turn_job())
        ran.assert_not_awaited()
        operation, data = self.broker.await_args_list[-1].args
        self.assertEqual((operation, data["turn_id"]), ("failed", TURN))
        self.assertTrue(data["reason"])

    async def test_no_question_beyond_the_person_s_limit(self) -> None:
        with (
            patch.dict(os.environ, dict(ATLAS_USER_DAILY_EUR="0.001")),
            patch.object(supervisor, "judgement", AsyncMock()) as asked,
        ):
            await supervisor.judge(judge_job())
        asked.assert_not_awaited()
        operation, data = self.broker.await_args_list[-1].args
        self.assertEqual((operation, data["verdict"]), ("judged", "unknown"))

    async def test_a_minute_with_nothing_new_calls_no_model(self) -> None:
        minutes = 0

        async def sleep(_: float) -> None:
            nonlocal minutes
            minutes += 1
            if minutes > 1440:
                raise asyncio.CancelledError

        with (
            patch("asyncio.sleep", sleep),
            patch.object(supervisor, "tick", AsyncMock(return_value=[])) as tick,
            patch("services.orchestrator.request_router._gateway") as model,
            patch.object(supervisor, "process_scoped_project") as turns,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await supervisor.loop()
        self.assertEqual(tick.await_count, 1440)
        model.assert_not_called()
        turns.assert_not_called()

    async def test_off_by_default(self) -> None:
        with patch.dict(os.environ, dict(ATLAS_PROJECT_MODE="1")):
            os.environ.pop("ATLAS_SUPERVISOR", None)
            self.assertFalse(supervisor.enabled())
            os.environ["ATLAS_SUPERVISOR"] = "1"
            self.assertTrue(supervisor.enabled())


if __name__ == "__main__":
    unittest.main()
