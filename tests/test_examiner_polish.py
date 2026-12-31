"""What the person is shown once the examiner governs every Work turn: the
plan closes on the result that was proven, a turn that delivered nothing new
reports the files that exist as they stand, the judge reads the material the
person provided, a web page it operates answers with what each step changed,
and a repair keeps what was already proven. All names and contents below are
invented."""

from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from services.orchestrator import (
    app_render,
    app_render_worker,
    examiner,
    examiner_govern,
    examiner_observe,
    examiner_turn,
    tool_failures,
    work_plan,
)
from services.orchestrator.work_plan import ChatPlan
from test_examiner_govern import (
    ASKED,
    FIRST,
    HEADER,
    NAME,
    RIGHT,
    ROWS,
    SUM,
    WRONG,
    done,
    publication,
    receipt,
    run_turn,
    versions_script,
)
from test_work_plan import Isolated

ROTA = [
    ("Lay out the stall rota", "code"),
    ("Fill in the Saturday shifts", "code"),
    ("Add the weekly totals", "code"),
    ("Check the totals", "test"),
    ("Hand you the rota", "deliver"),
]


def one_call_file_turn(examined: str = "", checked: str = "passed") -> ChatPlan:
    """A file turn as one was seen: the writer makes and hands over the whole
    workbook in one call of a tool the plan has no type for (here a tool of
    a connector), reports every step done in one report, then the result is
    examined."""
    plan = ChatPlan("en", "atlas-test", route="work-file")
    plan.propose(ROTA, source="model")

    def report(*statuses: str) -> list[dict[str, object]]:
        return [
            {"text": step.text, "status": status}
            for step, status in zip(plan.steps, statuses)
        ]

    plan.update(report("in_progress", "pending", "pending", "pending", "pending"))
    plan.tool("ledger_export", "completed", "not_run")
    plan.update(report(*["completed"] * 5))
    plan.tool(examiner_govern.STATUS_TOOL, "completed", checked)
    plan.examined = examined
    return plan


def statuses(plan: ChatPlan) -> list[str]:
    return [step.status for step in plan.steps]


class PlanFollowsTheResultTests(Isolated):
    """The plan of a governed turn closes on what the examiner reported."""

    def test_a_proven_result_closes_the_plan_as_finished(self) -> None:
        plan = one_call_file_turn("proven")
        # The writer's report of three steps for one call was refused.
        self.assertEqual(statuses(plan)[1:3], ["pending", "pending"])
        plan.finish(True)
        self.assertEqual(statuses(plan), ["completed"] * 5)
        shown = plan.markdown()
        self.assertIn("done in", shown)
        self.assertNotIn("stopped after", shown)
        self.assertNotIn(work_plan.SYMBOLS["skipped"], shown)
        self.assertTrue(plan.success)

    def test_without_an_examiner_the_plan_closes_as_it_did(self) -> None:
        plan = one_call_file_turn()
        plan.finish(True)
        self.assertEqual(
            statuses(plan),
            ["completed", "skipped", "skipped", "completed", "skipped"],
        )
        self.assertIn("stopped after", plan.markdown())

    def test_a_result_with_open_checks_is_finished_and_its_check_is_not_done(
        self,
    ) -> None:
        plan = one_call_file_turn("delivered_with_open_checks", checked="failed")
        # Whatever the turn's own account said: the person received the file.
        plan.finish(False)
        self.assertEqual(
            statuses(plan),
            ["completed", "completed", "completed", "skipped", "completed"],
        )
        self.assertIn("done in", plan.markdown())
        self.assertTrue(plan.success)

    def test_a_check_of_the_work_itself_that_passed_still_counts(self) -> None:
        plan = one_call_file_turn("delivered_with_open_checks", checked="failed")
        plan.tool("run_command", "completed")
        plan.finish(True)
        self.assertEqual(statuses(plan), ["completed"] * 5)

    def test_nothing_usable_or_nothing_new_closes_the_plan_as_stopped(self) -> None:
        for reported in ("nothing_usable", "nothing_new"):
            with self.subTest(reported):
                plan = one_call_file_turn(reported, checked="failed")
                plan.finish(True)
                self.assertFalse(plan.success)
                self.assertNotEqual(plan.steps[-1].status, "completed")
                self.assertIn("stopped after", plan.markdown())

    def test_a_step_seen_to_fail_stays_failed_in_a_finished_plan(self) -> None:
        plan = ChatPlan("en", "atlas-test", route="work-file")
        plan.propose(ROTA, source="model")
        drawn = plan.code_insert("Draw the stall map", "code")
        plan.code_done(drawn, False)
        plan.tool("build_office_file", "completed", "not_run")
        plan.examined = "proven"
        plan.finish(True)
        self.assertEqual(statuses(plan), ["failed", *["completed"] * 5])
        self.assertIn("done in", plan.markdown())

    def test_the_report_reaches_the_plan_of_the_turn_only(self) -> None:
        plan = ChatPlan("en", "atlas-test", route="work-file")
        work_plan.examined("proven")
        self.assertEqual(plan.examined, "")
        token = work_plan.current.set(plan)
        try:
            work_plan.examined("proven")
            self.assertEqual(plan.examined, "proven")
            work_plan.examined("")
            self.assertEqual(plan.examined, "")
        finally:
            work_plan.current.reset(token)


