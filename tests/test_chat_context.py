"""Fictional tests for deterministic chat-history compaction."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from packages.chat_context import compact_messages
from packages.images import VisionInput
from services.orchestrator.chat_schema import ChatRequest


def message(role: str, text: str, **extra: object) -> dict[str, object]:
    return {"role": role, "content": text, **extra}


class ChatContextTests(unittest.TestCase):
    def setUp(self) -> None:
        environment = {"ATLAS_CHAT_CONTEXT": "on"}
        patcher = patch.dict("os.environ", environment)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_recent_window_is_kept_verbatim(self) -> None:
        messages = [message("user", f"fictional turn {index}") for index in range(20)]
        result, metadata = compact_messages(messages, 100_000)
        self.assertEqual(result[-8:], messages[-8:])
        self.assertEqual(metadata["folded"], 0)

    def test_assistant_tool_call_stays_with_its_result(self) -> None:
        messages = [
            message("user", "fictional task"),
            message(
                "assistant", "I will use a fictional tool.", tool_calls=[{"id": "1"}]
            ),
            message("tool", "fictional result"),
            *[message("user", f"recent turn {index}") for index in range(9)],
        ]
        result, _ = compact_messages(messages, 100_000)
        self.assertEqual(result[1:3], messages[1:3])

    def test_recent_window_boundary_moves_before_a_tool_result(self) -> None:
        messages = [
            message("user", "fictional task"),
            message(
                "assistant", "I will use a fictional tool.", tool_calls=[{"id": "1"}]
            ),
            message("tool", "fictional result"),
            *[message("user", f"recent turn {index}") for index in range(8)],
        ]
        result, _ = compact_messages(messages, 100_000)
        self.assertEqual(result[1:3], messages[1:3])

    def test_first_user_message_is_retained(self) -> None:
        first = message("user", "fictional constraints: keep this task statement")
        messages = [first] + [message("user", "x" * 3000) for _ in range(20)]
        result, _ = compact_messages(messages, 100_000)
        self.assertEqual(result[0], first)

    def test_folding_is_deterministic_and_preserves_size_and_position(self) -> None:
        messages = [
            message("user", "fictional task"),
            message("assistant", "first line\n" + "y" * 3000),
            *[message("user", f"recent {index}") for index in range(8)],
        ]
        first, _ = compact_messages(messages, 100_000)
        second, _ = compact_messages(messages, 100_000)
        self.assertEqual(first, second)
        self.assertEqual(
            first[1]["content"],
            "[earlier message 1 folded: first line; 3011 characters]",
        )

    def test_budget_is_respected(self) -> None:
        messages = [
            message("user", "fictional task"),
            *[message("assistant", "z" * 3000) for _ in range(20)],
            *[message("user", f"recent {index}") for index in range(8)],
        ]
        result, metadata = compact_messages(messages, 1_000)
        self.assertLessEqual(metadata["output_tokens"], 1_000)
        self.assertGreater(metadata["dropped"], 0)
        self.assertEqual(result[0], messages[0])

    def test_oldest_turns_go_first_and_tool_calls_leave_with_their_results(
        self,
    ) -> None:
        call = {
            "id": "c1",
            "type": "function",
            "function": {"name": "f", "arguments": "{}"},
        }
        messages = [
            message("user", "fictional task stated once"),
            message("assistant", "", tool_calls=[call]),
            message("tool", "r" * 1500, tool_call_id="c1"),
            *[message("user", "w" * 1500) for _ in range(6)],
            *[message("user", f"recent {index}") for index in range(8)],
        ]
        with patch.dict("os.environ", {"ATLAS_CHAT_CONTEXT_TOKENS": "2000"}):
            result, metadata = compact_messages(messages, 100_000)
        self.assertLessEqual(metadata["output_tokens"], 2_000)
        self.assertEqual(result[0], messages[0])
        self.assertEqual(result[-8:], messages[-8:])
        self.assertNotIn(messages[1], result)
        self.assertNotIn(messages[2], result)
        kept = [m for m in messages[3:-8] if m in result]
        self.assertEqual(kept, messages[3:-8][len(messages[3:-8]) - len(kept) :])

    def test_history_under_budget_is_returned_unchanged(self) -> None:
        messages = [message("user", "fictional turn") for _ in range(200)]
        result, metadata = compact_messages(messages, 100_000)
        self.assertLessEqual(len(result), 100)
        self.assertGreater(metadata["dropped"], 0)
        self.assertEqual(result[-8:], messages[-8:])

    def test_downstream_message_bound_drops_oldest_units_first(self) -> None:
        call = {
            "id": "old-call",
            "type": "function",
            "function": {"name": "fictional_tool", "arguments": "{}"},
        }
        first = message("user", "fictional first task")
        messages = [
            first,
            message("assistant", "", tool_calls=[call]),
            message("tool", "old fictional result", tool_call_id="old-call"),
            *[message("user", f"fictional turn {index}") for index in range(105)],
        ]
        result, metadata = compact_messages(messages, 100_000)
        self.assertLessEqual(len(result), 100)
        self.assertEqual(result[0], first)
        self.assertEqual(result[-8:], messages[-8:])
        self.assertNotIn(messages[1], result)
        self.assertNotIn(messages[2], result)
        self.assertEqual(metadata["dropped"], len(messages) - len(result))

    def test_compacted_history_does_not_expose_multiple_pasted_documents(self) -> None:
        first = message("user", "fictional first task")
        pasted = [
            message("user", f"fictional pasted block {index}\n" + "x" * 500)
            for index in range(20)
        ]
        recent = [
            message("user", f"recent fictional turn {index}") for index in range(8)
        ]
        result, _ = compact_messages([first, *pasted, *recent], 100_000)
        self.assertEqual(result, [first, *pasted, *recent])
        long_user_texts = [
            message
            for message in result
            if message["role"] == "user" and len(str(message["content"])) >= 400
        ]
        self.assertEqual(long_user_texts, pasted)

    def test_schema_bounds(self) -> None:
        messages = [message("user", "fictional turn") for _ in range(101)]
        ChatRequest.model_validate({"messages": messages})
        with self.assertRaises(ValueError):
            VisionInput.model_validate({"messages": messages})


if __name__ == "__main__":
    unittest.main()
