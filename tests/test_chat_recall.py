import time
import unittest
import asyncio
from typing import Any

from services.orchestrator import chat_recall
from services.orchestrator.chat_pipeline import ChatTools
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import Call


class ChatRecallTests(unittest.TestCase):
    def test_finds_a_value_only_in_a_dropped_turn(self) -> None:
        messages: list[Any] = [
            {"role": "user", "content": "The fictional crate code is VX-417."},
            {"role": "assistant", "content": "I noted the crate code."},
            {"role": "user", "content": "What was the crate code?"},
        ]

        result = chat_recall.search(messages, "crate code")

        self.assertGreaterEqual(result["passage_count"], 1)
        self.assertEqual(result["passages"][0]["turn_position"], 0)
        self.assertIn("VX-417", result["passages"][0]["text"])

    def test_execution_returns_passages_and_one_content_free_event(self) -> None:
        item = Interaction()
        tools = ChatTools(item, "crate code")
        tools.recall_messages = [
            {"role": "user", "content": "The fictional crate code is VX-417."}
        ]
        call = Call(
            id="call-1",
            name=chat_recall.NAME,
            arguments='{"query":"crate code"}',
        )

        result: Any = asyncio.run(tools.execute(call, 1.0))

        self.assertIn("VX-417", result["passages"][0]["text"])
        self.assertEqual(len(item.steps), 1)
        self.assertEqual(item.steps[0]["event"], "chat_recall")
        self.assertEqual(item.steps[0]["passages"], 1)
        step: dict[str, Any] = item.steps[0]
        self.assertGreaterEqual(step["characters"], 1)
        self.assertGreaterEqual(step["seconds"], 0.0)

    def test_tool_is_unavailable_without_compacted_messages(self) -> None:
        item = Interaction()
        tools = ChatTools(item, "crate code")
        call = Call(
            id="call-1",
            name=chat_recall.NAME,
            arguments='{"query":"crate code"}',
        )

        result = asyncio.run(tools.execute(call, 1.0))

        self.assertEqual(result, {"error": "tool_unavailable"})
        self.assertEqual(item.steps, [])

    def test_declaration_is_bounded(self) -> None:
        declaration: dict[str, Any] = chat_recall.declaration()

        self.assertEqual(declaration["function"]["name"], chat_recall.NAME)
        self.assertEqual(
            declaration["function"]["description"],
            "Earlier parts of this conversation were condensed. Use this to read "
            "back an exact value or text from them.",
        )
        self.assertEqual(
            declaration["function"]["parameters"]["properties"]["query"]["maxLength"],
            chat_recall.MAX_QUERY_CHARACTERS,
        )


class RecallRankingTests(unittest.TestCase):
    def test_long_block_holding_the_value_beats_a_short_turn_sharing_one_word(
        self,
    ) -> None:
        from services.orchestrator import chat_recall

        filler = " ".join(f"line {n} status ok" for n in range(12000))
        messages = [
            {"role": "user", "content": "fictional task about the depot reference"},
            {
                "role": "user",
                "content": "Export pasted:\n"
                + filler
                + "\nreference=QX-40213, quantity 77.",
            },
            {"role": "assistant", "content": "Noted the reference."},
        ]
        started = time.monotonic()
        result = chat_recall.search(messages, "depot reference QX-40213 quantity")
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn(1, [p["turn_position"] for p in result["passages"]])
        self.assertTrue(any("QX-40213" in p["text"] for p in result["passages"]))


if __name__ == "__main__":
    unittest.main()