class PlanOfAGovernedTurnTests(unittest.IsolatedAsyncioTestCase):
    """The turn tells its plan what the examiner reported."""

    async def reported(self, setting: str | None, **turn: Any) -> tuple[str, Any]:
        plan = ChatPlan("en", "atlas-test", route="work-file")
        token = work_plan.current.set(plan)
        try:
            outcome = await run_turn(setting, **turn)
        finally:
            work_plan.current.reset(token)
        return plan.examined, outcome

    async def test_a_proven_turn_reports_proven(self) -> None:
        told, outcome = await self.reported("govern", script=[publication(), done()])
        self.assertEqual(told, "proven")
        self.assertEqual(outcome.stored[0]["reported"], "proven")

    async def test_a_delivered_file_that_fails_a_check_reports_a_delivery(
        self,
    ) -> None:
        told, outcome = await self.reported(
            "govern", stopped="wall_clock", versions=[WRONG]
        )
        self.assertEqual(told, "delivered_with_open_checks")
        self.assertEqual(outcome.item.state, "done")

    async def test_nothing_delivered_reports_nothing_usable(self) -> None:
        told, _ = await self.reported("govern", stopped="wall_clock", versions=[])
        self.assertEqual(told, "nothing_usable")

    async def test_off_shadow_and_an_undecided_examiner_report_nothing(self) -> None:
        for setting in (None, "off", "shadow"):
            with self.subTest(setting):
                told, _ = await self.reported(setting, script=[publication(), done()])
                self.assertEqual(told, "")
        # No independent reader at this level: the turn's own outcome stands.
        told, _ = await self.reported(
            "govern", script=[publication(), done()], level="strict"
        )
        self.assertEqual(told, "")


CHANGE = "Change the count of Abara to 11 in tally.csv"
CHANGED = "Abara has 11 votes"
SECOND = [
    *FIRST,
    {
        "id": "C4",
        "statement": CHANGED,
        "expected": "11",
        "critical": True,
        "turn": 2,
    },
]
NOT_CARRIED_OUT = "**This request was not carried out**"


async def change_that_delivers_nothing(first: bytes, **second: Any) -> Any:
    """A first turn delivers and examines the tally; a second one asks for a
    change and delivers nothing."""
    with tempfile.TemporaryDirectory() as folder:
        await run_turn("govern", versions=[first], folder=folder)
        return await run_turn(
            "govern",
            versions=[],
            asked=CHANGE,
            earlier=[ASKED],
            checks=SECOND,
            folder=folder,
            **second,
        )


class NothingNewTests(unittest.IsolatedAsyncioTestCase):
    """A turn that delivers nothing new reports the files that exist as they
    were examined, never every check as failed."""

    async def test_a_stopped_change_reports_the_standing_state_of_the_file(
        self,
    ) -> None:
        second = await change_that_delivers_nothing(
            RIGHT, stopped=tool_failures.STOP_REASON
        )
        answer = second.item.work_failure["answer"]
        block = answer[answer.index(NOT_CARRIED_OUT) :]
        self.assertTrue(block.startswith(NOT_CARRIED_OUT + ": no file was changed"))
        self.assertIn("the project files are as they were before it", block)
        self.assertIn(
            "State of the existing files, as last checked: 3 of 3 proven, "
            "0 failed, 0 not verified.",
            block,
        )
        self.assertIn(f"- Not done: {CHANGED}", block)
        self.assertTrue(
            block.endswith(
                "The work stopped before its end: the same tool step failed "
                "several times in a row and was stopped."
            )
        )
        # Not one check of the file that exists is listed as failed.
        self.assertNotIn("Failed:", answer)
        self.assertNotIn("0 of 4 proven", answer)
        for statement in (SUM, ROWS, HEADER):
            self.assertNotIn(statement, block)
        # The reply is written from the same facts.
        (given,) = second.replies()
        self.assertTrue(given["the_person_receives"].startswith("nothing new"))
        self.assertEqual(given["examination"]["checks"], [])
        self.assertEqual(given["existing_files"], [NAME])
        self.assertEqual(
            given["earlier_examination_of_the_existing_files"],
            {"proven": [SUM, ROWS, HEADER], "failed": [], "not_verified": []},
        )
        self.assertEqual(given["asked_now_and_not_done"], [CHANGED])
        # The examiner's own state for the turn is what it was.
        result = second.stored[0]
        self.assertEqual(
            (result["state"], result["reason"]), ("failed", "nothing_delivered")
        )
        self.assertEqual(result["reported"], "nothing_new")
        self.assertEqual(second.events[-1]["reported"], "nothing_new")
        self.assertEqual((second.item.state, second.terminal), ("failed", "failed"))
        self.assertEqual(second.calls(examiner.GRADE_SYS), [])

    async def test_what_the_earlier_evidence_failed_is_still_said(self) -> None:
        second = await change_that_delivers_nothing(
            WRONG, stopped=tool_failures.STOP_REASON
        )
        answer = second.item.work_failure["answer"]
        self.assertIn("2 of 3 proven, 1 failed, 0 not verified", answer)
        self.assertEqual(answer.count(f"- Failed: {SUM}"), 1)
        self.assertNotIn(f"Failed: {ROWS}", answer)
        self.assertIn(f"- Not done: {CHANGED}", answer)
        self.assertLess(answer.index(NOT_CARRIED_OUT), answer.index("2 of 3 proven"))

    async def test_a_turn_that_ends_without_the_file_reports_the_same(self) -> None:
        second = await change_that_delivers_nothing(
            RIGHT, script=[done("The count is changed.")] * 8
        )
        answer = second.item.work_failure["answer"]
        self.assertIn(NOT_CARRIED_OUT, answer)
        self.assertIn("3 of 3 proven", answer)
        self.assertNotIn("The work stopped before its end", answer)
        self.assertEqual(second.stored[0]["reported"], "nothing_new")

    async def test_a_first_turn_that_delivers_nothing_has_nothing_standing(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern", versions=[], stopped=tool_failures.STOP_REASON
        )
        answer = outcome.item.work_failure["answer"]
        self.assertNotIn(NOT_CARRIED_OUT, answer)
        self.assertIn("0 of 3 proven, 3 failed, 0 not verified", answer)
        self.assertEqual(outcome.stored[0]["reported"], "nothing_usable")

    def test_the_block_is_in_the_persons_language(self) -> None:
        standing = examiner_govern.Standing(
            ["plan.docx"],
            ["Le plan compte trois parties"],
            ["La date est le 4 mai"],
            [],
            ["Le titre est en gras"],
        )
        block = examiner_govern.standing_block("fr", standing, "le temps a manqué")
        self.assertEqual(
            block.split("\n"),
            [
                "**Cette demande n’a pas été réalisée** : aucun fichier n’a été "
                "modifié ni ajouté, et les fichiers du projet sont tels qu’ils "
                "étaient avant.",
                "État des fichiers existants, d’après leur dernier contrôle : "
                "1 sur 2 prouvés, 1 en échec, 0 non vérifiés.",
                "- En échec : La date est le 4 mai",
                "- Non fait : Le titre est en gras",
                "Le travail s’est arrêté avant la fin : le temps a manqué.",
            ],
        )

    def test_nothing_stands_without_files_or_without_a_judgement(self) -> None:
        exam = examiner.Exam(
            [
                examiner.Check("C1", SUM, turn=1),
                examiner.Check("C2", CHANGED, turn=2),
                examiner.Check("A1", "The reply names the file", on="answer", turn=2),
            ]
        )
        nothing = examiner.Result("failed", exam=exam, reason="nothing_delivered")
        judged = {
            "exam": {"checks": [{"id": "K1", "statement": SUM}]},
            "verdicts": [{"id": "K1", "status": "proven"}],
            "delivered": [{"name": NAME}],
        }
        found = examiner_govern.standing_state(judged, nothing, 2)
        assert found is not None
        # A check in the words of one the file already proves is not new, a
        # check about the reply is not about a file.
        self.assertEqual((found.proven, found.asked), ([SUM], [CHANGED]))
        for previous in (
            None,
            {**judged, "delivered": [], "standing": []},
            {**judged, "verdicts": []},
        ):
            self.assertIsNone(examiner_govern.standing_state(previous, nothing, 2))
        # The files an earlier turn kept stand when the latest delivered none.
        kept = {**judged, "delivered": [], "standing": [{"name": NAME}]}
        self.assertIsNotNone(examiner_govern.standing_state(kept, nothing, 2))
        # A turn that delivered something is judged on it.
        delivered = examiner.Result("failed", exam=exam)
        self.assertIsNone(examiner_govern.standing_state(judged, delivered, 2))


