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

    def test_only_folded_turns_are_dropped(self) -> None:
        messages = [
            message("user", "fictional task"),
            message("assistant", "a" * 3000),
            *[message("user", f"recent {index}") for index in range(8)],
        ]
        result, metadata = compact_messages(messages, 1_000)
        self.assertEqual(metadata["dropped"], 1)
        self.assertEqual(metadata["folded"], 0)
        self.assertEqual(result, [messages[0], *messages[-8:]])

    def test_switch_off_returns_byte_identical_history(self) -> None:
        messages = [message("user", "fictional turn") for _ in range(200)]
        with patch.dict("os.environ", {"ATLAS_CHAT_CONTEXT": "off"}):
            result, metadata = compact_messages(messages, 100_000)
        self.assertEqual(result, messages)
        self.assertEqual(
            metadata,
            {
                "input_messages": 200,
                "output_messages": 200,
                "input_tokens": metadata["input_tokens"],
                "output_tokens": metadata["input_tokens"],
                "folded": 0,
                "dropped": 0,
            },
        )

    def test_schema_bounds(self) -> None:
        messages = [message("user", "fictional turn") for _ in range(101)]
        ChatRequest.model_validate({"messages": messages})
        with self.assertRaises(ValueError):
            VisionInput.model_validate({"messages": messages})


if __name__ == "__main__":
    unittest.main()
