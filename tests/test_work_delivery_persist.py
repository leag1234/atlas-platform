"""A pending requested file carries the Work turn on (work_delivery.py).

Staging 2026-12-25: after a publication refusal the model ended its turn,
once after it had fixed and used its file twice, with most of the turn's time
left; the single send-back was spent and the person had no file. While the
file is pending and the turn can afford another attempt, a final answer goes
back with the refusal codes and the next call, built from the turn's state.
All names and contents below are invented.
"""

from __future__ import annotations

import hashlib
import json
import time
import unittest
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from services.orchestrator.loop import Call, Limits, Query, Reservation, Turn, run
from services.orchestrator.use_evidence import Use, UseEvidence
from services.orchestrator.work_delivery import (
    MAX_IDLE,
    MAX_SAME_REFUSAL,
    DeliverableGuard,
    file_guard,
    refusal_code,
)

QUESTION = (
    "Prepare a workbook ledger-quokka.xlsx with the monthly totals of the cooperative."
)
PATH = "out/ledger-quokka.xlsx"
CONTENT = b"invented workbook bytes"
DIGEST = hashlib.sha256(CONTENT).hexdigest()
USE_REFUSAL = (
    "use_not_shown: Before publishing, use the file at out/ledger-quokka.xlsx."
)
RENDER_REFUSAL = "formula_unresolved: cell C4 of sheet Totals has no value."
RECEIPT = {"id": "f1", "file_version_id": "v1", "relative_path": PATH}
PUBLISHED = {
    "trust": "untrusted",
    "deliverable": RECEIPT,
    "text": "[Download ledger-quokka.xlsx](/d)",
    "file_version_ids": ["v1"],
}
PUBLISH = Call("p", "publish_document", json.dumps({"path": PATH}))
USE = Call("u", "use_file", json.dumps({"path": PATH, "action": "recalculate"}))
GIVE_UP = "I could not publish the workbook; here are the totals instead."
PERSIST = patch.dict("os.environ", {"ATLAS_DELIVERY_PERSIST": "1"})


class State:
    """The structured state of a Work turn the guard reads."""

    def __init__(self) -> None:
        self.deliverables: list[dict[str, Any]] = []
        self.validation_failures: dict[str, str] = {}
        self.use_evidence = UseEvidence()

    def pending(self) -> bool:
        return not self.deliverables

    def refuse(self, error: str, content: str = DIGEST) -> None:
        self.validation_failures["publish_document"] = error
        self.use_evidence.known[PATH] = content
        if error.startswith("use_not_shown"):
            self.use_evidence.refused.add(PATH)

    def use(self) -> None:
        self.use_evidence.add(PATH, Use("use_file", "recalculate", "ok", DIGEST))

    def guard(self, tools: Any = None) -> DeliverableGuard:
        return DeliverableGuard(
            self.pending, ".xlsx", lambda: self.validation_failures, tools or self
        )


