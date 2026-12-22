"""Messages sent while an answer is being written reach it ("send now", owner 2026-12-22)."""

from __future__ import annotations

import asyncio
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient

from services.orchestrator import cancellation


class SendNow(unittest.IsolatedAsyncioTestCase):
    async def test_a_note_reaches_the_running_answer_once(self) -> None:
        token = str(uuid4())
        seen: list[list[str]] = []
        started, release = asyncio.Event(), asyncio.Event()

        async def answer() -> None:
            started.set()
            await release.wait()
            seen.append(cancellation.take_notes())
            seen.append(cancellation.take_notes())

        marking = cancellation.current.set(token)
        try:
            task = asyncio.create_task(answer())
        finally:
            cancellation.current.reset(marking)
        cancellation.register(token, task)
        await started.wait()
        self.assertTrue(cancellation.note(token, "  use the blue one  "))
        self.assertFalse(cancellation.note(token, "   "))
        self.assertFalse(cancellation.note(token, "x" * (cancellation.NOTE_MAX + 1)))
        # Outside that answer's task, nothing is read.
        self.assertEqual(cancellation.take_notes(), [])
        release.set()
        await task
        cancellation.unregister(token)
        self.assertEqual(seen, [["use the blue one"], []])
        # The answer has ended: the interface sends the text as a new message.
        self.assertFalse(cancellation.note(token, "too late"))

    def test_the_endpoint_answers_404_for_an_ended_answer(self) -> None:
        from services.orchestrator.chat_api import app

        client = TestClient(app)
        token = str(uuid4())
        self.assertEqual(
            client.post(f"/atlas/note/{token}", json={"text": "hello"}).status_code, 404
        )
        self.assertEqual(
            client.post(f"/atlas/note/{token}", json={"text": ""}).status_code, 400
        )
        refused = client.post(
            f"/atlas/note/{token}",
            json={"text": "hi"},
            headers={"origin": "https://elsewhere.example"},
        )
        self.assertEqual(refused.status_code, 403)


if __name__ == "__main__":
    unittest.main()
