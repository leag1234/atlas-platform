"""A Work turn goes on when its stream's client leaves (production 2026-12-23).

The project page carries a Work turn's stream itself: changing project, a network
change or a closed screen cut it, the turn was cancelled with it, and the lease
recovery then reported "Work interrupted: execution lease expired". Only the
person's Stop ends a Work turn; any other turn still stops with its client.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.chat_stream import response
from services.orchestrator.interactions import Interaction
from services.orchestrator.stream_client import sink_context


def request(work: bool) -> ChatRequest:
    body: dict[str, Any] = {
        "stream": True,
        "atlas_ui": True,
        "ui_locale": "en-GB",
        "messages": [{"role": "user", "content": "Make the quarterly sheet."}],
    }
    if work:
        body.update(
            org_id=str(uuid4()),
            project_id=str(uuid4()),
            conversation_id=str(uuid4()),
            work_session_id=str(uuid4()),
            project_action="work",
        )
    return ChatRequest.model_validate(body)


class WorkOutlivesStream(unittest.IsolatedAsyncioTestCase):
    async def leave_early(self, work: bool) -> tuple[str, Path]:
        outcome = {"state": "running"}
        finished = asyncio.Event()

        async def provider(payload: ChatRequest, item: Interaction) -> None:
            stream = sink_context.get()
            assert stream is not None
            try:
                # More events than the stream's queue holds: nobody reads them.
                for words in range(1, 30):
                    await stream({"answer_progress": {"words": words}})
                    await asyncio.sleep(0.01)
                item.state, item.reponse = "done", "Sheet ready."
                outcome["state"] = "done"
            except asyncio.CancelledError:
                outcome["state"] = "cancelled"
                raise
            finally:
                finished.set()

        directory = Path(tempfile.mkdtemp())
        with patch.dict(
            os.environ,
            {
                "ATLAS_INTERACTION_DIR": str(directory),
                "ATLAS_STABLE": "1",
                "ATLAS_PROJECT_MODE": "1",
                "ATLAS_STABLE_PROJECT_WORK": "1",
            },
        ):
            body: AsyncGenerator[Any, None] = response(  # type: ignore[assignment]
                request(work), Interaction(), time.monotonic(), provider
            ).body_iterator
            await body.__anext__()
            await body.__anext__()
            await body.aclose()  # the client left
            await asyncio.wait_for(finished.wait(), 10)
            for _ in range(100):
                if any(directory.iterdir()):
                    break
                await asyncio.sleep(0.02)
        return outcome["state"], directory

    async def test_a_work_turn_finishes_and_is_recorded(self) -> None:
        state, directory = await self.leave_early(work=True)
        self.assertEqual(state, "done")
        self.assertTrue(any(directory.iterdir()))

    async def test_any_other_turn_stops_with_its_client(self) -> None:
        state, _ = await self.leave_early(work=False)
        self.assertEqual(state, "cancelled")


if __name__ == "__main__":
    unittest.main()
