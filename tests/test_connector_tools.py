"""Conversation setup tools for a member's own MCP connectors."""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from services.orchestrator import connector_tools


class Client:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, operation: str, data: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((operation, data))
        return self.responses.pop(0)


class Tools(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.client = Client([])
        self.tools = SimpleNamespace(
            connectors=SimpleNamespace(client=self.client), daily_lang="fr"
        )
        self.environment = patch.dict(os.environ, {"ATLAS_MCP_CONNECTORS": "1"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    async def test_add_discovers_and_never_returns_the_token(self) -> None:
        uuid = patch("services.orchestrator.connector_tools.uuid4", return_value="id")
        uuid.start()
        self.addCleanup(uuid.stop)
        self.client.responses = [
            dict(id="id", name="Search", kind="personal"),
            dict(state="connected"),
            dict(
                connectors=[
                    dict(
                        id="id",
                        name="Search",
                        kind="personal",
                        tools=[dict(name="find"), dict(name="publish")],
                    )
                ]
            ),
        ]
        result = await connector_tools.execute(
            self.tools,
            "connector_add",
            '{"name":"Search","url":"https://example.org/mcp","auth":"token","token":"private-token"}',
        )
        self.assertEqual(result["tools"], ["find", "publish"])
        self.assertEqual(result["state"], "connected")
        self.assertNotIn("private-token", str(result))
        self.assertEqual(
            self.client.calls[1],
            (
                "connect-token",
                dict(connector_id=result["connector_id"], token="private-token"),
            ),
        )

    async def test_add_oauth_returns_the_authorization_link(self) -> None:
        self.client.responses = [
            dict(id="id", name="Account", kind="personal"),
            dict(authorization_url="https://example.org/authorize"),
        ]
        result = await connector_tools.execute(
            self.tools,
            "connector_add",
            '{"name":"Account","url":"https://example.org/mcp","auth":"oauth","client_id":"client","redirect_uri":"https://example.org/callback"}',
        )
        self.assertEqual(result["authorization_url"], "https://example.org/authorize")
        self.assertEqual(result["state"], "awaiting_sign_in")

    async def test_a_refused_token_leaves_no_connector_behind(self) -> None:
        uuid = patch("services.orchestrator.connector_tools.uuid4", return_value="id")
        uuid.start()
        self.addCleanup(uuid.stop)
        self.client.responses = [
            dict(id="id", name="Notes", kind="personal"),
            dict(state="failed"),
            dict(state="forgotten", name="Notes"),
        ]
        result = await connector_tools.execute(
            self.tools,
            "connector_add",
            '{"name":"Notes","url":"https://example.net/mcp","auth":"token","token":"wrong"}',
        )
        self.assertEqual(result["error"], "connector_token_refused")
        self.assertEqual(
            self.client.calls[-1], ("member-forget", dict(connector_id="id"))
        )

    async def test_list_and_forget_use_personal_connectors(self) -> None:
        self.client.responses = [
            dict(
                connectors=[
                    dict(
                        id="id",
                        name="Search",
                        kind="personal",
                        tools=[dict(name="find")],
                    ),
                    dict(id="shared", name="Shared", kind="shared", tools=[]),
                ]
            ),
            dict(state="forgotten", name="Search"),
        ]
        listed = await connector_tools.execute(self.tools, "connector_list", "{}")
        self.assertEqual(
            listed["connectors"],
            [dict(connector_id="id", name="Search", tools=["find"])],
        )
        forgotten = await connector_tools.execute(
            self.tools,
            "connector_forget",
            '{"connector_id":"id","confirmed":true}',
        )
        self.assertEqual(forgotten["state"], "forgotten")
        self.assertEqual(
            self.client.calls[-1], ("member-forget", dict(connector_id="id"))
        )


if __name__ == "__main__":
    unittest.main()
