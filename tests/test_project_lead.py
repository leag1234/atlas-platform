"""A project led to its end (project_lead.py, both services): what a review leads
to, what the author is sent, what is granted. Invented people, files and points."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
import sys
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from packages import privacy
from packages.profiles import PROFILES
from services.orchestrator import critic, examiner, examiner_turn
from services.orchestrator import project_lead as runner
from services.orchestrator import project_supervisor as supervisor
from services.retrieval import project_lead as lead
from services.retrieval import project_stages as stages
from services.retrieval import project_supervision as supervision
from services.retrieval import project_versions
from services.retrieval.project_activity import clock
from services.retrieval.project_files import ProjectFiles
from services.retrieval.project_identity import ProjectError
from services.retrieval.project_scoped_api import store
from services.retrieval.project_work import empty_usage

sys.path.insert(0, str(Path(__file__).resolve().parent))
import own_tests
from test_project_files import indexing_outcome
from test_project_supervision import LATER, SupervisionTests
from test_waiting_changes import LATER as CHANGED
from test_waiting_changes import WaitingChangesTests


def point(what: str = "The total forgets a line", **changes: Any) -> dict[str, Any]:
    return dict(
        dict(what=what, expected="5650", cause="The sum stops too early"), **changes
    )


def review(*points: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return dict(
        dict(
            conversation_id=str(uuid4()),
            turn_id=str(uuid4()),
            completed=True,
            points=list(points),
            cost_eur=0.2,
        ),
        **changes,
    )


SPECIFICATION = """# A till for the club

Goal: sell drinks on match nights.

