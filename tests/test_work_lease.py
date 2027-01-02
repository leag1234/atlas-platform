import asyncio
import unittest
from typing import Any
from unittest.mock import patch

from services.orchestrator import work_lease
from services.orchestrator.code_api import ExecutionBroker
from services.orchestrator.code_mode import WorkExecution
from services.retrieval.project_identity import ProjectError

SESSION = dict(id="session", workspace_id="room", lease=dict(generation=1))
QUIET = ProjectError(503, "dependency_unavailable")
STOPPED = ProjectError(409, "session_busy")


class Broker:
    """Answers each question with what comes next; the last answer stays."""

    def __init__(self, *answers: Any) -> None:
        self.answers, self.asked = list(answers), 0

    async def call(self, operation: str, data: dict[str, Any]) -> dict[str, Any]:
        self.asked += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)


class WorkLeaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for name, value in (
            ("HELD_SECONDS", 0.1),
            ("EVERY_SECONDS", 0.01),
            ("AGAIN_SECONDS", 0.01),
        ):
            change = patch.object(work_lease, name, value)
            change.start()
            self.addCleanup(change.stop)

    async def turn(self, *answers: Any) -> tuple[bool, bool, int]:
        """Whether the turn was cut, whether its session was lost, questions asked."""
        broker = Broker(*answers)
        lease = work_lease.Renewal(WorkExecution(broker, SESSION, "request"))
        turn = asyncio.create_task(asyncio.sleep(0.3))
        renewal = asyncio.create_task(lease.keep(turn))
        await asyncio.wait([turn])
        renewal.cancel()
        await asyncio.gather(renewal, return_exceptions=True)
        return turn.cancelled(), lease.lost, broker.asked

    async def test_a_session_lost_to_a_failure_is_not_a_stop(self) -> None:
        self.assertEqual((await self.turn({}, {}))[:2], (False, False))
        for quiet in (QUIET, OSError("gone"), TimeoutError()):
            self.assertEqual((await self.turn({}, quiet))[:2], (True, True))
        # It ran out while nobody answered, and is refused since.
        with patch.object(work_lease, "HELD_SECONDS", 0.0):
            self.assertEqual((await self.turn({}, STOPPED))[:2], (True, True))

    async def test_a_person_stops_the_turn_at_once(self) -> None:
        self.assertEqual(await self.turn({}, STOPPED), (True, False, 2))

    async def test_a_call_without_an_answer_is_put_again(self) -> None:
        keys: list[str] = []
        answers: list[Any] = []

        async def once(
            broker: Any, operation: str, data: dict[str, Any], key: str
        ) -> dict[str, Any]:
            keys.append(key)
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(answer, Exception):
                raise answer
            return dict(answer)

        broker = ExecutionBroker("person", "org", "project")
        with (
            patch.object(ExecutionBroker, "_call", once),
            patch.object(ExecutionBroker, "again_seconds", 0.1),
        ):
            for operation, given, tries in (
                ("turn", [QUIET, QUIET, {}], 3),
                ("work-events", [QUIET, {}], 2),
                ("turn", [STOPPED], 1),
                # These are resumed in their own way.
                ("forge", [QUIET], 1),
                ("decisions", [QUIET], 1),
            ):
                keys.clear()
                answers[:] = given
                if given[-1]:
                    with self.assertRaises(ProjectError):
                        await broker.call(operation, {})
                else:
                    self.assertEqual(await broker.call(operation, {}), {})
                self.assertEqual(len(keys), tries, operation)
                # The store answers a known key again and does nothing twice.
                self.assertEqual(len(set(keys)), 1)
            answers[:] = [QUIET]
            with self.assertRaises(ProjectError):
                await broker.call("turn", {}, "mine")
            self.assertEqual(keys[-1], "mine")


if __name__ == "__main__":
    unittest.main()
