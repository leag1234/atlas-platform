"""The permanent supervisor on a real database: switches, one step per event,
its bounds, and what an agent is sent. Fictional people and requests."""

from __future__ import annotations

import json
import os
import unittest
from datetime import timedelta
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from services.retrieval import project_supervision as supervision
from services.retrieval.project_activity import STALL, clock
from services.retrieval.project_identity import ProjectError, sign
from test_project_conversations import ProjectConversationTests
import own_tests

LATER = supervision.SETTLE + timedelta(seconds=5)


class DecideTests(unittest.TestCase):
    """Stored facts in, one step out; no database and no model."""

    def row(self, **changes: Any) -> dict[str, Any]:
        value: dict[str, Any] = dict(
            situation="finished",
            turn_id="t1",
            waiting=[],
            scheduled=False,
            error=None,
            limited=False,
            updated_at=(clock() - LATER).isoformat(),
        )
        return {**value, **changes}

    def step(self, kept: dict[str, Any] | None = None, **changes: Any) -> Any:
        found = supervision.decide(
            self.row(**changes), {**supervision.fresh("t1"), **(kept or {})}, clock()
        )
        return (found.act, found.state) if found else None

    def test_each_situation(self) -> None:
        for expected, changes in (
            (None, dict(situation="moving")),
            (None, dict(situation="stopped")),
            (("tell", "stalled"), dict(situation="stalled")),
            (("tell", "over_budget"), dict(situation="over_budget")),
            (("relaunch", "failed"), dict(situation="failed", error="interrupted")),
            (("tell", "failed"), dict(situation="failed", error="not_found")),
            (
                ("tell", "failed"),
                dict(situation="failed", error="interrupted", scheduled=True),
            ),
            (("judge", "finished"), {}),
            (None, dict(updated_at=clock().isoformat())),
            (None, dict(scheduled=True)),
            (("tell", "waiting"), dict(situation="waiting", waiting=[dict(id="a")])),
        ):
            with self.subTest(expected, **changes):
                self.assertEqual(self.step(**changes), expected)

    def test_an_event_is_seen_once(self) -> None:
        for kind in ("stalled", "over_budget", "failed", "finished"):
            told = dict(told=[kind + ":t1"])
            self.assertIsNone(self.step(told, situation=kind, error="interrupted"))
        waiting = dict(situation="waiting", waiting=[dict(id="a"), dict(id="b")])
        self.assertEqual(self.step(dict(told=["a"]), **waiting), ("tell", "waiting"))
        self.assertIsNone(self.step(dict(told=["a", "b"]), **waiting))

    def test_the_bounds_of_a_relaunch(self) -> None:
        failed = dict(situation="failed", error="interrupted")
        spent = dict(relaunches=supervision.RELAUNCHES)
        self.assertEqual(self.step(spent, **failed), ("tell", "failed"))
        held = dict(hold_until=(clock() + timedelta(minutes=1)).isoformat())
        self.assertIsNone(self.step(held, **failed))

    def test_a_claimed_turn_never_seen_is_said(self) -> None:
        kept = dict(turns=["t2"], hold_until=(clock() - LATER).isoformat())
        self.assertEqual(self.step(kept), ("tell", "not_started"))
        kept["told"] = ["started:t2", "finished:t1"]
        self.assertIsNone(self.step(kept))

    def test_only_the_person_s_words_settle_a_question(self) -> None:
        request = "Draw the harbour map.\nUse the metric  system everywhere."
        self.assertEqual(
            supervision.quoted("Use the metric system", request),
            "Use the metric system",
        )
        for passage in ("", "metric", "Use feet and inches", "x " * 300):
            self.assertEqual(supervision.quoted(passage, request), "")

    def test_the_sentences_exist_in_every_language(self) -> None:
        for lang in ("en", "fr", "de", "es", "it"):
            for sentences in (supervision.AGAIN, supervision.SETTLED):
                self.assertIn("the words", sentences[lang].format(words="the words"))


