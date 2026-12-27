"""Checks apply to their kind of work; an internal limit never ends a task
that can still be done (requested counts, output room, failure words, logs)."""

from decimal import Decimal
import unittest
from unittest.mock import AsyncMock, patch

from services.orchestrator import expectations
from services.orchestrator.code_mode import work_failure_category
from services.orchestrator.expectations import Requirement, normalized_check
from services.orchestrator.loop import error_word
from services.orchestrator.model import (
    RETRY_OUTPUT_TOKENS,
    Configuration,
    GatewayModel,
)


def size(relation: str | None, unit: str = "slides", count: int = 5) -> Requirement:
    raw: dict[str, object] = {"part": "size", "unit": unit, "count": count}
    if relation is not None:
        raw["relation"] = relation
    method, check = normalized_check("document", raw)
    return Requirement("R1", f"{count} {unit}", 1, method=method, check=check)


class RequestedCountTests(unittest.TestCase):
    def test_a_count_without_approximation_is_exact(self) -> None:
        for unit in ("slides", "items", "rows", "sections", "pictures"):
            with self.subTest(unit=unit):
                item = size(None, unit)
                self.assertEqual(item.check["relation"], "exact")
                measured = [
                    expectations.size_result(item, None, "", {unit: n}).passed
                    for n in (4, 5, 6)
                ]
                self.assertEqual(measured, [False, True, False])

    def test_about_only_when_the_extraction_says_so(self) -> None:
        item = size("about")
        measured = [
            expectations.size_result(item, None, "", {"slides": n}).passed
            for n in (3, 4, 5, 6, 7)
        ]
        self.assertEqual(measured, [False, True, True, True, False])
        # An unknown relation is not an approximation either.
        self.assertEqual(size("roughly").check["relation"], "exact")

    def test_a_stored_check_without_relation_is_exact(self) -> None:
        item = Requirement(
            "R2",
            "six slides",
            1,
            method="code",
            check={"part": "size", "unit": "slides", "count": 6},
        )
        self.assertFalse(expectations.size_result(item, None, "", {"slides": 7}).passed)
        self.assertIn("exactly 6", expectations.describe_check(item))

    def test_extraction_prompt_states_the_rule(self) -> None:
        self.assertIn(
            "a number given without a word of approximation is exact",
            expectations.DOCUMENT_METHODS,
        )


class RetryOutputRoomTests(unittest.IsolatedAsyncioTestCase):
    def model(self, room: int, produces_files: bool) -> GatewayModel:
        model = GatewayModel(
            "http://127.0.0.1:1",
            Configuration(
                input_eur_per_mtok=Decimal("0.6"),
                output_eur_per_mtok=Decimal("3.6"),
                max_tokens=2048,
            ),
        )
        model.configure_quality("atlas-glm", room, produces_files=produces_files)
        return model

    async def retried(self, model: GatewayModel) -> int:
        wire = {
            "text": "",
            "calls": [
                {"id": "c", "name": "write_file", "arguments": '{"path":"a.svg"}'}
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 100},
            "cost_eur": "0.001",
            "reasoning_effort": "none",
            "reasoning_retried": True,
        }
        messages: list[dict[str, object]] = [{"role": "user", "content": "Draw."}]
        with patch.object(model, "post", new=AsyncMock(return_value=wire)):
            await model.complete(messages, 100)
        return model.max_tokens

    async def test_a_file_turn_keeps_its_output_room_after_a_reasoning_retry(
        self,
    ) -> None:
        self.assertEqual(await self.retried(self.model(16000, True)), 16000)

    async def test_other_turns_keep_the_bounded_retry_room(self) -> None:
        self.assertEqual(
            await self.retried(self.model(6000, False)), RETRY_OUTPUT_TOKENS
        )
        # A file turn configured below the bound still gets the bound.
        self.assertEqual(
            await self.retried(self.model(1000, True)), RETRY_OUTPUT_TOKENS
        )


class FailureWordsTests(unittest.TestCase):
    def test_measured_limits_have_their_category(self) -> None:
        self.assertEqual(
            work_failure_category("cost_budget", tool_failure=False), "budget"
        )
        self.assertEqual(
            work_failure_category("output_budget", tool_failure=False), "budget"
        )
        self.assertEqual(
            work_failure_category("timeout_budget", tool_failure=False),
            "time_limit",
        )
        self.assertEqual(
            work_failure_category("something_new", tool_failure=False), "other"
        )


class ErrorWordTests(unittest.TestCase):
    def test_a_report_opening_with_its_count_names_its_kind(self) -> None:
        self.assertEqual(
            error_word("1 validation error for SceneRequest\ncount\n  Field required"),
            "validation",
        )
        self.assertEqual(error_word("12 validation errors for Content"), "validation")
        self.assertEqual(error_word("Document rendering failed"), "document")
        # A code is not a message; quoted content is never logged.
        self.assertIsNone(error_word("path_conflict"))
        self.assertEqual(error_word('"harbour.svg" was not found'), "unknown")


if __name__ == "__main__":
    unittest.main()
