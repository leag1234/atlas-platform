"""The result of a tool stays right after the call it answers when the layers of a
project conversation are put in order. Invented conversation."""

from __future__ import annotations

import json
import unittest
from typing import Any

from packages import context_usage, tool_results
from services.orchestrator.loop import Call
from services.orchestrator.result_references import ResultReferences
from services.orchestrator.session_context import SessionContext, component

Messages = list[dict[str, object]]


class Broker:
    async def call(self, *_: object) -> dict[str, Any]:
        return {"cleared": [], "events": []}


class ToolResultOrderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.parts = context_usage.parts.set({})

    def tearDown(self) -> None:
        context_usage.parts.reset(self.parts)

    async def called(self, *names: str) -> Messages:
        """A turn that calls these tools one after the other, its messages put in
        order before each call to the model."""
        context = SessionContext(
            Broker(), {"context": {"session_state": {}}, "turn": {"id": "t"}}, []
        )
        references = ResultReferences(Broker(), "conversation", "turn")
        messages: Messages = [{"role": "system", "content": "Rules."}]
        for layer, value in (
            ("document_passages", {"passages": ["tide table"]}),
            ("session_state", {"goal": "a tide poster"}),
        ):
            message = component(layer, value)
            messages.append({"role": message.role, "content": message.content})
        messages.append({"role": "user", "content": "Draw the poster."})
        await context.prepare(messages, [], None)
        for number, name in enumerate(names):
            call = Call(f"call-{number}", name, "{}")
            function = {"name": name, "arguments": "{}"}
            messages.append(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": call.id, "type": "function", "function": function}
                    ],
                }
            )
            await references.retain(call, {"done": number}, messages)
            await context.prepare(messages, [], None)
        return messages

    async def test_every_result_follows_its_call(self) -> None:
        names = [*sorted(tool_results.PROTECTED), "publish_document", "update_plan"]
        messages = await self.called(*names)
        calls = [i for i, m in enumerate(messages) if m.get("tool_calls")]
        self.assertEqual(len(calls), len(names))
        for number, index in enumerate(calls):
            answer = messages[index + 1]
            self.assertEqual(answer["role"], "tool", names[number])
            self.assertEqual(answer["tool_call_id"], f"call-{number}")
            self.assertIn(json.dumps({"done": number})[1:-1], str(answer["content"]))

    async def test_what_is_no_result_is_still_put_in_order(self) -> None:
        messages = await self.called("update_plan")
        said = [str(m["content"]) for m in messages]
        self.assertIn("a tide poster", said[1])
        self.assertIn("tide table", said[-2])
        self.assertEqual(said[-1], "Draw the poster.")


if __name__ == "__main__":
    unittest.main()
