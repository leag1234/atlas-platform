"""An agent that only announces its next step goes on inside the same answer."""

from __future__ import annotations

from collections.abc import AsyncGenerator
import json
import os
from typing import Any
import unittest
from unittest.mock import patch

from services.orchestrator import api_continue
from services.orchestrator.dev_chat import Output, RawChatInput
from services.orchestrator.dev_messages import Wire as MessagesWire
from services.orchestrator.dev_responses import Wire

TOOL = {
    "type": "function",
    "function": {"name": "shell", "parameters": {"type": "object", "properties": {}}},
}
CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "shell", "arguments": '{"cmd": "ls"}'},
}
AT_WORK: list[dict[str, Any]] = [
    {"role": "user", "content": "Port the fictional parser."},
    {"role": "assistant", "tool_calls": [CALL]},
    {"role": "tool", "tool_call_id": "call_1", "content": "lexer.c"},
]


def asked(messages: list[dict[str, Any]] | None = None, **more: Any) -> RawChatInput:
    return RawChatInput.model_validate(
        {
            "model": "raw/fictional/model",
            "messages": messages or AT_WORK,
            "tools": [TOOL],
            "stream": True,
            **more,
        }
    )


def frame(end: str | None = None, **delta: Any) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": end}]}


def usage(sent: int, written: int, cost: int) -> dict[str, Any]:
    return {
        "choices": [],
        "usage": {"prompt_tokens": sent, "completion_tokens": written},
        "cost_micro_eur": cost,
        "served_by": "fictional/model",
    }


SAID = [frame(role="assistant", content="I will now "), frame(content="port lexer.c.")]
DONE = [frame("stop"), usage(100, 10, 5)]
ACTS = [
    frame(role="assistant", reasoning_content="hidden"),
    frame(content="Here it is."),
    frame(
        tool_calls=[
            {
                "index": 0,
                "id": "call_2",
                "function": {"name": "shell", "arguments": '{"cmd": "sed"}'},
            }
        ]
    ),
    frame("tool_calls"),
    usage(120, 20, 7),
]


class ContinueTests(unittest.IsolatedAsyncioTestCase):
    async def play(
        self,
        end: str,
        second: list[dict[str, Any]],
        wire: Any = None,
        first: list[dict[str, Any]] | None = None,
    ) -> tuple[Output, list[dict[str, Any]], list[RawChatInput]]:
        request = asked()
        output = Output("one", request)
        again: list[RawChatInput] = []

        async def fed(
            frames: list[dict[str, Any]], into: Output
        ) -> AsyncGenerator[dict[str, Any], None]:
            for one in json.loads(json.dumps(frames)):
                yield one if "error" in one else into.feed(one)

        def start(
            following: RawChatInput, answer: Output
        ) -> AsyncGenerator[dict[str, Any], None]:
            again.append(following)
            return fed(second, answer)

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            return {"text": json.dumps({"end": end})}

        shaped = wire(output, {"model": "atlas-code"}) if wire else None
        events: list[dict[str, Any]] = list(shaped.start()) if shaped else []
        async for chunk in api_continue.going_on(
            fed(first or SAID + DONE, output), output, request, start, complete
        ):
            events += shaped.feed(chunk) if shaped else [chunk]
        return output, events, again

    async def test_the_announced_step_follows_in_the_same_answer(self) -> None:
        output, chunks, again = await self.play("announced", ACTS)
        self.assertEqual(output.text, "I will now port lexer.c.\n\nHere it is.")
        self.assertEqual(output.reason, "tool_calls")
        self.assertEqual([c["id"] for c in output.calls.values()], ["call_2"])
        assert output.usage is not None
        self.assertEqual(output.usage["prompt_tokens"], 220)
        self.assertEqual(output.usage["completion_tokens"], 30)
        self.assertEqual(output.cost_micro_eur, 12)
        ends = [
            choice["finish_reason"]
            for chunk in chunks
            for choice in chunk["choices"]
            if choice["finish_reason"]
        ]
        self.assertEqual(ends, ["tool_calls"])
        self.assertEqual(len({chunk["id"] for chunk in chunks}), 1)
        self.assertNotIn("hidden", json.dumps(chunks))
        sent = again[0].messages
        self.assertEqual(sent[-2].content, "I will now port lexer.c.")
        self.assertEqual(sent[-1].role, "user")
        self.assertEqual(len(again), 1)

    async def test_any_other_end_leaves_the_answer_as_it_is(self) -> None:
        for end in ("finished", "needs_person", "blocked", "nonsense"):
            with self.subTest(end=end):
                output, chunks, again = await self.play(end, ACTS)
                self.assertEqual(again, [])
                self.assertEqual(output.reason, "stop")
                self.assertEqual(len(chunks), len(SAID + DONE))

    async def test_a_second_round_that_fails_leaves_the_first_answer(self) -> None:
        output, chunks, _ = await self.play(
            "announced", [{"error": {"type": "budget_limit", "message": "spent"}}]
        )
        self.assertNotIn("error", json.dumps(chunks))
        self.assertEqual(output.text, "I will now port lexer.c.")
        self.assertEqual(chunks[-1]["usage"]["prompt_tokens"], 100)

    async def test_an_answer_with_a_call_is_never_read(self) -> None:
        _, _, again = await self.play("announced", ACTS, first=ACTS)
        self.assertEqual(again, [])

    async def test_both_other_protocols_stay_well_formed(self) -> None:
        for wire in (Wire, MessagesWire):
            with self.subTest(wire=wire.__module__):
                _, events, _ = await self.play("announced", ACTS, wire)
                kinds = [event["type"] for event in events]
                self.assertEqual(
                    sum(k in {"response.completed", "message_stop"} for k in kinds),
                    1,
                    kinds,
                )
                text = json.dumps(events)
                self.assertIn("call_2", text)
                self.assertNotIn("error", kinds)
                self.assertNotIn("hidden", text)

    def test_only_an_agent_under_way_is_read(self) -> None:
        self.assertTrue(api_continue.under_way(asked()))
        for other in (
            asked([AT_WORK[0]]),
            asked([*AT_WORK, {"role": "user", "content": "Thanks."}]),
            asked(tool_choice="none"),
            asked(tools=[], tool_choice="none"),
            asked(response_format={"type": "json_object"}),
        ):
            self.assertFalse(api_continue.under_way(other))

    def test_off_unless_the_instance_says_so(self) -> None:
        with patch.dict(os.environ):
            os.environ.pop("ATLAS_API_CONTINUE", None)
            self.assertFalse(api_continue.enabled())
            os.environ["ATLAS_API_CONTINUE"] = "on"
            self.assertTrue(api_continue.enabled())


if __name__ == "__main__":
    unittest.main()
