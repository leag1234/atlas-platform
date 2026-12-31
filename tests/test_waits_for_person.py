"""A Work turn that ends on a question or a plan is not a failed delivery."""

import asyncio
import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from services.orchestrator import waits_for_person as waits
from services.orchestrator.slash_commands import status_text
from services.orchestrator.work_delivery import DeliverableGuard
from services.orchestrator.work_tool_selection import WorkToolSelection


def call(tools: Any, name: str, **arguments: str) -> dict[str, Any] | None:
    return waits.called(tools, name, json.dumps(arguments))


class WaitsForPersonTests(unittest.TestCase):
    def test_the_call_marks_the_turn_and_asks_for_the_reply(self) -> None:
        tools = SimpleNamespace(waits_for=None)
        result = call(tools, waits.NAME, waits_for="agreement")
        assert result is not None
        self.assertEqual(result["waits_for"], "agreement")
        self.assertTrue(waits.waiting(tools))

    def test_an_unknown_reason_waits_for_nothing(self) -> None:
        tools = SimpleNamespace(waits_for=None)
        for arguments in ("{}", "not json", '{"waits_for":"later"}'):
            result = waits.called(tools, waits.NAME, arguments)
            assert result is not None
            self.assertIn("error", result)
            self.assertFalse(waits.waiting(tools))

    def test_a_turn_that_works_again_owes_its_result(self) -> None:
        tools = SimpleNamespace(waits_for=None)
        call(tools, waits.NAME, waits_for="answer")
        self.assertIsNone(call(tools, "write_file", path="a.md", content="x"))
        self.assertFalse(waits.waiting(tools))

    def test_a_stub_without_the_mark_does_not_wait(self) -> None:
        self.assertFalse(waits.waiting(SimpleNamespace()))

    def test_no_examination_while_the_turn_waits(self) -> None:
        asked: list[str] = []

        async def examine(
            answer: str, executed: list[str], seconds: float
        ) -> tuple[str | None, Decimal]:
            asked.append(answer)
            return "repair", Decimal("0.01")

        tools = SimpleNamespace(waits_for="answer")
        guarded = waits.unless(tools, examine)

        async def step(answer: str) -> tuple[str | None, Decimal]:
            return await guarded(answer, [], 9.0)

        self.assertEqual(asyncio.run(step("Which day?")), (None, Decimal(0)))
        tools.waits_for = None
        self.assertEqual(asyncio.run(step("Done.")), ("repair", Decimal("0.01")))
        self.assertEqual(asked, ["Done."])

    def test_the_round_after_the_call_is_the_reply(self) -> None:
        shown: list[dict[str, object]] = [{"type": "function"}]
        tools = SimpleNamespace(
            waits_for=None, selection=SimpleNamespace(declarations=lambda: shown)
        )
        model = SimpleNamespace(answer_only=False)
        declared = waits.declarations(tools, model)
        self.assertEqual((declared(), model.answer_only), (shown, False))
        call(tools, waits.NAME, waits_for="answer")
        self.assertEqual((declared(), model.answer_only), (shown, True))
        # Another call of the same round took it back.
        call(tools, "write_file", path="a.md")
        declared()
        self.assertFalse(model.answer_only)


class OfferedTests(unittest.TestCase):
    def test_every_group_offers_it_when_somebody_can_answer(self) -> None:
        selection = WorkToolSelection("spreadsheets")
        for enabled in (True, False):
            selection.waiting_enabled = enabled
            for group in selection.groups:
                names = selection.selected(group, None)
                self.assertLessEqual(len(names), 16, group)
                self.assertEqual(waits.NAME in names, enabled, group)

    def test_a_missing_file_is_asked_with_the_other_way_to_end(self) -> None:
        for enabled in (True, False):
            tools = SimpleNamespace(
                selection=SimpleNamespace(waiting_enabled=enabled), deliverables=[]
            )
            guard = DeliverableGuard(lambda: True, ".pdf", dict, tools)
            guard.affordable = lambda: True  # type: ignore[method-assign]
            guard.next_call = lambda: "publish_document."  # type: ignore[method-assign]
            step = guard.next_step([])
            assert step is not None
            self.assertEqual(waits.NAME in step, enabled)
            self.assertEqual("ending" in waits.context(tools), enabled)


class SaidTests(unittest.TestCase):
    def test_status_lists_it_as_waiting_for_the_person(self) -> None:
        row = dict(
            project_id="p",
            project_name="Kites",
            conversation_id="c",
            title="Poster",
            situation="finished",
            awaits_reply=True,
            steps_total=0,
            steps_done=0,
            progress_at=datetime.now(timezone.utc).isoformat(),
        )
        text = status_text([("o", dict(activity=[row], tasks=[]))], None, "en")
        self.assertIn("Waiting for you", text)
        self.assertNotIn("nothing is waiting", text)


if __name__ == "__main__":
    unittest.main()