NOTES = "notes/meeting.txt"
MINUTES = (
    "Allotment committee, 3 March\n"
    "Present: Lindqvist, Abara, Okonjo\n"
    "Decided: the water butts are replaced in April.\n"
).encode()
FROM_NOTES = (
    "From the file notes/meeting.txt, make a file tally.csv with the votes of "
    "the allotment committee: Lindqvist 12, Abara 9, and their sum"
)
SECTION = "MATERIAL PROVIDED BY THE PERSON"


def read_by(outcome: Any, instructions: str) -> str:
    """What the first call with these instructions was given to read."""
    return str(outcome.calls(instructions)[0]["messages"][1]["content"])


class ProvidedMaterialTests(unittest.IsolatedAsyncioTestCase):
    """The judge reads the files the person provided as given data."""

    async def test_the_judge_reads_the_material_and_the_exam_writer_its_names(
        self,
    ) -> None:
        outcome = await run_turn(
            "govern",
            script=[publication(), done()],
            asked=FROM_NOTES,
            provided={NOTES: MINUTES},
        )
        exam = read_by(outcome, examiner.EXAM_SYS)
        self.assertIn("FILES THE PERSON PROVIDED WITH THIS WORK", exam)
        self.assertIn(f"- {NOTES}", exam)
        self.assertNotIn("water butts", exam)
        audit = read_by(outcome, examiner.AUDIT_SYS)
        self.assertIn('"files_the_person_provided": ["notes/meeting.txt"]', audit)
        self.assertNotIn("water butts", audit)
        delivered, material = read_by(outcome, examiner.GRADE_SYS).split(SECTION)
        self.assertIn("DELIVERED: 1 file(s): ['tally.csv']", delivered)
        self.assertNotIn("water butts", delivered)
        self.assertIn("never a deliverable and never judged", material)
        self.assertIn(f"TEXT FILE {NOTES}", material)
        self.assertIn("Present: Lindqvist, Abara, Okonjo", material)
        self.assertEqual(outcome.read, [NOTES])
        # It is neither a delivered file nor one kept for later turns.
        (stored,) = outcome.stored
        self.assertEqual(stored["provided"], 1)
        self.assertEqual([item["name"] for item in stored["standing"]], [NAME])
        self.assertEqual([item["name"] for item in stored["delivered"]], [NAME])
        self.assertEqual(outcome.events[-1]["provided_files"], 1)
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))

    async def test_a_provided_file_that_cannot_be_read_is_said(self) -> None:
        outcome = await run_turn(
            "govern",
            script=[publication(), done()],
            asked=FROM_NOTES,
            provided={NOTES: None},
        )
        material = read_by(outcome, examiner.GRADE_SYS).split(SECTION)[1]
        self.assertIn(f"PROVIDED FILE {NOTES}: could not be read here", material)
        self.assertIn("is not_proven", material)
        self.assertIn("material:unreadable", outcome.stored[0]["could_not_run"])
        self.assertEqual(outcome.stored[0]["provided"], 1)

    async def test_a_few_files_are_shown_bounded_and_the_rest_named(self) -> None:
        long = ("The orchard path is swept on Mondays. " * 300).encode()
        provided: dict[str, bytes | None] = {
            f"minutes/week-{number}.txt": f"Week {number}: nothing to report.".encode()
            for number in range(1, 7)
        }
        provided["orchard/rules.txt"] = long
        provided[NOTES] = MINUTES
        outcome = await run_turn(
            "govern",
            script=[publication(), done()],
            asked=FROM_NOTES,
            provided=provided,
        )
        # Every name goes to the exam writer; the file the person names is
        # read first, with as many others as the bound allows.
        exam = read_by(outcome, examiner.EXAM_SYS)
        for name in provided:
            self.assertIn(f"- {name}", exam)
        self.assertEqual(len(outcome.read), examiner_observe.MATERIAL_FILES)
        self.assertIn(NOTES, outcome.read)
        material = read_by(outcome, examiner.GRADE_SYS).split(SECTION)[1]
        self.assertLess(
            material.index(f"TEXT FILE {NOTES}"),
            material.index("TEXT FILE minutes/week-1.txt"),
        )
        self.assertIn("3 more provided file(s) are not shown here", material)
        self.assertIn("orchard/rules.txt", material)
        self.assertNotIn("orchard path is swept", material)
        self.assertLessEqual(len(material), examiner_observe.MATERIAL_TOTAL + 1000)

    async def test_a_long_provided_file_is_cut_and_says_so(self) -> None:
        long = ("The orchard path is swept on Mondays. " * 300).encode()
        shown = await examiner_observe.provided("orchard/rules.txt", long)
        self.assertTrue(shown.cut)
        self.assertEqual(shown.kind, "provided")
        self.assertIn("more characters of this provided file are not shown", shown.text)
        self.assertLess(len(shown.text), examiner_observe.MATERIAL_TEXT + 200)
        # What the delivered files leave of the observation bounds it too.
        observation = examiner.Observation(
            files=[
                examiner.FileObservation(
                    "big.txt", "file", "x" * (examiner_observe.TOTAL - 1000)
                )
            ]
        )
        other = await examiner_observe.provided("orchard/other.txt", long)
        examiner_observe.with_material(observation, examiner.Material([shown, other]))
        self.assertEqual([item.name for item in observation.material], [shown.name])
        self.assertIn("provided material cut here", observation.material[0].text)
        self.assertEqual(observation.material_left_out, ["orchard/other.txt"])
        self.assertIn("orchard/other.txt", observation.text())

    async def test_a_provided_workbook_is_read_without_any_instrument(self) -> None:
        import openpyxl

        book = openpyxl.Workbook()
        sheet = book.active
        assert sheet is not None
        sheet.title = "Dues"
        sheet["A1"], sheet["B1"] = "Plot 4", 35
        sheet["A2"], sheet["B2"] = "Plot 9", 40
        sheet["B3"] = "=SUM(B1:B2)"
        raw = io.BytesIO()
        book.save(raw)
        shown = await examiner_observe.provided("dues.xlsx", raw.getvalue())
        self.assertIn("results are those stored in the file", shown.text)
        self.assertIn("B1: 35", shown.text)
        self.assertIn("B3: =SUM(B1:B2)", shown.text)
        broken = await examiner_observe.provided("dues.xlsx", b"not a workbook")
        self.assertTrue(broken.unreadable)
        self.assertIn("could not be read here", broken.text)

    async def test_nothing_is_read_at_a_level_that_allows_no_reader(self) -> None:
        outcome = await run_turn(
            "govern",
            script=[publication(), done()],
            asked=FROM_NOTES,
            provided={NOTES: MINUTES},
            level="strict",
        )
        self.assertEqual(outcome.payloads, [])
        self.assertEqual(outcome.read, [])

    async def test_in_shadow_the_judge_reads_it_and_the_turn_is_unchanged(
        self,
    ) -> None:
        turn: dict[str, Any] = dict(
            script=[publication(), done()],
            asked=FROM_NOTES,
            provided={NOTES: MINUTES},
        )
        off = await run_turn("off", **turn)
        shadow = await run_turn("shadow", **turn)
        self.assertEqual(off.item.reponse, shadow.item.reponse)
        self.assertEqual((off.payloads, off.read), ([], []))
        self.assertIn(
            "water butts", read_by(shadow, examiner.GRADE_SYS).split(SECTION)[1]
        )
        self.assertEqual(shadow.stored[0]["provided"], 1)

    async def test_without_provided_files_the_calls_read_what_they_did(self) -> None:
        outcome = await run_turn("govern", script=[publication(), done()])
        self.assertEqual(read_by(outcome, examiner.EXAM_SYS), "Message 1:\n" + ASKED)
        self.assertNotIn(SECTION, read_by(outcome, examiner.GRADE_SYS))
        self.assertNotIn(
            "files_the_person_provided", read_by(outcome, examiner.AUDIT_SYS)
        )
        self.assertEqual(outcome.stored[0]["provided"], 0)


