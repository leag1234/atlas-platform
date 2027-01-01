"""What a member has going on, read from the stored state of a real database,
and a stored command run as a project turn. Fictional data."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from packages.profiles import PROFILES
from services.orchestrator import slash_commands
from services.retrieval.project_activity import STALL, clock, situation
from services.retrieval.project_identity import ProjectError
from test_project_conversations import ProjectConversationTests
import own_tests


class ActivityTests(ProjectConversationTests):
    def activity(self, role: str = "viewer") -> list[dict[str, Any]]:
        response = self.request("GET", f"/api/atlas/orgs/{self.org}/activity", role)
        self.assertEqual(response.status_code, 200, response.text)
        return list(response.json()["activity"])

    def later(self, **after: float) -> list[dict[str, Any]]:
        moment = clock() + timedelta(**after)
        with patch("services.retrieval.project_activity.clock", return_value=moment):
            return self.activity()

    def test_a_running_turn_then_a_silent_one(self) -> None:
        self.assertEqual(self.activity(), [])
        self.assertEqual(self.begin(key="turn").status_code, 201)
        (row,) = self.activity()
        self.assertEqual(row["title"], "Compare reports")
        self.assertEqual(row["project_name"], "Shared workspace")
        self.assertEqual((row["turn_id"], row["situation"]), (self.turn_id, "moving"))
        self.assertNotIn("What changed?", json.dumps(row))
        silent = STALL.total_seconds() + 1
        self.assertEqual(self.later(seconds=silent)[0]["situation"], "stalled")
        self.assertEqual(self.later(hours=30), [])

    def test_only_the_member_s_own_turns(self) -> None:
        self.begin(key="turn")
        for role in ("owner", "editor", "ungranted"):
            self.assertEqual(self.activity(role), [], role)

    def test_an_ended_turn(self) -> None:
        self.begin(key="turn")
        finished = self.broker("finish", self.finish_body(), key="turn")
        self.assertEqual(finished.status_code, 200, finished.text)
        (row,) = self.activity()
        self.assertEqual((row["situation"], row["cost_eur"]), ("finished", 0.02))

    def test_a_turn_that_ends_on_a_question_waits_for_the_person(self) -> None:
        self.begin(key="turn")
        body = dict(self.finish_body(), awaits_reply=True)
        reply = self.broker("finish", body, key="turn")
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertIs(reply.json()["awaits_reply"], True)
        (row,) = self.activity()
        self.assertEqual((row["situation"], row["awaits_reply"]), ("finished", True))

    def test_a_failure_keeps_its_reason(self) -> None:
        self.begin(key="turn")
        body = dict(
            self.finish_body(),
            state="failed",
            content_refs=[],
            error=ProjectError(
                429,
                "quota_exceeded",
                measurements=[dict(measured=4, limit=3, unit="files")],
            ).body,
        )
        reply = self.broker("finish", body, key="turn")
        self.assertEqual(reply.status_code, 200, reply.text)
        (row,) = self.activity()
        self.assertEqual((row["error"], row["limited"]), ("quota_exceeded", True))
        self.assertEqual(row["situation"], "over_budget")

    def test_a_ceiling_of_the_turn_is_told_from_a_fault(self) -> None:
        from services.orchestrator.project_transcript import work_error

        steps = dict(measured="40", limit="40", unit="steps")
        for number, (category, limited) in enumerate(
            (
                ("repeated_failure", False),
                ("tool_error", False),
                ("step_limit", True),
                # Nothing was delivered because the ceiling came first.
                ("result_failed", True),
            )
        ):
            key, self.turn_id = f"turn-{number}", str(uuid4())
            self.begin(key=key)
            body = dict(
                self.finish_body(),
                state="failed",
                content_refs=[],
                error=work_error(dict(steps, category=category), "It stopped."),
            )
            reply = self.broker("finish", body, key=key)
            self.assertEqual(reply.status_code, 200, reply.text)
            row = self.activity()[0]
            self.assertEqual(
                (row["error"], row["limited"], row["situation"]),
                ("invalid_request", limited, "failed"),
            )

    def test_situations(self) -> None:
        now = clock()
        base: dict[str, Any] = dict(
            waiting=[],
            state="running",
            progress_at=now.isoformat(),
            error=None,
            cost_eur=0,
            cap_eur=1.0,
        )
        for changes, expected in (
            ({}, "moving"),
            (dict(progress_at=(now - 2 * STALL).isoformat()), "stalled"),
            (dict(waiting=[dict(id="a")]), "waiting"),
            (dict(state="completed"), "finished"),
            (dict(state="cancelled"), "stopped"),
            (dict(state="failed", error="interrupted"), "failed"),
            (dict(state="failed", error="interrupted", cost_eur=0.99), "over_budget"),
            (dict(state="failed", error="budget_exceeded"), "over_budget"),
            (dict(state="failed", cap_eur=None), "failed"),
        ):
            with self.subTest(expected, **changes):
                self.assertEqual(situation({**base, **changes}, now), expected)

    def turn(self, words: str) -> tuple[Any, Any]:
        """One project turn through the real broker, any model call an error."""
        from services.orchestrator.chat_schema import ChatRequest
        from services.orchestrator.interactions import Interaction
        from services.orchestrator.model import GatewayModel
        from services.orchestrator.project_transcript import process_scoped_project

        request = ChatRequest.model_validate(
            dict(
                self.payload(ui_locale="en"),
                messages=[dict(role="user", content=words)],
                model=PROFILES[0],
            )
        )
        request._project_subject, request._transcript_key = "viewer", str(uuid4())
        item = Interaction()

        async def call(
            operation: str, body: dict[str, Any], key: str | None = None
        ) -> dict[str, Any]:
            reply = self.broker(operation, body, key=key)
            if reply.status_code not in (200, 201):
                raise ProjectError(reply.status_code, reply.json()["error"])
            return dict(reply.json())

        async def activity(subject: str) -> list[tuple[str, dict[str, Any]]]:
            path = f"/api/atlas/orgs/{self.org}/activity"
            return [(self.org, self.request("GET", path, subject).json())]

        with (
            patch(
                "services.orchestrator.project_transcript.TranscriptBroker.call",
                side_effect=call,
            ),
            patch.object(slash_commands, "member_activity", activity),
            patch.object(
                slash_commands,
                "spending",
                AsyncMock(return_value=(Decimal("0.5"), Decimal(5))),
            ),
            patch.object(
                GatewayModel, "connect", AsyncMock(side_effect=AssertionError)
            ) as model,
            patch("services.orchestrator.session_updates.schedule") as afterwards,
        ):
            asyncio.run(process_scoped_project(request, item))
        model.assert_not_awaited()
        afterwards.assert_not_called()
        return request, item

    def test_status_is_a_turn_without_work_or_model(self) -> None:
        _, item = self.turn("/status")
        self.assertEqual((item.state, item.cout_eur), ("done", 0))
        # Nothing else happened: the turn that answers does not count itself.
        self.assertIn("Nothing is running", item.reponse)
        self.assertEqual(self.activity(), [])
        self.assertIn("**Status**", item.reponse)
        self.assertIn("Spent today: €0.50 of €5.00", item.reponse)
        turns = self.request(
            "GET",
            self.project_path() + f"/conversations/{self.conversation}/turns",
            "viewer",
        ).json()["items"]
        self.assertEqual([turn["state"] for turn in turns], ["completed"])
        self.assertEqual(turns[0]["action"], "chat")
        texts = [ref["text"] for ref in turns[0]["content_refs"]]
        self.assertEqual(texts, ["/status", item.reponse])

    def test_a_read_does_not_hide_the_work_before_it(self) -> None:
        self.begin(key="turn")
        self.broker("finish", self.finish_body(), key="turn")
        for words in ("/status", "/connections\nplease", "/schedule"):
            command = slash_commands.parse(words)
            self.assertTrue(command and command.stored)
            with patch.object(
                slash_commands, "stored_answer", AsyncMock(return_value="Read.")
            ):
                self.turn(words)
        (row,) = self.activity()
        self.assertEqual(row["turn_id"], self.turn_id)


load_tests = own_tests.only_own(__name__)

if __name__ == "__main__":
    import unittest

    unittest.main()
