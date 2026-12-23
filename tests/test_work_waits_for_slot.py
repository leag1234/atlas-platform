"""A Work task waits for a free task slot instead of failing (staging 357)."""

from __future__ import annotations

import asyncio
import unittest
from typing import Any
from unittest import mock

from services.orchestrator import code_mode
from services.retrieval.project_identity import ProjectError
from services.retrieval.project_policy import quota


def full(resource: str = "concurrent_jobs") -> ProjectError:
    try:
        quota(resource, 5, 4)
    except ProjectError as exc:
        return exc
    raise AssertionError("no refusal")


class Broker:
    def __init__(self, refusals: list[Exception]) -> None:
        self.refusals = refusals
        self.calls = 0

    async def call(self, operation: str, data: dict[str, Any]) -> Any:
        self.calls += 1
        if self.refusals:
            raise self.refusals.pop(0)
        return {"session": {"id": data["session_id"]}}


class WaitsForSlot(unittest.TestCase):
    def acquire(self, broker: Broker) -> Any:
        with (
            mock.patch.object(code_mode, "SLOT_POLL_SECONDS", 0.01),
            mock.patch.object(code_mode, "SLOT_WAIT_SECONDS", 0.05),
        ):
            return asyncio.run(code_mode.acquire_when_free(broker, {"session_id": "s"}))

    def test_a_full_set_of_task_slots_is_waited_for(self) -> None:
        broker = Broker([full(), full()])
        self.assertEqual(self.acquire(broker), {"session": {"id": "s"}})
        self.assertEqual(broker.calls, 3)

    def test_the_wait_has_an_end(self) -> None:
        with self.assertRaises(ProjectError):
            self.acquire(Broker([full()] * 50))

    def test_other_refusals_are_not_waited_for(self) -> None:
        for refusal in (full("upload_count"), ProjectError(409, "session_busy")):
            broker = Broker([refusal])
            with self.assertRaises(ProjectError):
                self.acquire(broker)
            self.assertEqual(broker.calls, 1)


if __name__ == "__main__":
    unittest.main()
