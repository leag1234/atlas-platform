"""A Work event the project service cannot store never fails the turn, and a
limit's measurement is sent as the event contract carries it. The service of
these tests validates each event against the published contract, as the real
one does. All values are invented."""

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

from services.orchestrator.code_tools import WorkTools, event_lost, measurement
from services.retrieval.project_identity import ProjectError
from services.retrieval.project_work_contract import validate

STOPPED = "The work stopped at the limit of this turn."


def work_tools(refusal: ProjectError | None = None) -> tuple[WorkTools, list[Any]]:
    """Work tools on a project service that stores what the contract allows
    (or answers refusal to every event), and what it stored."""
    stored: list[Any] = []
    session, request = str(uuid4()), str(uuid4())

    async def call(operation: str, data: dict[str, Any]) -> dict[str, Any]:
        if refusal is not None:
            raise refusal
        validate("ExecutionEvents", data)
        stored.extend(data["progress"])
        return {"events": data["progress"]}

    execution = MagicMock()
    execution.session = {"id": session, "environment": None}
    execution.request_id = request
    execution.fence = Mock(
        return_value=dict(session_id=session, request_id=request, generation=1)
    )
    execution.broker.org, execution.broker.project = str(uuid4()), str(uuid4())
    execution.broker.call = AsyncMock(side_effect=call)
    return WorkTools(Mock(), execution), stored


class MeasurementTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_stop_of_the_loop_is_an_event_the_service_stores(self) -> None:
        # What loop.run records when it stops (record_limit): an amount of
        # money is text there, exact to the cent.
        stops: list[dict[str, Any]] = [
            {
                "kind": "wall_clock",
                "measured": 601.4,
                "limit": 600.0,
                "unit": "seconds",
            },
            {"kind": "cost", "measured": "0.8123", "limit": "0.80", "unit": "EUR"},
            {"kind": "model_calls", "measured": 41, "limit": 41, "unit": "calls"},
            {"kind": "tool_calls", "measured": 40, "limit": 40, "unit": "steps"},
            {
                "kind": "repeated_tool_failure",
                "measured": 5,
                "limit": 5,
                "unit": "calls",
            },
        ]
        tools, stored = work_tools()
        for stop in stops:
            with self.subTest(kind=stop["kind"]):
                await tools.emit(
                    "limit",
                    label="Turn stopped",
                    status="completed",
                    output={**stop, "detail": STOPPED},
                )
        self.assertEqual(len(stored), len(stops))
        self.assertEqual(
            [event["output"]["measurement"] for event in stored],
            [
                {"measured": 601.4, "limit": 600.0, "unit": "seconds"},
                {"measured": 0.8123, "limit": 0.8, "unit": "EUR"},
                {"measured": 41, "limit": 41, "unit": "calls"},
                {"measured": 40, "limit": 40, "unit": "calls"},
                {"measured": 5, "limit": 5, "unit": "calls"},
            ],
        )
        self.assertTrue(all(event["output"]["detail"] == STOPPED for event in stored))

    async def test_a_value_that_is_no_number_leaves_the_event_without_measurement(
        self,
    ) -> None:
        tools, stored = work_tools()
        for value in ("several", "-1", "nan", None, True):
            await tools.emit(
                "limit",
                label="Turn stopped",
                status="completed",
                output={"measured": value, "limit": 3, "unit": "calls"},
            )
        self.assertEqual(len(stored), 5)
        self.assertTrue(all("measurement" not in event["output"] for event in stored))

    def test_an_amount_given_as_text_is_a_number(self) -> None:
        self.assertEqual(
            measurement({"measured": "1.25", "limit": "1", "unit": "EUR"}),
            {"measured": 1.25, "limit": 1.0, "unit": "EUR"},
        )
        self.assertIsNone(measurement({"measured": "", "limit": 1, "unit": "EUR"}))


class ToolStepsTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_tool_that_lists_its_steps_is_an_event_the_service_stores(
        self,
    ) -> None:
        tools, stored = work_tools()
        steps = [{"click": "Book", "result": "ok"}, {"read": "#seats", "text": "3"}]
        await tools.emit(
            "tool",
            tool="use_app",
            label="use ferry.html",
            status="completed",
            output={"path": "ferry.html", "steps": steps},
        )
        await tools.emit("tool", tool="count", label="count", output={"steps": 4})
        self.assertEqual(len(stored), 2)
        self.assertNotIn("steps", stored[0]["output"])
        self.assertEqual(json.loads(stored[0]["output"]["tool_result"])["steps"], steps)
        self.assertEqual(stored[1]["output"]["steps"], 4)


class LostEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_event_the_contract_refuses_is_lost_and_the_turn_goes_on(
        self,
    ) -> None:
        tools, stored = work_tools()
        with self.assertLogs("services.orchestrator.code_tools", "WARNING") as logs:
            # A unit the contract does not know: the service answers 422.
            await tools.emit(
                "limit",
                label="Turn stopped",
                status="completed",
                output={
                    "measured": 7,
                    "limit": 5,
                    "unit": "furlongs",
                    "detail": STOPPED,
                },
            )
        self.assertEqual(stored, [])
        (line,) = logs.output
        self.assertEqual(
            json.loads(line[line.index("{") :]),
            {
                "event": "work_event_not_emitted",
                "type": "limit",
                "tool": None,
                "status": "completed",
                "code": "invalid_request",
                "http_status": 422,
            },
        )
        # Codes only: nothing of the event's content is logged.
        self.assertNotIn(STOPPED, line)
        # The next event of the turn is stored as usual.
        await tools.emit(
            "tool", tool="read_file", label="read notes.txt", status="completed"
        )
        self.assertEqual([event["type"] for event in stored], ["tool"])

    async def test_a_service_that_does_not_answer_loses_the_event_only(self) -> None:
        for refusal in (
            ProjectError(503, "dependency_unavailable"),
            ProjectError(413, "size_limit"),
        ):
            with self.subTest(status=refusal.status):
                tools, _ = work_tools(refusal)
                with self.assertLogs("services.orchestrator.code_tools", "WARNING"):
                    await tools.emit(
                        "tool",
                        tool="read_file",
                        label="read notes.txt",
                        status="completed",
                        output={},
                    )

    async def test_a_refusal_about_the_turn_itself_still_ends_it(self) -> None:
        # The lease is gone, the turn was cancelled, the project is not the
        # member's any more: the turn does not go on without its authority.
        for refusal in (
            ProjectError(409, "session_busy"),
            ProjectError(404, "not_found"),
            ProjectError(403, "permission_denied"),
            ProjectError(401, "unauthenticated"),
        ):
            with self.subTest(status=refusal.status):
                tools, _ = work_tools(refusal)
                with self.assertRaises(ProjectError) as raised:
                    await tools.emit(
                        "tool",
                        tool="read_file",
                        label="read notes.txt",
                        status="running",
                        output={},
                    )
                self.assertIs(raised.exception, refusal)

    def test_which_refusals_lose_one_event(self) -> None:
        self.assertEqual(
            [
                status
                for status in (401, 403, 404, 409, 413, 422, 429, 500, 503)
                if event_lost(status)
            ],
            [413, 422, 500, 503],
        )


if __name__ == "__main__":
    unittest.main()
