"""Connector scope of an ordinary chat turn (staging 2026-12-05: with connectors on,
every turn from the interface backend was refused as a cross-origin browser call)."""

from __future__ import annotations

import os
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

from services.orchestrator import connectors
from services.orchestrator.chat_schema import ChatRequest
from services.retrieval.project_identity import ProjectError

ORG = "6f1d2c3b-0000-4000-8000-000000000001"


def request(headers: dict[str, str]) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "scheme": "http",
        "server": ("127.0.0.1", 8220),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "query_string": b"",
    }
    return Request(scope)


def payload() -> ChatRequest:
    return ChatRequest.model_validate(
        {"model": "atlas-qwen", "messages": [{"role": "user", "content": "hello"}]}
    )


class ChatScope(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {"ATLAS_MCP_CONNECTORS": "1"})
        environment.start()
        self.addCleanup(environment.stop)

    async def test_the_interface_backend_is_not_a_browser(self) -> None:
        identity = AsyncMock(return_value={"memberships": [{"org_id": ORG}]})
        chat = payload()
        with patch.object(connectors, "broker_identity", identity):
            await connectors.authenticate(
                request({"X-OpenWebUI-User-Email": "ada@example.org"}), chat
            )
        self.assertEqual(chat._connector_scope["subject"], "ada@example.org")
        self.assertEqual(chat._connector_scope["org"], ORG)

    async def test_a_turn_without_a_member_goes_on_without_connectors(self) -> None:
        for headers in ({}, {"X-OpenWebUI-User-Email": "probe@service.invalid"}):
            with self.subTest(headers=headers):
                chat = payload()
                refused = AsyncMock(side_effect=ProjectError(403, "not_a_member"))
                with patch.object(connectors, "broker_identity", refused):
                    await connectors.authenticate(request(headers), chat)
                self.assertFalse(getattr(chat, "_connector_scope", None))

    async def test_a_foreign_browser_origin_is_still_refused(self) -> None:
        with self.assertRaises(ProjectError):
            await connectors.authenticate(
                request(
                    {
                        "Origin": "https://elsewhere.example",
                        "Sec-Fetch-Site": "cross-site",
                    }
                ),
                payload(),
            )


if __name__ == "__main__":
    unittest.main()
