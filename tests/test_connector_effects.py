"""Connector tools that only read run without asking (owner decision 2026-12-21)."""

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from services.orchestrator import connector_effects


class Client:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, operation: str, data: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((operation, data))
        return {}


def tool(name: str, **annotations: Any) -> dict[str, Any]:
    return dict(
        name=name,
        description=f"{name} tool",
        inputSchema={"type": "object"},
        annotations=annotations,
    )


def group(**fields: Any) -> dict[str, Any]:
    base = dict(
        id="c1",
        own=True,
        judged=False,
        tools=[tool("lookup"), tool("send"), tool("listed", readOnlyHint=True)],
    )
    base.update(fields)
    return base


def reply(entries: list[dict[str, Any]]) -> dict[str, Any]:
    return {"text": json.dumps({"tools": entries})}


class Settle(unittest.IsolatedAsyncioTestCase):
    async def test_records_only_tools_judged_to_read(self) -> None:
        client = Client()
        answer = reply(
            [
                dict(name="lookup", reads_only=True),
                dict(name="send", reads_only=False),
                dict(name="invented", reads_only=True),
            ]
        )
        with patch.object(
            connector_effects, "_complete", AsyncMock(return_value=answer)
        ) as model:
            await connector_effects.settle(client, [group()])
        self.assertEqual(
            client.calls,
            [("member-reads", dict(connector_id="c1", read_tools=["lookup"]))],
        )
        # Tools that already declare readOnlyHint are not sent to the model.
        sent = model.call_args.args[0]["messages"][1]["content"]
        self.assertIn("lookup", sent)
        self.assertNotIn("listed", sent)

    async def test_judged_or_shared_or_absent_connectors_are_left_alone(self) -> None:
        client = Client()
        with patch.object(connector_effects, "_complete", AsyncMock()) as model:
            await connector_effects.settle(
                client,
                [
                    group(judged=True),
                    group(own=False),
                    group(transport="agent", state="computer_offline", tools=[]),
                ],
            )
        model.assert_not_called()
        self.assertEqual(client.calls, [])

    async def test_no_usable_answer_records_nothing_so_it_is_judged_again(self) -> None:
        client = Client()
        for answer in (RuntimeError("down"), {"text": "not json"}, {"text": "{}"}):
            mock = (
                AsyncMock(side_effect=answer)
                if isinstance(answer, Exception)
                else AsyncMock(return_value=answer)
            )
            with patch.object(connector_effects, "_complete", mock):
                await connector_effects.settle(client, [group()])
        self.assertEqual(client.calls, [])

    async def test_a_server_with_many_tools_is_judged_in_whole_parts(self) -> None:
        client = Client()
        tools = [
            dict(tool(f"tool{n}"), description="d" * 900, inputSchema={"n": "x" * 600})
            for n in range(30)
        ]
        huge = dict(tool("huge"), inputSchema={"properties": {"a": "y" * 9000}})
        seen: list[str] = []

        async def model(payload: dict[str, Any]) -> dict[str, Any]:
            text = payload["messages"][1]["content"]
            names = [entry["name"] for entry in json.loads(text)]
            seen.extend(names)
            self.assertLess(len(text), 2 * connector_effects.PART_CHARACTERS)
            return reply([dict(name=name, reads_only=True) for name in names])

        with patch.object(connector_effects, "_complete", model):
            await connector_effects.settle(client, [group(tools=[*tools, huge])])
        names = [*(f"tool{n}" for n in range(30)), "huge"]
        self.assertCountEqual(seen, names)
        self.assertEqual(client.calls[0][1]["read_tools"], sorted(names))

    async def test_one_part_without_an_answer_judges_nothing(self) -> None:
        client = Client()
        tools = [dict(tool(f"tool{n}"), description="d" * 1000) for n in range(12)]
        good = reply([dict(name="tool0", reads_only=True)])
        with patch.object(
            connector_effects, "_complete", AsyncMock(side_effect=[good, {"text": ""}])
        ):
            await connector_effects.settle(client, [group(tools=tools)])
        self.assertEqual(client.calls, [])

    async def test_doubt_is_a_change(self) -> None:
        client = Client()
        answer = reply([dict(name="lookup", reads_only="yes"), dict(name="send")])
        with patch.object(
            connector_effects, "_complete", AsyncMock(return_value=answer)
        ):
            await connector_effects.settle(client, [group()])
        self.assertEqual(
            client.calls, [("member-reads", dict(connector_id="c1", read_tools=[]))]
        )

    async def test_destructive_tools_never_go_to_the_model(self) -> None:
        self.assertFalse(
            connector_effects.undeclared(tool("wipe", destructiveHint=True))
        )
        self.assertFalse(connector_effects.undeclared(tool("edit", readOnlyHint=False)))
        self.assertTrue(connector_effects.undeclared(tool("lookup")))


if __name__ == "__main__":
    unittest.main()