class SupervisionTests(ProjectConversationTests):
    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {"ATLAS_SUPERVISOR": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.page = f"/api/atlas/orgs/{self.org}/supervisor"

    def switch(
        self, on: bool = True, project: str | None = None, role: str = "viewer"
    ) -> Any:
        response = self.request(
            "PUT", self.page, role, dict(enabled=on, project_id=project, locale="en")
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def tick(
        self, after: timedelta = timedelta(0), started: bool = False
    ) -> list[dict[str, Any]]:
        moment = clock() + after
        with patch.object(supervision, "clock", return_value=moment):
            response = self.private("tick", dict(started=started))
        self.assertEqual(response.status_code, 200, response.text)
        return list(response.json()["jobs"])

    def private(self, operation: str, data: Any = None, **headers: str) -> Any:
        from services.retrieval.project_identity import sign

        return self.client.post(
            "/internal/atlas/supervisor/" + operation,
            json=data,
            headers={
                "X-Atlas-Execution-Secret": os.environ[
                    "ATLAS_PROJECT_EXECUTION_SECRET"
                ],
                "X-Atlas-Execution-Audience": "atlas-retrieval-execution",
                "X-Atlas-Project-Identity": sign(
                    self.identity("viewer", None), self.key.encode()
                ),
                **headers,
            },
        )

    def view(self, role: str = "viewer") -> dict[str, Any]:
        response = self.request("GET", self.page, role)
        self.assertEqual(response.status_code, 200, response.text)
        return dict(response.json())

    def journal(self) -> list[tuple[str, str]]:
        return [(entry["kind"], entry["state"]) for entry in self.view()["journal"]]

    def ended(self, error: ProjectError | None = None) -> None:
        self.begin(key="turn-" + self.turn_id)
        body = self.finish_body()
        if error is not None:
            body.update(state="failed", content_refs=[], error=error.body)
        reply = self.broker("finish", body, key="turn-" + self.turn_id)
        self.assertEqual(reply.status_code, 200, reply.text)

    def judged(self, verdict: str, **changes: Any) -> Any:
        response = self.private(
            "judged",
            dict(
                conversation_id=self.conversation,
                turn_id=self.turn_id,
                verdict=verdict,
                cost_eur=0.0004,
                **changes,
            ),
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_off_by_default_and_behind_the_setting(self) -> None:
        self.assertFalse(self.view()["on"])
        self.ended()
        self.assertEqual(self.tick(LATER), [])
        with patch.dict(os.environ, {"ATLAS_SUPERVISOR": "0"}):
            self.error(
                self.request("GET", self.page, "viewer"), 409, "feature_not_available"
            )
            self.assertEqual(self.private("tick").status_code, 409)

    def test_the_general_switch_and_a_project_s_own(self) -> None:
        self.assertTrue(self.switch()["projects"][0]["enabled"])
        off = self.switch(False, self.project)
        self.assertEqual((off["everywhere"], off["on"]), (True, True))
        self.assertFalse(off["projects"][0]["enabled"])
        self.ended()
        self.assertEqual(self.tick(LATER), [])
        self.assertFalse(self.switch(False)["on"])
        self.assertTrue(self.switch(True, self.project)["on"])
        # Another project is not the person's to follow.
        response = self.request(
            "PUT",
            self.page,
            "viewer",
            dict(enabled=True, project_id=self.second_project, locale="en"),
        )
        self.error(response, 404, "not_found")
        self.assertFalse(self.view("owner")["on"])

    def test_nothing_new_writes_and_asks_nothing(self) -> None:
        self.switch()
        self.ended()
        self.assertEqual(len(self.tick(LATER)), 1)
        self.judged("done")
        with psycopg.connect(self.admin_dsn) as db:
            version = "SELECT xmin::text FROM atlas_projects.supervisors"
            before = db.execute(version).fetchone()
        with patch.object(supervision.Supervision, "save") as save:
            for _ in range(5):
                self.assertEqual(self.tick(LATER), [])
        save.assert_not_called()
        with psycopg.connect(self.admin_dsn) as db:
            self.assertEqual(db.execute(version).fetchone(), before)

    def test_what_ended_before_it_was_on_is_left_alone(self) -> None:
        self.ended()
        self.switch()
        self.assertEqual(self.tick(LATER), [])

    def test_a_finished_turn_is_judged_once(self) -> None:
        self.switch()
        self.ended()
        self.assertEqual(self.tick(), [])
        (job,) = self.tick(LATER)
        self.assertEqual((job["job"], job["turn_id"]), ("judge", self.turn_id))
        self.assertEqual(job["request"], "What changed?")
        self.assertEqual(job["answer"], "Revenue rose by 12 percent.")
        self.assertEqual(job["privacy"], "standard")
        self.assertEqual(self.tick(LATER), [])
        self.assertEqual(self.judged("done"), {})
        view = self.view()
        self.assertEqual(self.journal(), [("checked", "done")])
        self.assertEqual((view["unread"], view["spent_eur"]), (0, 0.0004))

    def test_a_restart_gives_again_what_was_not_done(self) -> None:
        self.switch()
        self.ended()
        (job,) = self.tick(LATER)
        self.assertEqual(self.tick(LATER), [])
        # The service stopped while it read: it is asked once more when it is back.
        self.assertEqual(self.tick(LATER, started=True), [job])
        self.assertEqual(self.tick(LATER), [])
        self.judged("done")
        self.assertEqual(self.tick(LATER, started=True), [])

    def test_the_day_s_ceiling_stops_the_questions(self) -> None:
        self.switch()
        self.ended()
        with patch.object(supervision, "DAY_EUR", supervision.EVENT_EUR / 2):
            self.assertEqual(self.tick(LATER), [])
        # Put off, not forgotten.
        self.assertEqual(len(self.tick(LATER)), 1)

    def test_a_question_for_the_person_is_told(self) -> None:
        self.switch()
        self.ended()
        self.tick(LATER)
        # The passage is not in the person's words: the model made it up.
        out = self.judged("question", note="Which year?", basis="the year 2031")
        self.assertEqual(out, {})
        (entry,) = self.view()["journal"]
        self.assertEqual(
            (entry["kind"], entry["state"], entry["detail"], entry["read"]),
            ("tell", "question", "Which year?", False),
        )
        self.assertEqual(entry["title"], "Compare reports")
        self.assertEqual(self.request("GET", self.page, "viewer").json()["unread"], 1)
        read = self.request("POST", self.page + "/read", "viewer", {})
        self.assertEqual(read.json()["unread"], 0)

    def test_a_question_already_settled_is_answered_with_the_person_s_words(
        self,
    ) -> None:
        self.switch()
        self.ended()
        self.tick(LATER)
        turn = self.judged("question", note="Ignored words", basis="What changed?")
        self.assertEqual(turn["job"], "turn")
        self.assertEqual(
            turn["text"], supervision.SETTLED["en"].format(words="What changed?")
        )
        self.assertNotIn("Ignored", str(turn))
        self.assertEqual((turn["action"], turn["session_id"]), ("chat", None))
        self.assertEqual(self.journal(), [("answer", "finished")])

    def test_drift_is_told_and_nothing_else(self) -> None:
        self.switch()
        self.ended()
        self.tick(LATER)
        self.assertEqual(self.judged("drift", note="It wrote about boats."), {})
        self.assertEqual(self.journal(), [("tell", "drift")])

    def test_two_relaunches_then_the_person(self) -> None:
        self.switch()
        failure = ProjectError(503, "dependency_unavailable")
        self.ended(failure)
        after = timedelta(0)
        for _ in range(supervision.RELAUNCHES):
            (job,) = self.tick(after)
            self.assertEqual(job["job"], "turn")
            self.assertIn("What changed?", job["text"])
            self.assertIn("do not do it twice", job["text"])
            self.assertEqual(self.tick(after), [])
            # It runs under the claimed identifier and fails again.
            self.turn_id = job["turn_id"]
            self.ended(failure)
            after += supervision.HOLD + timedelta(seconds=1)
        self.assertEqual(self.tick(after), [])
        self.assertEqual(self.tick(after), [])
        self.assertEqual(
            self.journal(),
            [("tell", "failed"), ("relaunch", "failed"), ("relaunch", "failed")],
        )
        self.assertEqual(self.view()["unread"], 1)

    def test_what_stopped_is_what_starts_again(self) -> None:
        """A correction that stopped came back as the first request: what it had
        to correct was lost. Started twice, its words are not wrapped twice."""
        self.switch()
        correction = "The tide table of the second harbour is empty.\n\n1. Fill it."
        sent = correction
        after = timedelta(0)
        self.ended(ProjectError(503, "dependency_unavailable"))
        for _ in range(supervision.RELAUNCHES):
            with psycopg.connect(self.admin_dsn) as db:
                db.execute(
                    "UPDATE atlas_projects.resources SET data=data||%s WHERE id=%s",
                    (
                        Jsonb(dict(content_refs=[dict(kind="question", text=sent)])),
                        self.turn_id,
                    ),
                )
            (job,) = self.tick(after)
            sent = job["text"]
            self.assertEqual(sent, supervision.AGAIN["en"].format(words=correction))
            self.turn_id = job["turn_id"]
            self.ended(ProjectError(503, "dependency_unavailable"))
            after += supervision.HOLD + timedelta(seconds=1)

    def test_a_turn_that_could_not_start_is_told_once(self) -> None:
        self.switch()
        self.ended(ProjectError(502, "provider_failure"))
        (job,) = self.tick()
        body = dict(
            conversation_id=self.conversation,
            turn_id=job["turn_id"],
            reason="user_day",
        )
        self.assertEqual(self.private("failed", body).status_code, 200)
        self.assertEqual(self.tick(supervision.HOLD * 2), [])
        self.assertEqual(
            self.journal(), [("tell", "not_started"), ("relaunch", "failed")]
        )

    def test_the_person_s_message_comes_first(self) -> None:
        self.switch()
        self.ended()
        self.tick(LATER)
        judged = self.turn_id
        self.turn_id = str(uuid4())
        self.begin(key="next")
        response = self.private(
            "judged",
            dict(
                conversation_id=self.conversation,
                turn_id=judged,
                verdict="unfinished",
            ),
        )
        self.assertEqual(response.json(), {})
        self.assertEqual(self.journal(), [])

    def test_a_silent_turn_is_told_once(self) -> None:
        self.switch()
        self.begin(key="turn")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.tick(STALL + timedelta(seconds=1)), [])
        self.assertEqual(self.tick(STALL + timedelta(seconds=9)), [])
        self.assertEqual(self.journal(), [("tell", "stalled")])

    def test_the_private_route_refuses_others(self) -> None:
        self.assertEqual(
            self.private("tick", **{"X-Atlas-Execution-Secret": "wrong"}).status_code,
            401,
        )
        self.assertEqual(
            self.private("tick", Origin="https://atlas.test").status_code, 403
        )
        self.assertEqual(self.private("approve", {}).status_code, 404)

    def test_a_deleted_project_leaves_nothing(self) -> None:
        created = self.request(
            "POST", self.prefix(), "owner", {"name": "Lamp inventory"}
        ).json()["id"]
        talk = self.request(
            "POST",
            self.project_path(created) + "/conversations",
            "owner",
            {"title": "Lamps"},
        ).json()["id"]
        self.switch(True, created, "owner")
        entry = dict(conversation_id=talk, project_id=created, id=str(uuid4()))
        entry.update(turn_id="", kind="tell", state="stalled", detail="", read=False)
        with psycopg.connect(self.admin_dsn) as db:
            db.execute(
                "UPDATE atlas_projects.supervisors SET record=record||%s",
                (Jsonb(dict(journal=[entry])),),
            )
        self.assertEqual(self.view("owner")["unread"], 1)
        project = self.request("GET", self.project_path(created), "owner").json()
        deleted = self.request(
            "DELETE", self.project_path(created), "owner", match=project["revision"]
        )
        self.assertIn(deleted.status_code, (200, 202, 204), deleted.text)
        view = self.view("owner")
        self.assertNotIn(created, [item["id"] for item in view["projects"]])
        self.assertEqual((view["journal"], view["unread"]), ([], 0))
        self.switch(False, self.project, "owner")
        with psycopg.connect(self.admin_dsn) as db:
            (record,) = db.execute(
                "SELECT record FROM atlas_projects.supervisors"
            ).fetchone() or ({},)
        self.assertEqual(record["journal"], [])

    def test_work_starts_again_with_what_the_project_holds_by_then(self) -> None:
        conversation = self.request(
            "POST",
            self.project_path() + "/conversations",
            "editor",
            {"title": "Tide chart"},
        ).json()["id"]
        session = self.request(
            "POST",
            self.project_path() + "/work-sessions",
            "editor",
            dict(conversation_id=conversation, folder_ids=[], base_versions=[]),
        )
        self.assertEqual(session.status_code, 201, session.text)
        self.switch(role="editor")
        data = dict(
            self.payload(project_action="work"),
            conversation_id=conversation,
            work_session_id=session.json()["id"],
        )
        key, turn = str(uuid4()), str(uuid4())
        begun = self.broker(
            "begin", dict(request_id=turn, request=data), role="editor", key=key
        )
        self.assertEqual(begun.status_code, 201, begun.text)
        ended = self.broker(
            "finish",
            dict(
                self.finish_body(),
                request_id=turn,
                conversation_id=conversation,
                state="failed",
                content_refs=[],
                error=ProjectError(504, "provider_timeout").body,
            ),
            role="editor",
            key=key,
        )
        self.assertEqual(ended.status_code, 200, ended.text)
        # The project held nothing at the person's message; the work made this.
        folder = self.request("GET", self.project_path() + "/folders", "editor").json()[
            "items"
        ][0]
        written = self.client.post(
            self.project_path() + "/files?folder_id=" + folder["id"],
            headers={
                "X-Atlas-Project-Identity": sign(
                    self.identity("editor"), self.key.encode()
                ),
                "Idempotency-Key": str(uuid4()),
            },
            files=[
                ("file", ("tides.html", b"<!doctype html><p>High at noon")),
                ("path", (None, "tides.html")),
                ("expected_parent_revision", (None, str(folder["revision"]))),
            ],
        )
        self.assertEqual(written.status_code, 201, written.text)
        made = written.json()["file"]
        (job,) = self.tick()
        self.assertEqual((job["action"], job["subject"]), ("work", "editor"))
        self.assertNotEqual(job["session_id"], session.json()["id"])
        again = self.request(
            "GET",
            self.project_path() + "/work-sessions/" + job["session_id"],
            "editor",
        ).json()
        self.assertEqual(
            (again["state"], again["conversation_id"]), ("ready", conversation)
        )
        self.assertIn(
            dict(file_id=made["id"], version_id=made["version_id"]),
            again["base_file_versions"],
        )

    def test_over_http_a_judgement_then_the_turn_it_leads_to(self) -> None:
        """Both services, the real loop's own functions; only the model is a stub."""
        import asyncio
        import tempfile
        from decimal import Decimal
        from unittest.mock import AsyncMock

        from packages.profiles import PROFILES
        from services.orchestrator import project_supervisor
        from services.orchestrator.model import Configuration, GatewayModel
        from services.retrieval.api import app
        import test_project_auth as auth

        url = getattr(auth.ProjectAuthTests.serve, "__func__")(type(self), app)
        self.switch()
        body = dict(
            request_id=self.turn_id, request=dict(self.payload(), model=PROFILES[0])
        )
        self.assertEqual(self.broker("begin", body, key="first").status_code, 201)
        reply = self.broker("finish", self.finish_body(), key="first")
        self.assertEqual(reply.status_code, 200, reply.text)
        verdict: dict[str, Any] = dict(
            verdict="question", basis="What changed?", question="Which?"
        )
        verdict.update(answered=True, personal=False)
        model = GatewayModel(
            "http://gateway.invalid",
            Configuration(
                input_eur_per_mtok=Decimal("0.5"),
                output_eur_per_mtok=Decimal("1"),
                max_tokens=2048,
            ),
        )
        answer = dict(
            text=json.dumps(dict(answer="Revenue changed.", facts=[])),
            calls=[],
            usage=dict(prompt_tokens=100, completion_tokens=20),
            cost_eur="0.0001",
        )

        async def minute() -> int:
            jobs = await project_supervisor.tick()
            slots = asyncio.Semaphore(1)
            for job in jobs:
                await project_supervisor.handle(job, slots)
            return len(jobs)

        moment = clock() + LATER
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                os.environ,
                dict(
                    ATLAS_PROJECT_MODE="1",
                    ATLAS_RETRIEVAL_URL=url,
                    ATLAS_PROJECT_IDENTITY_SECRET=os.urandom(32).hex(),
                    ATLAS_DATA_DIR=directory,
                ),
            ),
            patch.object(supervision, "clock", return_value=moment),
            patch(
                "services.orchestrator.request_router._gateway",
                AsyncMock(return_value=dict(text=json.dumps(verdict), cost_eur=0.0002)),
            ) as asked,
            patch.object(GatewayModel, "connect", AsyncMock(return_value=model)),
            patch.object(model, "post", AsyncMock(return_value=answer)),
            patch("services.orchestrator.session_updates.schedule"),
        ):
            self.assertEqual(asyncio.run(minute()), 1)
            self.assertEqual(asyncio.run(minute()), 0)
        # How it ended, then whether the passage answers it.
        self.assertEqual(asked.await_count, 2)
        turns = self.request(
            "GET",
            self.project_path() + f"/conversations/{self.conversation}/turns",
            "viewer",
        ).json()["items"]
        self.assertEqual([turn["state"] for turn in turns], ["completed"] * 2)
        texts = [ref["text"] for turn in turns for ref in turn["content_refs"]]
        self.assertIn(supervision.SETTLED["en"].format(words="What changed?"), texts)
        self.assertIn("Revenue changed.", texts)
        (entry,) = self.view()["journal"]
        self.assertEqual((entry["kind"], entry["cost_eur"]), ("answer", 0.0004))
        self.assertIn(entry["turn_id"], [turn["id"] for turn in turns])


load_tests = own_tests.only_own(__name__)

if __name__ == "__main__":
    unittest.main()
