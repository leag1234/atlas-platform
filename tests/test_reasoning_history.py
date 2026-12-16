"""The model's reasoning survives the round trip between two tool calls."""

import importlib
import json
import sys
import unittest
from typing import Any
from unittest.mock import patch

from packages.reasoning_history import (
    MAX_CHARS,
    PREFIX,
    pack,
    sign,
    unpack,
    with_reasoning,
)
from services.orchestrator.dev_chat import RawChatInput
from services.orchestrator.dev_input import messages_body, responses_body

sys.path.insert(0, "services/model-gateway")
dev_gateway: Any = importlib.import_module("dev_gateway")

CALL = {
    "type": "function_call",
    "call_id": "c1",
    "name": "run",
    "arguments": '{"command": "ls"}',
}
RESULT = {"type": "function_call_output", "call_id": "c1", "output": "a.txt"}
USER = {"role": "user", "content": "List the files"}


def thought(text: str) -> dict[str, Any]:
    return {"type": "reasoning", "summary": [], "encrypted_content": pack(text)}


def converted(*items: dict[str, Any]) -> list[dict[str, Any]]:
    body = responses_body({"model": "atlas-code", "input": list(items)})
    return list(body["messages"])


class ReasoningHistoryTest(unittest.TestCase):
    def test_round_trip_and_foreign_state(self) -> None:
        self.assertEqual(unpack(pack("Compare é both")), "Compare é both")
        for value in ("opaque", None, 3, PREFIX + "%%%", PREFIX + "AAAA"):
            self.assertEqual(unpack(value), "")
        self.assertLessEqual(len(unpack(pack("a" * (MAX_CHARS * 8)))), MAX_CHARS)

    def test_reasoning_goes_to_the_message_it_led_to(self) -> None:
        alone = converted(USER, thought("plan"), CALL, RESULT)
        self.assertEqual(
            [m.get("reasoning_content") for m in alone], [None, "plan", None]
        )
        spoken = {"role": "assistant", "content": "I look."}
        merged = converted(USER, spoken, thought("plan"), CALL, RESULT)
        self.assertEqual(merged[1]["reasoning_content"], "plan")
        self.assertEqual(merged[1]["content"], "I look.")

    def test_reasoning_without_a_following_message_is_left_out(self) -> None:
        for items in (
            (USER, CALL, thought("late"), RESULT),
            (
                USER,
                thought("last"),
            ),
            (thought("first"), USER),
            (USER, {"type": "reasoning", "encrypted_content": "opaque"}, CALL, RESULT),
        ):
            self.assertFalse(any("reasoning_content" in m for m in converted(*items)))

    def payloads(self, *items: dict[str, Any]) -> dict[str, dict[str, Any]]:
        request = RawChatInput.model_validate(
            {"model": "raw/api", "messages": converted(*items), "max_tokens": 64}
        )
        found: dict[str, dict[str, Any]] = {}
        with patch.dict("os.environ", {"ATLAS_USD_TO_EUR": "0.9"}):
            plan = dev_gateway.prepare_api(request, "atlas-code", "key")
        while plan is not None:
            found.setdefault(plan.provider, json.loads(plan.body))
            plan = plan.fallback
        return found

    def test_messages_thinking_blocks_come_back_when_atlas_signed_them(self) -> None:
        call = {"type": "tool_use", "id": "t1", "name": "run", "input": {}}
        result = {"type": "tool_result", "tool_use_id": "t1", "content": "a.txt"}

        def body(signature: str) -> list[dict[str, Any]]:
            thinking = {"type": "thinking", "thinking": "plan", "signature": signature}
            value = {
                "model": "atlas-code",
                "max_tokens": 64,
                "messages": [
                    USER,
                    {"role": "assistant", "content": [thinking, call]},
                    {"role": "user", "content": [result]},
                ],
            }
            return list(messages_body(value)["messages"])

        kept = body(sign("plan"))
        self.assertEqual(
            [m.get("reasoning_content") for m in kept], [None, "plan", None]
        )
        for other in (sign("another plan"), "opaque", ""):
            self.assertFalse(any("reasoning_content" in m for m in body(other)))

    def test_each_provider_gets_the_shape_it_accepts(self) -> None:
        found = self.payloads(USER, thought("plan"), CALL, RESULT)
        self.assertEqual(
            found["mistral"]["messages"][1]["content"],
            [{"type": "thinking", "thinking": [{"type": "text", "text": "plan"}]}],
        )
        self.assertNotIn("reasoning_content", found["mistral"]["messages"][1])
        self.assertEqual(found["scaleway"]["messages"][1]["reasoning_content"], "plan")

    def test_a_new_question_leaves_earlier_reasoning_out(self) -> None:
        found = self.payloads(
            USER, thought("plan"), CALL, RESULT, {"role": "user", "content": "Thanks"}
        )
        self.assertNotIn("plan", json.dumps(found))

    def test_unknown_provider_shape_changes_nothing(self) -> None:
        messages = [{"role": "assistant", "content": "Done"}]
        self.assertIs(with_reasoning(messages, ["plan"], None), messages)


if __name__ == "__main__":
    unittest.main()
