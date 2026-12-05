"""A tool error from an MCP server reaches the model with its text (staging
2026-12-05: a documentation server's "repository not indexed" became
connector_unavailable and the model could not explain or correct)."""

from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import patch

from services.orchestrator.mcp_http import HTTP


class ToolErrors(unittest.IsolatedAsyncioTestCase):
    async def run_call(self, reply: dict[str, Any]) -> dict[str, Any]:
        answers = [
            dict(protocolVersion=None, capabilities={"tools": {}}),
            {},
            reply,
        ]

        async def post(self: HTTP, client: Any, body: dict[str, Any]) -> Any:
            return answers.pop(0)

        with (
            patch.object(HTTP, "post", post),
            patch("services.orchestrator.mcp_http.VERSION", None),
        ):
            return await HTTP("https://tools.example.org/mcp").exchange(
                "tools/call", dict(name="lookup", arguments={})
            )

    async def test_a_tool_error_keeps_its_text(self) -> None:
        text = [dict(type="text", text="Item not found: index it first.")]
        result = await self.run_call(dict(isError=True, content=text))
        self.assertEqual(result, dict(isError=True, content=text))

    async def test_a_malformed_tool_error_is_still_refused(self) -> None:
        with self.assertRaises(ValueError):
            await self.run_call(dict(isError=True, content=[dict(type="image")]))


if __name__ == "__main__":
    unittest.main()