- [ ] Sell: two sales add up
- [ ] Count: stock falls
- [x] Print: a receipt
"""


class StagesTests(unittest.TestCase):
    def test_the_stages_are_the_lines_of_a_task_list(self) -> None:
        text = "- [X] a: b\r\n  * [ ] c: d\n- plain\n- [ ]\n- [ ] a: b\n"
        self.assertEqual(stages.stages(text), ["a: b", "c: d"])
        self.assertEqual(stages.due(text, []), ("a: b", "c: d"))
        self.assertEqual(stages.due(text, ["a: b", "c: d"]), ("", ""))
        self.assertEqual(
            stages.ticked(text, ["c: d"]),
            "- [ ] a: b\r\n  * [x] c: d\n- plain\n- [ ]\n- [ ] a: b\n",
        )
        self.assertEqual(set(stages.NAMES), set(supervision.AGAIN))
        self.assertEqual(set(stages.NEXT), set(supervision.AGAIN))


class NextStepTests(unittest.TestCase):
    def step(self, kept: dict[str, Any], *points: Any, **changes: Any) -> str:
        data = lead.Reviewed.model_validate(review(*points, **changes))
        return lead.next_step(kept, data)[0]

    def test_corrected_looked_at_again_then_ready(self) -> None:
        kept = lead.fresh()
        self.assertEqual(self.step(kept, point("a"), point("b")), "correct")
        self.assertEqual(self.step(kept, point("b")), "correct")
        self.assertEqual(self.step(kept), "look")
        # One look that finds nothing important is not enough.
        small = point("c", weight="minor")
        self.assertEqual(self.step(kept, small), "look")
        self.assertEqual(self.step(kept, small), "ready")
        self.assertAlmostEqual(kept["eur"], 1.0)

    def test_what_the_second_look_finds_is_corrected(self) -> None:
        kept = lead.fresh()
        found = [self.step(kept), self.step(kept, point("a")), self.step(kept)]
        self.assertEqual(found, ["look", "correct", "look"])
        self.assertEqual([self.step(kept), self.step(kept)], ["look", "ready"])
        # A stage takes one: the next ones have the whole product used again.
        self.assertEqual(self.step(lead.fresh(), following="Next: it"), "ready")
        # Nothing is known to be wrong when the amount ends the looks.
        self.assertEqual(self.step(lead.fresh(), cost_eur=99), "ready")

    def test_how_it_looks_does_not_hold_a_project_back(self) -> None:
        remark = point("Bare", finding="remark", about="look")
        kept = lead.fresh()
        self.assertEqual(self.step(kept, remark), "look")
        self.assertEqual(self.step(kept, remark), "ready")
        kept = lead.fresh()
        data = lead.Reviewed.model_validate(review(point(), remark))
        step, points = lead.next_step(kept, data)
        # It goes with the first correction, and is not tried again.
        self.assertEqual((step, len(points), len(kept["open"])), ("correct", 2, 1))

    def test_two_corrections_that_solve_nothing_stop_it(self) -> None:
        kept = lead.fresh()
        steps = [self.step(kept, point("a"), point("b")) for _ in range(3)]
        self.assertEqual(steps, ["correct", "correct", "stuck"])
        self.assertEqual(self.step(lead.fresh(), completed=False), "unread")

    def test_what_was_asked_for_is_kept_once(self) -> None:
        first = lead.asked([], [point("a"), point("b", expected="blue")])
        again = lead.asked(first, [point("a", expected="red"), point("c")])
        self.assertEqual(
            [(item["what"], item["expected"]) for item in again],
            [("b", "blue"), ("a", "red"), ("c", "5650")],
        )
        many = lead.asked(again, [point(str(n)) for n in range(lead.ASKED)])
        self.assertEqual((len(many), many[0]["what"]), (lead.ASKED, "0"))

    def test_the_amount_is_the_only_limit(self) -> None:
        kept = lead.fresh()
        for number in range(40):
            found = [point("a")] if number % 2 == 0 else []
            wanted = "look" if number % 2 else "correct"
            self.assertEqual(self.step(kept, *found, cost_eur=0.1), wanted)
        with patch.dict(os.environ, {"ATLAS_LEAD_EUR": "4"}):
            self.assertEqual(self.step(kept, point("a")), "spent")

    def test_the_author_reads_the_points_in_every_language(self) -> None:
        for language in lead.CORRECT:
            words = lead.listed([point()], language)
            sent = lead.CORRECT[language].format(words=words)
            for part in ("1. The total forgets a line", "5650", "stops too early"):
                self.assertIn(part, sent)
        self.assertEqual(set(lead.CORRECT), set(supervision.AGAIN))
        self.assertEqual(set(lead.LABELS), set(supervision.AGAIN))


class LedProjectTests(SupervisionTests):
    """On the real database; what a review reads has its own test below."""

    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {"ATLAS_SUPERVISOR_LEADS": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.read = dict(request="What changed?", files=[dict(name="a.csv")])
        read = patch.object(lead, "material", side_effect=lambda *_: self.read)
        read.start()
        self.addCleanup(read.stop)

    def led(self, on: bool = True) -> None:
        response = self.request(
            "PUT",
            self.page,
            "viewer",
            dict(enabled=True, project_id=self.project, lead=on, locale="en"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["projects"][0]["lead"], on)

    def reviewed(self, *points: dict[str, Any], **changes: Any) -> Any:
        body = review(
            *points,
            **dict(
                dict(conversation_id=self.conversation, turn_id=self.turn_id), **changes
            ),
        )
        response = self.private("reviewed", body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_from_a_finished_turn_to_a_ready_project(self) -> None:
        self.led()
        self.ended()
        self.tick(LATER)
        job = self.judged("done")
        self.assertEqual((job["job"], job["known"], job["own"]), ("review", [], []))
        self.assertEqual(job["request"], "What changed?")
        turn = self.reviewed(point(weight="blocks"))
        self.assertEqual((turn["job"], turn["kind"]), ("turn", "correct"))
        self.assertIn("1. The total forgets a line", turn["text"])
        self.assertIn("keep everything that works", turn["text"])
        # The correction runs, and is judged at once: nobody is about to answer.
        self.turn_id = turn["turn_id"]
        self.ended()
        after = supervision.HOLD + timedelta(seconds=1)
        self.assertEqual([item["job"] for item in self.tick(after)], ["judge"])
        job = self.judged("done")
        self.assertEqual(job["own"], [self.turn_id])
        self.assertEqual([item["what"] for item in job["known"]], [point()["what"]])
        # Asked for, but not done as long as it is open.
        self.assertEqual(job["asked"], [])
        # It holds: looked at as new, then the person is told.
        job = self.reviewed()
        self.assertEqual((job["job"], job["known"]), ("review", []))
        made = [dict(what=point()["what"], expected="5650")]
        self.assertEqual(job["asked"], made)
        small = point("Small", weight="minor")
        self.assertEqual(self.reviewed(small)["job"], "review")
        self.assertEqual(self.reviewed(small), {})
        entry = self.view()["journal"][0]
        self.assertEqual(
            (entry["kind"], entry["state"], entry["read"]), ("tell", "ready", False)
        )
        self.assertIn("Small", entry["detail"])
        # The person writes: the choices made before their message still stand.
        self.turn_id = str(uuid4())
        self.begin(key="next")
        self.ended()
        self.tick(LATER)
        self.assertEqual(self.judged("done")["asked"], made)

    def test_a_review_cut_by_a_restart_is_made_again(self) -> None:
        self.led()
        self.ended()
        self.tick(LATER)
        job = self.judged("done")
        self.assertEqual(self.tick(LATER), [])
        self.assertEqual(self.tick(LATER, started=True), [job])
        # The one that follows it too, until what it leads to is known.
        again = self.reviewed()
        self.assertEqual(again["job"], "review")
        self.assertEqual(self.tick(LATER, started=True), [again])
        turn = self.reviewed(point())
        self.assertEqual(turn["job"], "turn")
        # A turn that was lost before it began, too.
        (again,) = self.tick(started=True)
        self.assertEqual((again["kind"], again["text"]), ("correct", turn["text"]))

    def refused(self, turn: dict[str, Any], reason: str = "user_day") -> None:
        response = self.private(
            "failed",
            dict(
                conversation_id=self.conversation,
                turn_id=turn["turn_id"],
                reason=reason,
            ),
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_what_a_ceiling_refused_starts_again_by_itself(self) -> None:
        self.led()
        self.ended()
        self.tick(LATER)
        self.judged("done")
        turn = self.reviewed(point())
        self.assertEqual(turn["kind"], "correct")
        self.refused(turn)
        told = ("tell", "later")
        self.assertEqual(self.journal()[0], told)
        # Before its time, not even a restart gives it again.
        self.assertEqual(self.tick(supervision.WAIT / 2, started=True), [])
        after = supervision.WAIT * 1.5
        (again,) = self.tick(after)
        self.assertEqual((again["kind"], again["text"]), ("correct", turn["text"]))
        self.assertNotEqual(again["turn_id"], turn["turn_id"])
        # Refused again and again: longer waits, and the person is not told again.
        self.refused(again)
        self.assertEqual(self.tick(after), [])
        late = supervision.LONGEST_WAIT * 1.1
        for _ in range(6):
            (again,) = self.tick(late)
            self.assertEqual(again["text"], turn["text"])
            self.refused(again)
        self.assertEqual(self.journal().count(told), 1)
        (last,) = self.tick(late)
        # It starts: what was put off is over, and nothing was forgotten.
        self.turn_id = last["turn_id"]
        self.ended()
        self.assertEqual([job["job"] for job in self.tick(late * 2)], ["judge"])
        job = self.judged("done")
        self.assertEqual([item["what"] for item in job["known"]], [point()["what"]])

    def test_a_review_refused_at_no_cost_is_made_later(self) -> None:
        self.led()
        self.ended()
        self.tick(LATER)
        job = self.judged("done")
        put_off = dict(completed=False, reason="user_day", cost_eur=0)
        self.assertEqual(self.reviewed(**put_off), {})
        self.assertEqual(self.journal()[0], ("tell", "later"))
        self.assertEqual(self.tick(supervision.WAIT / 2), [])
        self.assertEqual(self.tick(supervision.WAIT * 1.5), [job])
        # One that was paid for, or that no wait will allow, is told.
        for changes in (dict(cost_eur=0.3), dict(reason=lead.NEVER)):
            self.assertEqual(self.reviewed(**(put_off | changes)), {})
            self.assertEqual(self.journal()[0], ("tell", "unread"))
            self.assertEqual(self.tick(timedelta(days=1)), [])

    def test_a_day_s_ceiling_met_by_a_turn_puts_the_work_off(self) -> None:
        self.led()
        after, whole = timedelta(0), self.finish_body
        free = patch.object(
            self, "finish_body", lambda: dict(whole(), usage=empty_usage())
        )
        free.start()
        self.addCleanup(free.stop)
        full = ProjectError(
            429,
            "quota_exceeded",
            measurements=[dict(measured=20, limit=20, unit="EUR")],
        )
        for _ in range(supervision.RELAUNCHES):
            self.ended(full)
            (job,) = self.tick(after)
            self.turn_id = job["turn_id"]
            after += supervision.HOLD + timedelta(seconds=1)
        self.ended(full)
        self.assertEqual(self.tick(after), [])
        self.assertEqual(self.journal()[0], ("tell", "later"))
        (job,) = self.tick(after + supervision.WAIT * 1.5)
        self.assertEqual(job["kind"], "relaunch")

    def scoped(self) -> Any:
        return store(self.app_dsn).scope(
            self.identity("viewer"), self.org, self.project
        )

    def specified(self, text: str) -> None:
        """The author's specification, as a file of the project."""
        with store(self.app_dsn).scope(
            self.identity("owner"), self.org, self.project
        ) as scope:
            files = ProjectFiles(scope)
            found = stages.find(files)
            if found is not None:
                files.overwrite(found[0], text.encode())
                return
            folder = files.listing("folder")[0]
            files.create_file(
                folder["id"], stages.NAMES["fr"], text.encode(), folder["revision"]
            )

    def roomy(self) -> None:
        with psycopg.connect(self.admin_dsn) as db:
            for table, column in (
                ("organizations", "policy"),
                ("installation", "ceilings"),
            ):
                for name in ("upload_bytes", "stored_bytes", "versioned_bytes"):
                    db.execute(
                        f"UPDATE atlas_projects.{table} SET {column}=jsonb_set({column},'{{quotas,{name}}}','100000')"
                    )

    def told(self) -> str:
        with self.scoped() as scope:
            return stages.reference(ProjectFiles(scope))

    def test_stage_after_stage_as_the_project_s_file_says(self) -> None:
        self.assertEqual(self.told(), "")
        self.roomy()
        self.led()
        self.assertIn("does not exist yet", self.told())
        self.specified(SPECIFICATION)
        self.assertIn(stages.DUE.format(stage="Sell: two sales add up"), self.told())
        self.ended()
        self.tick(LATER)
        self.assertEqual(self.judged("done")["held"], [])
        due = dict(stage="Sell: two sales add up", following="Count: stock falls")
        turn = self.reviewed(**due)
        self.assertEqual((turn["job"], turn["kind"]), ("turn", "stage"))
        self.assertIn("Count: stock falls", turn["text"])
        self.assertIn("tried it", turn["text"])
        # This person may not write files: the stage is known all the same.
        due_now = stages.DUE.format(stage="Count: stock falls")
        self.assertIn(due_now, self.told())
        # The file says it, and what its author ticked alone is ticked no more.
        with store(self.app_dsn).scope(
            self.identity("owner"), self.org, self.project
        ) as scope:
            stages.tick(ProjectFiles(scope), ["Sell: two sales add up"])
        told = self.told()
        self.assertIn("- [x] Sell: two sales add up", told)
        self.assertIn("- [ ] Print: a receipt", told)
        self.assertIn(due_now, told)
        # The person changes what they expect: read as it stands.
        self.specified(
            SPECIFICATION.replace("Count: stock falls", "Refund: it is back")
        )
        self.assertIn(stages.DUE.format(stage="Refund: it is back"), self.told())
        self.turn_id = turn["turn_id"]
        self.ended()
        self.tick(supervision.HOLD + timedelta(seconds=1))
        self.assertEqual(self.judged("done")["held"], ["Sell: two sales add up"])
        # The last one held: nothing is started, the person is told.
        last = dict(stage="Print: a receipt")
        self.assertEqual(self.reviewed(**last)["job"], "review")
        self.assertEqual(self.reviewed(**last), {})
        self.assertEqual(self.view()["journal"][0]["state"], "ready")

    def test_a_stage_the_amount_does_not_reach_is_said(self) -> None:
        self.led()
        self.ended()
        self.tick(LATER)
        self.judged("done")
        spent = dict(stage="Sell", following="Count: stock falls", cost_eur=11)
        self.assertEqual(self.reviewed(**spent), {})
        entry = self.view()["journal"][0]
        self.assertEqual(
            (entry["state"], entry["detail"]), ("spent", "Count: stock falls")
        )

    def test_only_where_it_was_asked(self) -> None:
        self.switch()
        self.ended()
        self.tick(LATER)
        self.assertEqual(self.judged("done"), {})
        self.led()
        with patch.dict(os.environ, {"ATLAS_SUPERVISOR_LEADS": "0"}):
            self.assertFalse(self.view()["projects"][0]["lead"])
        self.led(False)
        # The general switch is the last word.
        self.led()
        self.assertFalse(self.switch()["projects"][0]["lead"])

    def test_the_ceiling_of_a_turn_is_not_the_project_s(self) -> None:
        self.led()
        row = dict(
            situation="over_budget",
            turn_id="t",
            waiting=[],
            scheduled=False,
            error=None,
            limited=False,
        )
        now = clock()
        step = supervision.decide(row, supervision.fresh("t"), now, True)
        self.assertEqual(step and step.act, "relaunch")
        step = supervision.decide(row, supervision.fresh("t"), now)
        self.assertEqual(step and step.act, "tell")
        # Whatever the ceiling: the steps or the time of one turn, as its cost.
        row.update(situation="failed", error="invalid_request", limited=True)
        step = supervision.decide(row, supervision.fresh("t"), now, True)
        self.assertEqual(step and step.act, "relaunch")
        for changes, led in (
            ({}, False),
            (dict(limited=False), False),
            (dict(limited=False, error="permission_denied"), True),
        ):
            step = supervision.decide(
                {**row, **changes}, supervision.fresh("t"), now, led
            )
            self.assertEqual(step and step.act, "tell")

    def test_a_turn_that_changed_nothing_does_not_end_the_project(self) -> None:
        """It was taken for a breakdown: a project stopped after one minute because
        its author, asked to go on, had found nothing to change."""
        from services.orchestrator.project_transcript import work_error

        self.led()
        key = "turn-" + self.turn_id
        self.begin(key=key)
        body = dict(
            self.finish_body(),
            state="failed",
            content_refs=[],
            error=work_error(dict(category="result_failed"), "Nothing was changed."),
        )
        self.assertEqual(self.broker("finish", body, key=key).status_code, 200)
        self.assertEqual([job["job"] for job in self.tick(LATER)], ["judge"])
        job = self.judged("unfinished", note="Nothing was changed")
        self.assertEqual(job["job"], "review")
        # What is found is corrected; nothing found is said as for any other turn.
        self.assertEqual(self.reviewed(point())["kind"], "correct")

    def test_the_person_s_message_ends_what_was_led(self) -> None:
        self.led()
        self.ended()
        self.tick(LATER)
        self.judged("done")
        before = self.turn_id
        self.turn_id = str(uuid4())
        self.begin(key="next")
        self.assertEqual(self.reviewed(point(), turn_id=before), {})
        self.assertEqual(self.journal(), [("checked", "done")])

    def test_what_it_says_of_itself_does_not_decide(self) -> None:
        """An author who says honestly what was not verified is tried all the same."""
        self.led()
        self.ended()
        self.tick(LATER)
        self.assertEqual(
            self.judged("unfinished", note="Not verified")["job"], "review"
        )
        self.assertEqual(self.reviewed(point())["kind"], "correct")
        self.assertEqual(self.journal(), [("correct", "finished")])

    def test_a_question_does_not_hold_back_what_can_go_on(self) -> None:
        """The person is told; what was delivered is tried meanwhile."""
        self.led()
        self.ended()
        self.tick(LATER)
        asked = self.judged("question", note="Which harbour comes first?", basis="")
        self.assertEqual(asked["job"], "review")
        self.assertEqual(self.journal(), [("tell", "question")])
        entry = self.view()["journal"][0]
        self.assertEqual(entry["detail"], "Which harbour comes first?")
        self.assertEqual(self.reviewed(point())["kind"], "correct")

    def test_unfinished_with_nothing_delivered_starts_again(self) -> None:
        self.read = None  # type: ignore[assignment]
        self.led()
        self.ended()
        self.tick(LATER)
        granted = patch.object(lead, "grant")
        with granted as grant:
            turn = self.judged("unfinished", note="Stopped")
        self.assertEqual((turn["job"], turn["kind"]), ("turn", "relaunch"))
        self.assertEqual(grant.call_count, 1)

    def test_nothing_delivered_is_nothing_to_review(self) -> None:
        self.read = None  # type: ignore[assignment]
        self.led()
        self.ended()
        self.tick(LATER)
        self.assertEqual(self.judged("done"), {})