@PERSIST
class GuardTests(unittest.TestCase):
    def test_codes_only_never_the_message(self) -> None:
        self.assertEqual(refusal_code(USE_REFUSAL), "use_not_shown")
        self.assertEqual(refusal_code("document_tool_timeout"), "document_tool_timeout")
        self.assertEqual(refusal_code("Invalid deliverable path or format"), "refused")
        self.assertEqual(refusal_code(""), "refused")

    def test_the_next_call_follows_the_workspace_state(self) -> None:
        state = State()
        guard = state.guard()
        built = guard.next_step([])
        assert built is not None
        self.assertIn("build the XLSX file in the workspace", built)

        state.refuse(USE_REFUSAL)
        unused = guard.next_step(["publish_document"])
        assert unused is not None
        self.assertIn("publish_document: use_not_shown", unused)
        self.assertIn(f"use the file at {PATH} with use_file", unused)
        self.assertIn(f"publish_document with path {PATH}", unused)
        self.assertNotIn("Before publishing", unused)

        state.use()
        used = guard.next_step(["publish_document", "use_file"])
        assert used is not None
        self.assertIn(f"Next call: call publish_document with path {PATH}.", used)
        self.assertNotIn("with use_file", used)

    def test_a_file_of_another_format_or_of_the_harness_is_not_named(self) -> None:
        state = State()
        state.use_evidence.known["out/use/page-1.png"] = "a"
        state.use_evidence.known["notes/draft.md"] = "b"
        step = state.guard().next_step([])
        assert step is not None
        self.assertIn("build the XLSX file", step)

    def test_answers_without_any_call_end_after_max_idle(self) -> None:
        state = State()
        guard = state.guard()
        steps = [guard.next_step(["run_command"]) for _ in range(MAX_IDLE)]
        self.assertTrue(all(steps))
        with self.assertLogs("services.orchestrator.work_delivery") as logs:
            self.assertIsNone(guard.next_step(["run_command"]))
        self.assertIn('"reason": "no_tool_call"', logs.output[-1])
        self.assertEqual(guard.abandoned, "no_tool_call")
        # Ended for the turn: a later call changes nothing.
        self.assertIsNone(guard.next_step(["run_command", "use_file"]))

    def test_planning_alone_is_no_progress(self) -> None:
        state = State()
        guard = state.guard()
        executed: list[str] = []
        for _ in range(MAX_IDLE):
            self.assertIsNotNone(guard.next_step(executed))
            executed.append("update_plan")
        self.assertIsNone(guard.next_step(executed))
        self.assertEqual(guard.abandoned, "no_tool_call")

    def test_the_same_refusal_on_unchanged_content_ends_the_send_backs(self) -> None:
        state = State()
        guard = state.guard()
        executed = ["write_file", "publish_document"]
        state.refuse(RENDER_REFUSAL)
        self.assertIsNotNone(guard.next_step(executed))
        for _ in range(MAX_SAME_REFUSAL - 1):
            executed += ["publish_document"]
        with self.assertLogs("services.orchestrator.work_delivery") as logs:
            self.assertIsNone(guard.next_step(executed))
        self.assertEqual(guard.abandoned, "same_refusal")
        self.assertIn('"event": "delivery_abandoned"', logs.output[-1])
        self.assertIn('"reason": "same_refusal"', logs.output[-1])

    def test_the_same_refusal_on_changed_content_goes_on(self) -> None:
        state = State()
        guard = state.guard()
        state.refuse(RENDER_REFUSAL)
        self.assertIsNotNone(guard.next_step(["publish_document"]))
        state.refuse(RENDER_REFUSAL, content="0" * 64)
        self.assertIsNotNone(
            guard.next_step(["publish_document", "edit_file", "publish_document"])
        )
        self.assertIsNone(guard.abandoned)

    def test_no_round_left_keeps_the_single_send_back(self) -> None:
        cases: dict[str, dict[str, Any]] = {
            "time": dict(turn_deadline=time.monotonic() + 5, writing_seconds=30.0),
            "cost": dict(turn_cost_left=Decimal("0.01"), round_cost=Decimal("0.01")),
            "model calls": dict(model_calls_left=1),
        }
        for name, measures in cases.items():
            with self.subTest(name):
                state = State()
                for key, value in measures.items():
                    setattr(state, key, value)
                guard = state.guard()
                first = guard.next_step([])
                assert first is not None
                # The message of before, with no next call.
                self.assertIn("Create it now with publish_document", first)
                self.assertIsNone(guard.next_step(["run_command"]))
                self.assertEqual(guard.abandoned, "turn_budget")

    def test_a_published_file_ends_the_send_backs(self) -> None:
        state = State()
        guard = state.guard()
        self.assertIsNotNone(guard.next_step([]))
        state.deliverables.append(RECEIPT)
        self.assertIsNone(guard.next_step(["publish_document"]))
        self.assertEqual(guard.answer("Done.", "en", QUESTION), ("Done.", False))

    def test_switch_off_is_the_single_send_back(self) -> None:
        with patch.dict("os.environ", {"ATLAS_DELIVERY_PERSIST": "0"}):
            state = State()
            guard = state.guard()
        state.refuse(RENDER_REFUSAL)
        first = guard.next_step(["publish_document"])
        assert first is not None
        self.assertIn(RENDER_REFUSAL, first)
        self.assertIsNone(guard.next_step(["publish_document", "use_file"]))

    def test_file_guard_reads_the_turn_state(self) -> None:
        tools = Mock(
            selection=Mock(deliverable_pending=Mock(return_value=True)),
            requested_suffix=".xlsx",
            validation_failures={"publish_document": USE_REFUSAL},
            use_evidence=UseEvidence(refused={PATH}, known={PATH: DIGEST}),
            turn_deadline=None,
        )
        guard = file_guard(tools, Mock(file_requested=True))
        assert guard is not None
        step = guard.next_step(["publish_document"])
        assert step is not None
        self.assertIn(f"use the file at {PATH}", step)


def _limits(seconds: float = 600) -> Limits:
    return Limits(
        profile="atlas-qwen",
        tokens=None,
        tool_calls=20,
        wall_clock=seconds,
        cost=Decimal("1"),
        model_calls=20,
        code_mode=True,
    )