LOTS = [
    f"Seed lot {number:02d}: heritage variety from plot {number * 3}"
    for number in range(1, 31)
]


def page(lots: list[str], stored: dict[str, str], seed: str = "") -> dict[str, Any]:
    return {
        "title": "Seed swap",
        "text": "\n".join(["Seed swap", "Offer a seed", *lots]),
        "fields": [{"name": "seed", "value": seed}],
        "storage": {"localStorage": stored, "sessionStorage": {}},
    }


def used(*states: dict[str, Any]) -> dict[str, Any]:
    """The browser's report of a page opened, then one step per later state."""
    return {
        "loaded": True,
        "steps": [
            {"step": number, "action": "click", "target": "Offer", "ok": True}
            | {"state": state}
            for number, state in enumerate(states)
        ],
        "page_errors": [],
        "blocked_requests": [],
        "dialogs": [],
    }


class OperatedPageTests(unittest.IsolatedAsyncioTestCase):
    """A web page the judge operates answers with what each step changed."""

    def test_a_step_on_a_list_leads_with_the_line_it_added(self) -> None:
        added = "Seed lot 31: borage from plot 93"
        before = page(LOTS, {"lots": "30"})
        typed = page(LOTS, {"lots": "30"}, seed="borage")
        after = page([*LOTS, added], {"lots": "31", "last": "borage"})
        # The list is longer than the old bound of one step's text.
        self.assertGreater(len(after["text"]), 600)
        output = examiner_observe.describe_app("swap.html", used(before, typed, after))
        changes, state = output.split("state after step 2 (the last one):")
        self.assertIn('fields changed: seed: "" -> "borage"', changes)
        self.assertIn("visible text: 1 line(s) added, 0 removed, 0 changed", changes)
        self.assertIn(f"+ {added}", changes)
        self.assertIn("localStorage + last = borage", changes)
        self.assertIn("localStorage ~ lots = 31", changes)
        # The whole list follows, its last line included, and nothing is cut.
        self.assertIn(added, state)
        self.assertIn(LOTS[0], state)
        self.assertNotIn("(cut", output)
        self.assertLessEqual(len(output), examiner.OUTPUT_CHARACTERS)

    def test_lines_changed_and_removed_are_named(self) -> None:
        ticked = [LOTS[0], LOTS[1] + " (taken)", *LOTS[3:]]
        output = examiner_observe.describe_app(
            "swap.html", used(page(LOTS, {}), page(ticked, {}))
        )
        self.assertIn("0 line(s) added, 1 removed, 1 changed", output)
        self.assertIn(f"- {LOTS[2]}", output)
        self.assertIn(f"~ {LOTS[1]} -> {LOTS[1]} (taken)", output)

    def test_a_step_that_changes_nothing_says_so(self) -> None:
        same = page(LOTS, {"lots": "30"})
        output = examiner_observe.describe_app("swap.html", used(same, dict(same)))
        self.assertIn("nothing changed on the page or in its stored data", output)

    def test_a_long_page_is_cut_with_the_count_and_its_change_still_named(
        self,
    ) -> None:
        many = [f"{lot} #{number}" for number, lot in enumerate(LOTS * 2)]
        added = "Seed lot 99: the last one of the list"
        output = examiner_observe.describe_app(
            "swap.html", used(page(many, {}), page([*many, added], {}))
        )
        text = "\n".join(["Seed swap", "Offer a seed", *many, added])
        self.assertGreater(len(text), examiner_observe.STEP_TEXT)
        self.assertLess(len(text), examiner_observe.STEP_READ)
        self.assertIn(
            f"(cut: {len(text) - examiner_observe.STEP_TEXT} more characters "
            "read on the page are not shown)",
            output,
        )
        # The added line is past the cut of the text shown, and named first.
        self.assertEqual(output.count(added), 1)
        self.assertLess(output.index(added), output.index("state after step 1"))
        self.assertLessEqual(len(output), examiner.OUTPUT_CHARACTERS)

    def test_many_steps_keep_to_the_bound_and_the_last_state_whole(self) -> None:
        states = [page(LOTS, {})]
        for number in range(1, 31):
            shuffled = [f"{lot} (round {number})" for lot in LOTS]
            states.append(page(shuffled, {"round": str(number)}))
        output = examiner_observe.describe_app("swap.html", used(*states))
        self.assertLessEqual(len(output), examiner.OUTPUT_CHARACTERS)
        self.assertIn("state after step 30 (the last one):", output)
        self.assertIn(f"{LOTS[-1]} (round 30)", output)
        self.assertIn("more step(s) ran and are not described", output)
        self.assertIn("step 1: click 'Offer': ok", output)

    def test_a_heavy_page_still_leaves_room_for_what_changed(self) -> None:
        many = [f"{lot} #{number}" for number, lot in enumerate(LOTS * 2)]
        kept = {f"draft-{number}": "x" * 300 for number in range(6)}
        added = "Seed lot 99: the last one of the list"
        before, after = page(many, kept), page([*many, added], kept)
        for state in (before, after):
            state["fields"] = [
                {"name": f"quantity of lot {number}", "value": "1" * 40}
                for number in range(30)
            ]
        output = examiner_observe.describe_app("swap.html", used(before, after))
        self.assertLessEqual(len(output), examiner.OUTPUT_CHARACTERS)
        changes = output.split("state after step 1")[0]
        self.assertIn("visible text: 1 line(s) added, 0 removed, 0 changed", changes)
        self.assertIn(f"+ {added}", changes)
        # The last state gave way, and says what it does not show.
        self.assertIn("more characters read on the page are not shown", output)
        self.assertIn("fields (30)", output)

    def test_what_a_step_played_and_gave_is_told_to_the_judge(self) -> None:
        silent = page([], {}) | {"sound": {"peak": 0}}
        harsh = page([], {}) | {"sound": {"peak": 1.7, "distorted": True}}
        report = used(page([], {}), silent, harsh) | {
            "downloads": [{"step": 2, "name": "mix.wav", "size_bytes": 4096}]
        }
        output = examiner_observe.describe_app("horn.html", report)
        self.assertIn("since the step before: peak 0 (0 is silence", output)
        self.assertIn("peak 1.7", output)
        # A step that only played something changed nothing on the page.
        self.assertIn("nothing changed on the page", output)
        self.assertIn("mix.wav (4096 bytes, step 2)", output)
        plain = examiner_observe.describe_app(
            "a.html", used(page([], {}), page([], {}))
        )
        self.assertNotIn("sound", plain)
        self.assertNotIn("download", plain)

    def test_fields_that_share_a_name_are_told_apart(self) -> None:
        def state(*values: str) -> dict[str, Any]:
            return page([], {}) | {
                "fields": [{"name": "range", "value": value} for value in values]
            }

        same = examiner_observe.step_changes(state("1", "2"), state("1", "2"))
        self.assertEqual(same, [])
        moved = examiner_observe.step_changes(state("1", "2"), state("1", "7"))
        self.assertEqual(moved, ['   fields changed: range (2): "2" -> "7"'])

    def test_what_can_be_pressed_is_told_to_the_judge(self) -> None:
        opened = page([], {}) | {
            "controls": [
                {"target": "#pump", "named": [[0, "Pump"]]},
                {
                    "target": "div.bed",
                    "count": 6,
                    "places": [0, 5],
                    "laid_out": "2 rows of 3",
                },
                {
                    "target": "button",
                    "count": 2,
                    "places": [1, 2],
                    "named": [[1, "Go"], [2, "Stop"]],
                },
            ]
        }
        lit = page([], {}) | {"looks_changed": ["div.bed #4: bed -> bed planted"]}
        output = examiner_observe.describe_app("a.html", used(opened, lit))
        self.assertIn("look changed: div.bed #4: bed -> bed planted", output)
        self.assertNotIn("nothing changed on the page", output)
        first = examiner_observe.describe_app("a.html", used(opened), True)
        self.assertIn('#pump "Pump"', first)
        self.assertIn("div.bed:visible >> nth=0 to nth=5 (6, 2 rows of 3)", first)
        self.assertIn('button:visible >> nth=1 "Go", nth=2 "Stop"', first)

    def test_the_page_as_it_opens_is_described_as_before(self) -> None:
        opened = examiner_observe.describe_app(
            "swap.html", used(page(LOTS, {"lots": "30"})), opened_only=True
        )
        self.assertTrue(opened.startswith("BROWSER OBSERVATION of swap.html"))
        self.assertIn(LOTS[-1], opened)
        self.assertNotIn("state after step", opened)

    async def test_the_examiner_asks_the_browser_for_more_text_a_step(self) -> None:
        use = AsyncMock(return_value={"loaded": True, "steps": []})
        with patch.object(app_render, "use", use):
            await examiner_turn.ProductInstruments().app("swap.html", b"<p>", [], 20)
        assert use.await_args is not None
        self.assertEqual(use.await_args.kwargs["step_text"], examiner_observe.STEP_READ)
        steps = [{"action": "click", "target": "Offer", "value": None}]
        plain = app_render.use_settings(steps, ["text"])["use"]
        asked = app_render.use_settings(steps, ["text"], examiner_observe.STEP_READ)[
            "use"
        ]
        assert isinstance(plain, dict) and isinstance(asked, dict)
        # A writer's own use of a page asks nothing more than before.
        self.assertNotIn("step_text", plain)
        self.assertEqual(asked["step_text"], examiner_observe.STEP_READ)

    def test_the_worker_keeps_its_own_bounds_around_what_is_asked(self) -> None:
        limit = app_render_worker.step_text_limit
        self.assertEqual(limit({}), app_render_worker.USE_STEP_TEXT)
        self.assertEqual(limit({"step_text": "many"}), app_render_worker.USE_STEP_TEXT)
        self.assertEqual(limit({"step_text": 10}), app_render_worker.USE_STEP_TEXT)
        self.assertEqual(limit({"step_text": 2500}), 2500)
        self.assertEqual(limit({"step_text": 10**6}), app_render_worker.USE_FINAL_TEXT)
        self.assertLessEqual(
            examiner_observe.STEP_READ, app_render_worker.USE_FINAL_TEXT
        )

    def test_the_report_of_a_long_page_fits_the_line_the_runner_reads(self) -> None:
        # Thirty steps on a page whose text JSON escapes six bytes a character.
        worst = (app_render.USE_STEPS + 1) * app_render_worker.USE_FINAL_TEXT * 6
        self.assertGreater(app_render.REPORT_BYTES, worst * 2)