class MaterialTests(WaitingChangesTests):
    def test_supervisor_approval_finishes_ingestion_after_commit(self) -> None:
        for unavailable in (False, True):
            content = f"item,weight\nspool,{8 if unavailable else 13}\n"
            self.proposed(tides_csv=content)
            with (
                self.subTest(unavailable=unavailable),
                indexing_outcome(self, "tides.csv", unavailable),
            ):
                with store(self.app_dsn).scope(
                    self.identity("editor"), self.org, self.project
                ) as scope:
                    lead.grant(scope, self.first["conversation"])
            self.assertEqual(self.stored("tides.csv")[-1], content.encode())

    def test_the_change_of_a_project_file_is_granted_then_read(self) -> None:
        (item,) = self.proposed(tides_csv=CHANGED)
        asked = dict(kind="question", text="Correct the tides.")
        own, mine = str(uuid4()), self.turn_id
        with psycopg.connect(self.admin_dsn) as db:
            db.execute(
                "UPDATE atlas_projects.resources SET data=data||%s,private=%s WHERE kind='turn' AND id=%s",
                (
                    Jsonb(dict(content_refs=[asked])),
                    Jsonb(dict(request=dict(model=PROFILES[0]))),
                    mine,
                ),
            )
        job = dict(
            conversation_id=self.first["conversation"],
            turn_id=mine,
            own=[own],
            held=[],
        )
        with patch.object(
            ProjectFiles,
            "listing",
            lambda *_: [
                dict(id=mine, created_at="1", content_refs=[asked]),
                dict(
                    id=own,
                    created_at="2",
                    content_refs=[dict(kind="question", text="Not the person's.")],
                ),
            ],
        ):
            with store(self.app_dsn).scope(
                self.identity("editor"), self.org, self.project
            ) as scope:
                read = lead.material(scope, job)
        assert read is not None
        self.assertEqual(read["request"], "Correct the tides.")
        self.assertEqual((read["model"], read["privacy"]), (PROFILES[0], "standard"))
        self.assertEqual([file["name"] for file in read["files"]], ["tides.csv"])
        self.assertEqual(read["files"][0]["size_bytes"], len(CHANGED))
        self.assertEqual((read["stage"], read["following"]), ("", ""))
        # Written as the next version, the earlier one kept.
        self.assertEqual(len(self.stored("tides.csv")), 2)
        self.assertEqual(self.one(item).json()["state"], "allowed")

    def test_a_review_reads_every_delivered_file(self) -> None:
        # Cut to the twelve latest, a complete project was sent back for the
        # files the review had not been given.
        names = [f"card-{number:02}.txt" for number in range(20)]
        for name in names:
            self.written(name, name)
        with psycopg.connect(self.admin_dsn) as db:
            db.execute(
                "UPDATE atlas_projects.resources SET private=%s WHERE kind='turn' AND id=%s",
                (Jsonb(dict(request=dict(model=PROFILES[0]))), self.turn_id),
            )
        job = dict(
            conversation_id=self.first["conversation"],
            turn_id=self.turn_id,
            own=[],
            held=[],
        )
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            with (
                patch.object(lead, "grant"),
                patch.object(ProjectFiles, "listing", lambda *_: []),
            ):
                read = lead.material(scope, job)
            turn = project_versions.delivered(scope, self.first["conversation"])
        assert read is not None
        self.assertLessEqual(set(names), {file["name"] for file in read["files"]})
        self.assertEqual(len(turn), project_versions.FILES)


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(
            os.environ, dict(ATLAS_DATA_DIR=directory.name, ATLAS_USER_DAILY_EUR="3")
        )
        env.start()
        self.addCleanup(env.stop)
        self.job = dict(
            job="review",
            subject="iris@example.test",
            org_id="o",
            project_id="p",
            conversation_id="c",
            turn_id="t",
            request="Chart the tides.",
            files=[],
            known=[],
            own=[],
            model=PROFILES[0],
            privacy="standard",
            locale="en",
            budget_eur=1.0,
        )
        self.report = critic.Report(
            [
                critic.Defect("Wrong total", "s", "e", finding="stands", shown="= 5"),
                critic.Defect("Not so", "s", "e", finding="works"),
            ],
            completed=True,
        )

    async def test_a_file_too_large_to_open_is_named_never_missing(self) -> None:
        self.job["files"] = [
            dict(name="a.txt", size_bytes=3),
            dict(name="film.bin", size_bytes=runner.HELD_BYTES),
            dict(name="b.txt", size_bytes=3),
        ]
        opened, left = runner.held(self.job)
        self.assertEqual([file["name"] for file in opened], ["a.txt", "b.txt"])
        self.assertEqual(left, ["film.bin"])
        with (
            patch.object(runner, "files_of", AsyncMock(return_value=[])),
            patch.object(critic, "review", AsyncMock(return_value=self.report)) as read,
        ):
            await runner.look(self.job)
        assert read.await_args is not None
        self.assertIn("film.bin", read.await_args.args[0])

    async def test_each_review_has_a_workspace_that_can_open(self) -> None:
        # The identifiers of a real job: with another name, none ever opened.
        job = {
            name: str(uuid4()) for name in ("turn_id", "org_id", "project_id")
        } | dict(locale="en")
        first, second = runner.scratch(job), runner.scratch(job)
        self.assertNotEqual(first.key, second.key)
        self.assertFalse(first.egress)

    async def test_what_could_not_be_tried_is_not_a_clean_review(self) -> None:
        blind = critic.Report(blind="no_container")
        with (
            patch.object(runner, "files_of", AsyncMock(return_value=[])),
            patch.object(critic, "review", AsyncMock(return_value=blind)) as read,
        ):
            report, reason, _ = await runner.look(self.job)
        assert report is not None
        self.assertEqual((report.completed, reason), (False, "no_container"))
        self.assertEqual(read.await_count, 1)

    async def test_only_the_first_pass_says_the_service_started(self) -> None:
        asked = AsyncMock(side_effect=[TimeoutError(), [], []])
        pauses = [None, None, None, asyncio.CancelledError()]
        with (
            patch.object(supervisor, "tick", asked),
            patch.object(supervisor, "stopped", return_value=False),
            patch.object(asyncio, "sleep", AsyncMock(side_effect=pauses)),
            self.assertRaises(asyncio.CancelledError),
        ):
            await supervisor.loop()
        # A pass that failed gave nothing: the next one still says it.
        self.assertEqual(
            [call.args for call in asked.await_args_list], [(True,), (True,), (False,)]
        )

    async def test_only_what_stands_is_recorded_until_a_turn_is_due(self) -> None:
        jobs = [dict(self.job), dict(job="turn")]
        call = AsyncMock(side_effect=jobs)
        with (
            patch.object(supervisor.SupervisorBroker, "call", call),
            patch.object(runner, "files_of", AsyncMock(return_value=[])),
            patch.object(critic, "review", AsyncMock(return_value=self.report)) as read,
            patch.object(supervisor, "run_turn", AsyncMock()) as ran,
        ):
            await supervisor.handle(self.job, asyncio.Semaphore(1))
        self.assertEqual(read.await_count, 2)
        ran.assert_awaited_once_with(jobs[1])
        operation, data = call.await_args_list[0].args
        self.assertEqual((operation, data["completed"]), ("reviewed", True))
        ((kept),) = data["points"]
        self.assertEqual((kept["what"], kept["seen"]), ("Wrong total", "= 5"))
        lead.Point.model_validate(kept)

    async def test_a_review_without_its_report_is_made_once_more(self) -> None:
        for given, made, completed in (
            ([critic.Report(), self.report], 2, True),
            ([critic.Report()] * 3, 2, False),
        ):
            with (
                self.subTest(completed=completed),
                patch.object(runner, "files_of", AsyncMock(return_value=[])),
                patch.object(critic, "review", AsyncMock(side_effect=given)) as read,
            ):
                report, reason, _ = await runner.look(self.job)
                assert report is not None
                self.assertEqual(report.completed, completed)
                self.assertEqual(reason, "" if completed else "unfinished")
                self.assertEqual(read.await_count, made)

    async def test_a_private_project_sends_nothing_out(self) -> None:
        with (
            patch.object(runner, "files_of", AsyncMock()) as files,
            patch.object(critic, "review", AsyncMock()) as read,
        ):
            report, reason, cost = await runner.look(dict(self.job, privacy="strict"))
        self.assertEqual((report, reason, cost), (None, "privacy_level", Decimal(0)))
        files.assert_not_awaited()
        read.assert_not_awaited()
        self.assertEqual(privacy.current(), privacy.STANDARD)

    async def test_the_examiner_s_judge_reads_and_another_model_is_its_witness(
        self,
    ) -> None:
        with (
            patch.object(runner, "files_of", AsyncMock(return_value=[])),
            patch.object(critic, "review", AsyncMock(return_value=self.report)) as read,
        ):
            await runner.look(self.job)
        assert read.await_args is not None
        caller = read.await_args.args[2]
        self.assertEqual(
            (caller.judge_profile, caller.second_profile),
            examiner_turn.independent_profiles(PROFILES[0]),
        )

    async def test_what_fails_is_said_and_the_known_points_are_sent(self) -> None:
        known = [lead.Point.model_validate(point()).model_dump()]
        with (
            patch.object(runner, "files_of", AsyncMock(return_value=[])),
            patch.object(
                critic, "review", AsyncMock(side_effect=examiner.Unavailable("gone"))
            ) as read,
        ):
            report, reason, _ = await runner.look(dict(self.job, known=known))
        self.assertIsNone(report)
        self.assertEqual(reason, "gone")
        assert read.await_args is not None
        self.assertEqual(read.await_args.args[5][0].what, point()["what"])


load_tests = own_tests.only_own(__name__)

if __name__ == "__main__":
    unittest.main()