@PERSIST
class LoopTests(unittest.IsolatedAsyncioTestCase):
    """The real loop with a scripted model and invented tools."""

    async def turn(
        self, turns: list[Turn], seconds: float = 600
    ) -> tuple[Any, list[list[dict[str, Any]]], DeliverableGuard]:
        state = State()
        tools = Mock(
            estimate=Mock(return_value=Reservation(0, Decimal(0))),
            deliverables=state.deliverables,
            validation_failures=state.validation_failures,
            use_evidence=state.use_evidence,
        )
        guard = state.guard(tools)
        seen: list[list[dict[str, Any]]] = []
        publications = 0

        async def complete(messages: list[dict[str, Any]], timeout: float) -> Turn:
            seen.append([dict(m) for m in messages])
            return turns[len(seen) - 1]

        async def execute(call: Call, timeout: float) -> dict[str, Any]:
            nonlocal publications
            if call.name == "use_file":
                state.use()
                return {"trust": "untrusted", "sha256": DIGEST, "recalculated": True}
            publications += 1
            if publications == 1:
                # The first publication is refused for want of a use.
                state.refuse(USE_REFUSAL)
                return {"error": USE_REFUSAL}
            state.validation_failures.pop("publish_document", None)
            state.deliverables.append(RECEIPT)
            return PUBLISHED

        tools.execute = AsyncMock(side_effect=execute)
        model = Mock(
            estimate=Mock(return_value=Reservation(100, Decimal("0.001"))),
            complete=AsyncMock(side_effect=complete),
        )
        with patch("services.orchestrator.code_workspace.enabled", return_value=True):
            result = await run(
                Query(question=QUESTION, lang="en"),
                model,
                tools,
                "",
                _limits(seconds),
                final_only=True,
                before_final=guard.next_step,
            )
        return result, seen, guard

    async def test_a_refusal_then_an_answer_is_carried_to_the_file(self) -> None:
        result, seen, guard = await self.turn(
            [
                Turn("", (PUBLISH,)),
                Turn(GIVE_UP),
                Turn("", (USE,)),
                Turn(GIVE_UP),
                Turn("", (PUBLISH,)),
                Turn("The workbook is ready."),
            ]
        )
        self.assertEqual(result.text, "The workbook is ready.")
        first, second = seen[2][-1]["content"], seen[4][-1]["content"]
        self.assertIn("publish_document: use_not_shown", first)
        self.assertIn(f"use the file at {PATH} with use_file", first)
        self.assertIn(f"Next call: call publish_document with path {PATH}.", second)
        self.assertEqual(guard.answer(result.text, "en", QUESTION)[1], False)
        self.assertIsNone(guard.abandoned)

    async def test_answers_without_calls_end_honestly(self) -> None:
        with self.assertLogs("services.orchestrator.work_delivery") as logs:
            result, seen, guard = await self.turn([Turn(GIVE_UP)] * (MAX_IDLE + 1))
        self.assertEqual(len(seen), MAX_IDLE + 1)
        self.assertEqual(guard.abandoned, "no_tool_call")
        self.assertTrue(any("delivery_continued" in line for line in logs.output))
        text, missing = guard.answer(result.text, "en", QUESTION)
        self.assertTrue(missing)
        self.assertTrue(text.startswith("**The requested file (ledger-quokka.xlsx)"))

    async def test_a_short_turn_sends_back_once(self) -> None:
        # 40 s left: one writing call, a publication and the margin do not fit.
        result, seen, guard = await self.turn([Turn(GIVE_UP), Turn(GIVE_UP)], 40)
        self.assertEqual(len(seen), 2)
        self.assertIn("Create it now with publish_document", seen[1][-1]["content"])
        self.assertEqual(guard.abandoned, "turn_budget")
        self.assertTrue(guard.answer(result.text, "en", QUESTION)[1])


@PERSIST
class ExecuteTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_before_final_passes_the_calls_to_the_file_guard(self) -> None:
        from services.orchestrator import code_mode
        from services.orchestrator.chat_schema import ChatRequest
        from services.orchestrator.code_tools import WorkTools
        from services.orchestrator.loop import CodeResult

        request = ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": QUESTION}]}
        )
        tools = WorkTools(Mock(), Mock())
        tools.selection = Mock(deliverable_pending=Mock(return_value=True))
        tools.requested_suffix = ".xlsx"
        done = CodeResult()
        done.state, done.text = "done", GIVE_UP
        with (
            patch("services.orchestrator.code_workspace.enabled", return_value=True),
            patch.object(code_mode, "run", AsyncMock(return_value=done)) as loop,
            patch.object(tools, "emit", AsyncMock()),
        ):
            await code_mode.execute_turn(
                request, Mock(file_requested=True), tools, _limits()
            )
        assert loop.await_args is not None
        before_final = loop.await_args.kwargs["before_final"]
        self.assertIsNotNone(before_final(["run_command"]))
        self.assertIsNotNone(before_final(["run_command", "write_file"]))
        for _ in range(MAX_IDLE - 1):
            self.assertIsNotNone(before_final(["run_command", "write_file"]))
        self.assertIsNone(before_final(["run_command", "write_file"]))


if __name__ == "__main__":
    unittest.main()