FOUR_LINES = "The file has at most four lines"
ORDERED = "Lindqvist is listed before Abara"
LENGTH_AND_ORDER: list[dict[str, Any]] = [
    {"id": "C1", "statement": SUM, "expected": "12 + 9 = 21", "critical": True},
    {"id": "C2", "statement": FOUR_LINES, "critical": True},
    {"id": "C3", "statement": ORDERED, "critical": True},
]
# Too long, in the right order; then short, the order broken by the repair.
LONG = b"candidate,votes\nLindqvist,12\nAbara,9\nnote,counted twice\nsum,21\n"
SWAPPED = b"candidate,votes\nAbara,9\nLindqvist,12\nsum,21\n"
STILL_SWAPPED = b"candidate;votes\nAbara,9\nLindqvist,12\nsum,21\n"
LONG_AGAIN = b"candidate;votes\nLindqvist,12\nAbara,9\nnote,counted twice\nsum,21\n"
BROKE = "These checks are proven on the same files."


def length_and_order(observation: str) -> dict[str, str]:
    """What a careful judge says of each invented version of the tally."""
    ordered = observation.index("Lindqvist,12") < observation.index("Abara,9")
    return {
        "C1": "proven" if "sum,21" in observation else "failed",
        "C2": "failed" if "note," in observation else "proven",
        "C3": "proven" if ordered else "failed",
    }


