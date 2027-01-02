import asyncio
import unittest
from typing import Any
from unittest.mock import patch

from services.orchestrator import work_lease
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

    async def test_one_unanswered_renewal_does_not_stop_the_turn(self) -> None:
        for quiet in (QUIET, OSError("gone"), TimeoutError()):
            cut, lost, asked = await self.turn({}, quiet, quiet, {})
            self.assertEqual((cut, lost), (False, False))
            self.assertGreater(asked, 4)

    async def test_a_session_lost_to_a_failure_is_not_a_stop(self) -> None:
        self.assertEqual((await self.turn({}, QUIET))[:2], (True, True))
        # It ran out while nobody answered.
        self.assertEqual((await self.turn({}, QUIET, STOPPED))[:2], (True, True))

    async def test_a_person_stops_the_turn_at_once(self) -> None:
        self.assertEqual(await self.turn({}, STOPPED), (True, False, 2))

    async def test_a_check_without_an_answer_is_put_again(self) -> None:
        broker = Broker(QUIET, QUIET, dict(cleanup_required=False))
        await WorkExecution(broker, SESSION, "request").check()
        self.assertEqual(broker.asked, 3)
        for refusal, most in ((STOPPED, 1), (QUIET, 50)):
            broker = Broker(refusal)
            with self.assertRaises(ProjectError):
                await WorkExecution(broker, SESSION, "request").check()
            self.assertLessEqual(broker.asked, most)
        # What changes something is never done twice.
        broker = Broker(QUIET, {})
        with self.assertRaises(ProjectError):
            await WorkExecution(broker, SESSION, "request").turn("release")
        self.assertEqual(broker.asked, 1)


if __name__ == "__main__":
    unittest.main()