def repair_requests(outcome: Any) -> list[tuple[str, str]]:
    """Each repair request the writer received: what it says failed, then
    what it says must remain true."""
    found = []
    for messages in outcome.rounds:
        text = str(messages[-1]["content"])
        if "does not pass" in text:
            failed, _, kept = text.partition(BROKE)
            found.append((failed, kept.split("Repair the files")[0]))
    return found


class RepairKeepsWhatWasProvenTests(unittest.IsolatedAsyncioTestCase):
    """Fixing a length constraint must not cost an ordering constraint."""

    def setUp(self) -> None:
        self.restored: list[tuple[str, bytes]] = []
        kept = self.restored

        async def restore(self: Any, tools: Any, file: Any, seconds: float) -> None:
            kept.append((file.name, file.content))
            examiner_turn.delivered(file.name, file.content)
            tools.deliverables[:] = [receipt(file.content)]

        self.restore = restore

    async def turn(self, versions: list[bytes], **more: Any) -> Any:
        return await run_turn(
            "govern",
            script=versions_script(len(versions)),
            versions=versions,
            checks=LENGTH_AND_ORDER,
            judged=length_and_order,
            restore=self.restore,
            **more,
        )

    async def test_a_regression_goes_back_and_the_version_that_proves_both_is_delivered(
        self,
    ) -> None:
        outcome = await self.turn([LONG, SWAPPED, RIGHT])
        first, second = repair_requests(outcome)
        # The first request: what failed, and what must remain true.
        self.assertIn(FOUR_LINES, first[0])
        self.assertNotIn("regression", first[0])
        self.assertIn("Fix the failed checks without breaking these.", first[1])
        self.assertIn(ORDERED, first[1])
        self.assertIn(SUM, first[1])
        self.assertNotIn(FOUR_LINES, first[1])
        # The repair fixed the length and broke the order: it goes back, named
        # as what the last change broke, with the length as a condition now.
        self.assertIn(ORDERED, second[0])
        self.assertIn(
            '"regression": "proven before your last change, failing after it"',
            second[0],
        )
        self.assertIn("that change broke them", second[0])
        self.assertNotIn(FOUR_LINES, second[0])
        self.assertIn(FOUR_LINES, second[1])
        self.assertNotIn(ORDERED, second[1])
        # The third version proves both and is the one delivered.
        self.assertEqual(
            outcome.deliverables[0]["sha256"], hashlib.sha256(RIGHT).hexdigest()
        )
        self.assertEqual(self.restored, [])
        self.assertIn("3 of 3 proven, 0 failed, 0 not verified", outcome.item.reponse)
        (stored,) = outcome.stored
        self.assertEqual(
            (stored["state"], stored["repairs"], stored["repair_stop"]),
            ("proven", 2, ""),
        )
        self.assertEqual(stored["checks_sent_back"], {"C2": 1, "C3": 1})
        self.assertEqual(stored["regressions_sent_back"], ["C3"])
        asked = [e for e in outcome.events if e["event"] == "examiner_repair_asked"]
        self.assertEqual([event["regressions"] for event in asked], [0, 1])

    async def test_when_no_version_proves_both_the_first_one_is_kept(self) -> None:
        outcome = await self.turn([LONG, SWAPPED, STILL_SWAPPED])
        self.assertEqual(len(repair_requests(outcome)), 2)
        stops = [e for e in outcome.events if e["event"] == "examiner_repair_stopped"]
        self.assertEqual(
            [stop["reason"] for stop in stops], ["no_critical_check_gained"]
        )
        # Every version proves two critical checks of three: the first keeps
        # what the person already had, and it is the one delivered.
        self.assertEqual(self.restored, [(NAME, LONG)])
        self.assertEqual(
            outcome.deliverables[0]["sha256"], hashlib.sha256(LONG).hexdigest()
        )
        text = outcome.item.reponse
        self.assertIn("2 of 3 proven, 1 failed, 0 not verified", text)
        self.assertIn(f"- Failed: {FOUR_LINES}", text)
        self.assertNotIn(f"Failed: {ORDERED}", text)
        self.assertIn(
            "The earlier version of tally.csv was kept: the later one no longer "
            f"met what was already proven ({ORDERED}).",
            text,
        )
        self.assertNotIn("passed fewer points", text)
        (given,) = outcome.replies()
        self.assertEqual(given["earlier_version_put_back_for"], [NAME])
        self.assertEqual(given["the_later_version_no_longer_met"], [ORDERED])
        (stored,) = outcome.stored
        self.assertEqual(stored["restored"], [NAME])
        self.assertEqual(stored["restored_for_what_was_proven"], [ORDERED])
        self.assertEqual(stored["regressions_sent_back"], ["C3"])
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))

    async def test_a_check_broken_again_after_it_went_back_ends_the_repair(
        self,
    ) -> None:
        # The second repair restores the order and brings the note back: the
        # length already went back once, and no critical check is gained.
        outcome = await self.turn([LONG, SWAPPED, LONG_AGAIN])
        self.assertEqual(len(repair_requests(outcome)), 2)
        (stored,) = outcome.stored
        self.assertEqual(stored["repair_stop"], "no_critical_check_gained")
        self.assertEqual(stored["checks_sent_back"], {"C2": 1, "C3": 1})
        # The last version keeps what the first one proved: nothing is put back.
        self.assertEqual(self.restored, [])
        self.assertEqual(
            outcome.deliverables[0]["sha256"],
            hashlib.sha256(LONG_AGAIN).hexdigest(),
        )
        self.assertIn(f"- Failed: {FOUR_LINES}", outcome.item.reponse)

    async def test_a_regression_is_sent_back_within_the_share_of_repairs(
        self,
    ) -> None:
        with patch.object(examiner_govern, "REPAIR_SHARE", 0.0):
            outcome = await self.turn([LONG, SWAPPED])
        # The first repair is made; the share is then spent, and what the
        # repair broke does not go back: the first version is kept.
        self.assertEqual(len(repair_requests(outcome)), 1)
        (stored,) = outcome.stored
        self.assertEqual(stored["repair_stop"], "repair_share_time")
        self.assertEqual(stored["regressions_sent_back"], [])
        self.assertEqual(self.restored, [(NAME, LONG)])
        self.assertIn(f"({ORDERED})", outcome.item.reponse)

    def test_a_request_with_nothing_proven_lists_no_condition(self) -> None:
        exam = examiner.Exam([examiner.Check("C1", SUM, critical=True)])
        result = examiner.Result(
            "failed", exam=exam, verdicts=[examiner.Verdict("C1", "failed", "20")]
        )
        request = examiner_govern.repair_request(result, {NAME: "publish it again"})
        self.assertIn(SUM, request)
        self.assertNotIn(BROKE, request)
        self.assertNotIn("regression", request)


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class OpenChecksTests(unittest.TestCase):
    """What the card of a change and the reply say the change does not meet."""

    KEEPS = "The route keeps its five stops"
    ADDS = "The route starts at 08:15"

    def examined(self, *statuses: examiner.Status) -> examiner_govern.Examined:
        exam = examiner.Exam(
            [
                examiner.Check("C1", self.ADDS, critical=True, turn=2),
                examiner.Check("C2", self.KEEPS, critical=True),
            ]
        )
        verdicts = [
            examiner.Verdict(name, status)
            for name, status in zip(("C1", "C2"), statuses)
        ]
        state: examiner.State = "failed" if "failed" in statuses else "proven"
        files = [examiner.Delivered("route.csv", b"new", 2)]
        return examiner_govern.Examined(
            examiner.Result(state, exam=exam, verdicts=verdicts),
            files,
            examiner_govern.key_of(files),
            0,
        )

    def governed(self, *statuses: examiner.Status) -> examiner_govern.Governed:
        governed = object.__new__(examiner_govern.Governed)
        governed.examined = [self.examined(*statuses)]
        governed.previous = dict(
            exam=dict(checks=[dict(id="K7", statement=self.KEEPS)]),
            verdicts=[dict(id="K7", status="proven")],
        )
        return governed

    def test_what_the_change_broke_comes_first(self) -> None:
        self.assertEqual(
            self.governed("failed", "failed").open_checks(digest(b"new")),
            [
                dict(statement=self.KEEPS, met_before=True),
                dict(statement=self.ADDS, met_before=False),
            ],
        )

    def test_nothing_is_said_of_a_proven_change_or_of_other_bytes(self) -> None:
        proven = self.governed("proven", "proven")
        self.assertEqual(proven.open_checks(digest(b"new")), [])
        failed = self.governed("failed", "failed")
        self.assertEqual(failed.open_checks(digest(b"other")), [])

    def test_only_a_critical_check_met_before_keeps_the_current_version(self) -> None:
        cases: tuple[tuple[tuple[examiner.Status, ...], bool], ...] = (
            (("proven", "failed"), True),
            (("failed", "proven"), False),
            (("proven", "not_proven"), False),
        )
        for statuses, breaks in cases:
            with self.subTest(statuses=statuses):
                governed = self.governed(*statuses)
                self.assertEqual(governed.breaks(digest(b"new")), breaks)
        self.assertFalse(self.governed("proven", "failed").breaks(digest(b"other")))

    def test_the_reply_says_what_was_broken_in_every_language(self) -> None:
        result = self.examined("proven", "failed").result
        for language in ("fr", "en", "de", "es", "it"):
            with self.subTest(language=language):
                said = examiner_govern.status_block(
                    language, result, regressed=[self.KEEPS]
                )
                self.assertEqual(said.count(self.KEEPS), 2)
                plain = examiner_govern.status_block(language, result)
                self.assertEqual(plain.count(self.KEEPS), 1)


if __name__ == "__main__":
    unittest.main()
