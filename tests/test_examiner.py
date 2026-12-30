"""The examiner: a result is presumed not done until proven (examiner.py)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import io
import json
import os
import tempfile
import unittest
from collections.abc import Sequence
from typing import Any
from unittest.mock import Mock, patch

from packages import privacy
from services.orchestrator import examiner, examiner_observe, examiner_store
from services.orchestrator import examiner_turn
from services.orchestrator.examiner import (
    Check,
    Delivered,
    Exam,
    Observation,
    Pages,
    Reply,
    Result,
    Role,
    TestRun,
    Unavailable,
    Usage,
    Verdict,
)


class FakeModel:
    """Answers each role from its own queue: a dict is sent as JSON, a text
    as it is, an exception is raised."""

    def __init__(self, **replies: list[Any]) -> None:
        self.replies = {role: list(items) for role, items in replies.items()}
        self.seen: list[tuple[str, list[dict[str, Any]]]] = []

    async def complete(
        self,
        role: Role,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        seconds: float,
    ) -> Reply:
        self.seen.append((role, messages))
        queue = self.replies.get(role) or []
        if not queue:
            raise AssertionError(f"unexpected {role} call")
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        text = item if isinstance(item, str) else json.dumps(item)
        return Reply(text, Decimal("0.002"))

    def roles(self) -> list[str]:
        return [role for role, _ in self.seen]


class FakeInstruments:
    """Instruments of a test: each answers what the test gave it, or is
    unavailable."""

    def __init__(
        self,
        computed: dict[tuple[str, str], Any] | None = None,
        pages: Pages | None = None,
        what_if: dict[str, Any] | None = None,
        app: dict[str, Any] | None = None,
        tests: TestRun | None = None,
    ) -> None:
        self.computed = computed
        self.laid_out = pages
        self.what_if_result = what_if
        self.app_result = app
        self.test_run = tests
        self.used: list[tuple[str, Any]] = []

    async def recalculate(self, name: str, content: bytes, seconds: float) -> bytes:
        import openpyxl

        self.used.append(("recalculate", name))
        if self.computed is None:
            raise Unavailable("office_engine_unavailable")
        book = openpyxl.load_workbook(io.BytesIO(content))
        for (sheet, cell), value in self.computed.items():
            book[sheet][cell] = value
        output = io.BytesIO()
        book.save(output)
        return output.getvalue()

    async def what_if(
        self,
        name: str,
        content: bytes,
        edits: list[dict[str, Any]],
        read: list[str],
        seconds: float,
    ) -> dict[str, Any]:
        self.used.append(("what_if", (name, edits, read)))
        if self.what_if_result is None:
            raise Unavailable("no_workspace")
        return self.what_if_result

    async def pages(self, name: str, content: bytes, seconds: float) -> Pages:
        self.used.append(("pages", name))
        if self.laid_out is None:
            raise Unavailable("render_unavailable")
        return self.laid_out

    async def app(
        self, name: str, content: bytes, steps: list[dict[str, Any]], seconds: float
    ) -> dict[str, Any]:
        self.used.append(("app", (name, steps)))
        if self.app_result is None:
            raise Unavailable("app_runtime_unavailable")
        return self.app_result

    async def tests(self, names: Sequence[str], seconds: float) -> TestRun | None:
        return self.test_run


def dues_workbook() -> bytes:
    """An invented club ledger: two typed fees and their sum, saved by a
    script (so the formula holds no stored result)."""
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.title = "Dues"
    for row in (("Member", "Fee"), ("Okonkwo", 40), ("Varga", 55)):
        sheet.append(row)
    sheet["A4"], sheet["B4"] = "Total", "=SUM(B2:B3)"
    book.create_sheet("Notes")["A1"] = "Fees are yearly"
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def harvest_deck() -> bytes:
    from pptx import Presentation

    deck = Presentation()
    for title, body in (
        ("Orchard harvest plan", "Three weeks, two crews"),
        ("Week one", "Early pears on the north rows"),
    ):
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = title
        slide.placeholders[1].text = body
    output = io.BytesIO()
    deck.save(output)
    return output.getvalue()


def lease_document() -> bytes:
    from docx import Document

    document = Document()
    document.add_heading("Boathouse lease", level=1)
    document.add_paragraph("The rowing club rents the east shed for two seasons.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Season", "Rent"
    table.cell(1, 0).text, table.cell(1, 1).text = "Spring", "310"
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def flag_image() -> bytes:
    from PIL import Image

    picture = Image.new("RGB", (300, 200), (200, 30, 30))
    picture.paste((20, 60, 180), (0, 0, 300, 50))
    output = io.BytesIO()
    picture.save(output, "PNG")
    return output.getvalue()


# The profiles served on a plain instance: the public ones, on their own models.
SERVED = {
    "ATLAS_HIDDEN_PROFILES": "",
    "ATLAS_PROVIDER": "",
    "ATLAS_EXAMINER_PROFILE": "",
    "ATLAS_EXAMINER_SECOND_PROFILE": "",
}

EXAM = Exam(
    [
        Check("C1", "The total of the fees is 95", "computed", "file", "40 + 55", True),
        Check("C2", "Each member has a fee", "presence", "file", "", False),
    ]
)
MESSAGES = ["A ledger of the rowing club's dues: Okonkwo 40, Varga 55, with a total"]


def verdicts(**statuses: str) -> dict[str, Any]:
    return {
        "verdicts": [
            {"id": name, "status": status, "evidence": f"read for {name}"}
            for name, status in statuses.items()
        ],
        "summary": "read",
    }


class OverallTests(unittest.TestCase):
    def state(self, **statuses: str) -> str:
        return examiner.overall(
            EXAM,
            [Verdict(name, status) for name, status in statuses.items()],  # type: ignore[arg-type]
        )

    def test_a_critical_failure_fails_the_result(self) -> None:
        self.assertEqual(self.state(C1="failed", C2="proven"), "failed")

    def test_a_secondary_failure_or_an_unproven_critical_check_is_partial(self) -> None:
        self.assertEqual(self.state(C1="proven", C2="failed"), "partial")
        self.assertEqual(self.state(C1="not_proven", C2="proven"), "partial")

    def test_proven_needs_every_critical_check_proven_and_no_failure(self) -> None:
        self.assertEqual(self.state(C1="proven", C2="proven"), "proven")
        self.assertEqual(self.state(C1="proven", C2="not_proven"), "proven")

    def test_a_disputed_check_is_open_whatever_its_weight(self) -> None:
        # A failure found and not confirmed is never part of a proof: the
        # secondary check as the critical one, and alone as with others.
        def state(*disputed: str, **statuses: str) -> str:
            return examiner.overall(
                EXAM,
                [
                    Verdict(name, status, disputed=name in disputed)  # type: ignore[arg-type]
                    for name, status in statuses.items()
                ],
            )

        self.assertEqual(state("C2", C1="proven", C2="not_proven"), "partial")
        self.assertEqual(state("C1", C1="not_proven", C2="proven"), "partial")
        self.assertEqual(state("C1", C1="not_proven", C2="not_proven"), "partial")
        self.assertEqual(state("C1", "C2", C1="not_proven", C2="not_proven"), "partial")
        self.assertEqual(state(C1="proven", C2="not_proven"), "proven")

    def test_nothing_established_is_never_proven(self) -> None:
        self.assertEqual(self.state(C1="not_proven", C2="not_proven"), "not_proven")
        self.assertEqual(examiner.overall(EXAM, []), "not_proven")
        self.assertEqual(examiner.overall(None, []), "not_proven")


class ExamTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_audit_drops_a_requirement_the_person_did_not_state(self) -> None:
        draft = {
            "checks": [
                {"id": "C1", "statement": "The total is 95", "critical": True},
                {"id": "C2", "statement": "The sheet can be sorted by fee"},
                {"id": "C3", "statement": "The reply names the file", "on": "answer"},
            ]
        }
        audited = {"checks": [draft["checks"][0], draft["checks"][2]]}
        model = FakeModel(exam=[draft], audit=[audited])
        usage = Usage()
        exam = await examiner.write_exam(MESSAGES, model, usage)
        assert exam is not None
        self.assertTrue(exam.audited)
        self.assertEqual([check.id for check in exam.draft], ["C1", "C2", "C3"])
        self.assertEqual([check.id for check in exam.checks], ["C1", "C3"])
        self.assertEqual([check.id for check in exam.file_checks()], ["C1"])
        self.assertEqual(model.roles(), ["exam", "audit"])
        # The exam is written from the person's words alone.
        self.assertIn(MESSAGES[0], model.seen[0][1][1]["content"])
        self.assertEqual((usage.calls, usage.failed), (2, []))
        self.assertEqual(usage.cost_eur, Decimal("0.004"))

    async def test_a_failed_audit_leaves_the_draft_and_is_recorded(self) -> None:
        draft = {"checks": [{"id": "C1", "statement": "The total is 95"}]}
        # The audit fails, is made once more and fails again.
        model = FakeModel(exam=[draft], audit=[TimeoutError(), TimeoutError()])
        usage = Usage()
        exam = await examiner.write_exam(MESSAGES, model, usage)
        assert exam is not None
        self.assertFalse(exam.audited)
        self.assertEqual([check.id for check in exam.checks], ["C1"])
        self.assertEqual(
            [(failed.call, failed.cause) for failed in usage.failed],
            [("audit", "timeout")],
        )
        self.assertEqual(
            [(again.call, again.cause) for again in usage.retried],
            [("audit", "timeout")],
        )

    async def test_an_exam_that_cannot_be_written_is_no_exam(self) -> None:
        usage = Usage()
        refused = RuntimeError("the provider said something")
        model = FakeModel(exam=[refused, refused])
        self.assertIsNone(await examiner.write_exam(MESSAGES, model, usage))
        self.assertEqual(usage.failed[0].cause, "RuntimeError")
        self.assertEqual(model.roles(), ["exam", "exam"])

    async def test_a_call_that_fails_once_is_made_again(self) -> None:
        draft = {"checks": [{"id": "C1", "statement": "The total is 95"}]}
        for first in (TimeoutError(), "", RuntimeError("busy")):
            with self.subTest(first=type(first).__name__):
                model = FakeModel(exam=[first, draft], audit=[draft])
                usage = Usage()
                exam = await examiner.write_exam(MESSAGES, model, usage)
                assert exam is not None
                self.assertTrue(exam.audited)
                # Nothing failed in the end, and the second attempt is counted.
                self.assertEqual(usage.failed, [])
                self.assertEqual(len(usage.retried), 1)
                self.assertEqual(usage.calls, 3)

    async def test_a_call_that_may_not_be_made_is_not_made_again(self) -> None:
        usage = Usage()
        model = FakeModel(exam=[Unavailable("privacy_level")])
        self.assertIsNone(await examiner.write_exam(MESSAGES, model, usage))
        self.assertEqual(model.roles(), ["exam"])
        self.assertEqual((usage.retried, usage.failed[0].cause), ([], "privacy_level"))

    async def test_no_second_attempt_without_the_time_for_it(self) -> None:
        usage = Usage()
        model = FakeModel(exam=[TimeoutError()])
        self.assertIsNone(await examiner.write_exam(MESSAGES, model, usage, seconds=10))
        self.assertEqual(model.roles(), ["exam"])
        self.assertEqual(usage.retried, [])

    async def test_a_caller_may_let_a_call_that_still_writes_run_longer(self) -> None:
        waits: list[float] = []

        class Slow(FakeModel):
            def bound(self, seconds: float) -> float:
                waits.append(seconds)
                return seconds + 200

        model = Slow(exam=[{"checks": [{"id": "C1", "statement": "x"}]}], audit=[{}])
        await examiner.write_exam(MESSAGES, model, Usage())
        self.assertEqual(waits[0], examiner.CALL_SECONDS)


class JudgementTests(unittest.IsolatedAsyncioTestCase):
    def files(self) -> list[Delivered]:
        return [Delivered("dues.xlsx", dues_workbook(), 1)]

    async def examine(
        self, model: FakeModel, instruments: FakeInstruments | None = None
    ) -> Result:
        return await examiner.examine(
            MESSAGES,
            self.files(),
            model,
            instruments or FakeInstruments(computed={("Dues", "B4"): 95}),
            exam=EXAM,
        )

    async def test_checks_shown_by_the_observation_are_proven(self) -> None:
        model = FakeModel(judge=[verdicts(C1="proven", C2="proven")])
        result = await self.examine(model)
        self.assertEqual(result.state, "proven")
        self.assertEqual(model.roles(), ["judge"])
        # The judge read the observation of the file, not the file's name alone.
        self.assertIn("B4: =SUM(B2:B3)   => 95", model.seen[0][1][1]["content"])
        self.assertEqual(examiner.counts(result)["proven"], 2)

    async def test_a_failed_judge_call_proves_nothing(self) -> None:
        model = FakeModel(judge=[TimeoutError(), TimeoutError()])
        result = await self.examine(model)
        self.assertEqual(
            [verdict.status for verdict in result.verdicts],
            ["not_proven", "not_proven"],
        )
        self.assertEqual(result.state, "not_proven")
        self.assertIn("timeout", result.verdicts[0].evidence)
        numbers = examiner.counts(result)
        self.assertEqual(numbers["failed_call_causes"], ["judge:timeout"])
        self.assertEqual((numbers["proven"], numbers["failed_calls"]), (0, 1))
        # The call was made a second time before it was given up, and the
        # observation of the files is kept whatever the judge could do.
        self.assertEqual(
            (numbers["retries"], numbers["retry_causes"]), (1, ["judge:timeout"])
        )
        self.assertIn("B4: =SUM(B2:B3)   => 95", result.observation)
        self.assertGreater(numbers["observation_chars"], 0)

    async def test_a_judge_call_that_times_out_once_is_made_again(self) -> None:
        model = FakeModel(judge=[TimeoutError(), verdicts(C1="proven", C2="proven")])
        result = await self.examine(model)
        self.assertEqual(result.state, "proven")
        numbers = examiner.counts(result)
        self.assertEqual((numbers["retries"], numbers["failed_calls"]), (1, 0))
        self.assertEqual(numbers["retry_causes"], ["judge:timeout"])

    async def test_checks_settled_before_a_failed_round_are_kept(self) -> None:
        settled = dict(
            verdicts(C1="proven"),
            what_if={
                "file": "dues.xlsx",
                "set": [{"sheet": "Dues", "cell": "B2", "value": 145}],
                "read": ["Dues!B4"],
            },
        )
        model = FakeModel(judge=[settled, TimeoutError(), TimeoutError()])
        instruments = FakeInstruments(
            computed={("Dues", "B4"): 95},
            what_if={"changed": [], "changed_count": 0, "unchanged_count": 1},
        )
        result = await self.examine(model, instruments)
        by_id = {verdict.id: verdict for verdict in result.verdicts}
        # The round that failed does not erase what an earlier round settled.
        self.assertEqual(by_id["C1"].status, "proven")
        self.assertEqual(by_id["C2"].status, "not_proven")
        self.assertIn("timeout", by_id["C2"].evidence)
        self.assertEqual([name for name, _ in instruments.used][-1], "what_if")
        self.assertEqual(len(result.rounds), 1)
        self.assertGreater(result.judge_seconds, 0)

    async def test_a_failed_round_goes_on_from_the_settled_checks_alone(self) -> None:
        settled = dict(
            verdicts(C1="proven"),
            what_if={
                "file": "dues.xlsx",
                "set": [{"sheet": "Dues", "cell": "B2", "value": 145}],
                "read": ["Dues!B4"],
            },
        )
        model = FakeModel(judge=[settled, TimeoutError(), verdicts(C2="proven")])
        instruments = FakeInstruments(
            computed={("Dues", "B4"): 95},
            what_if={"changed": [], "changed_count": 0, "unchanged_count": 1},
        )
        result = await self.examine(model, instruments)
        self.assertEqual(result.state, "proven")
        # The second attempt of the failed round reads the observation and
        # the check still open: not the settled one, not the rounds made.
        first, failed, again = [messages for _, messages in model.seen]
        # (The lists are the judge's own conversations, as they stand now.)
        self.assertIs(first, failed)
        self.assertIsNot(again, failed)
        self.assertIn("what_if", failed[2]["content"])
        self.assertEqual(
            [message["role"] for message in again], ["system", "user", "assistant"]
        )
        asked = json.loads(again[1]["content"].split("\n\nOBSERVATION", 1)[0])
        self.assertEqual([check["id"] for check in asked["exam"]], ["C2"])
        self.assertEqual(asked["already_settled"], ["C1"])
        # What the action of the first round returned is not asked again.
        (made,) = asked["actions_already_made"]
        self.assertEqual(made["action"]["what_if"]["file"], "dues.xlsx")
        self.assertIn("unchanged", made["returned"])
        self.assertIn("B4: =SUM(B2:B3)   => 95", again[1]["content"])
        numbers = examiner.counts(result)
        self.assertEqual((numbers["retries"], numbers["failed_calls"]), (1, 0))

    async def test_a_second_attempt_that_cannot_finish_is_not_made(self) -> None:
        clock = [0.0]

        class Slow(FakeModel):
            """Each call takes 100 s of the examiner's clock."""

            async def complete(self, *args: Any, **kwargs: Any) -> Reply:
                clock[0] += 100.0
                return await super().complete(*args, **kwargs)

        def reduced() -> list[dict[str, Any]]:
            return [{"role": "user", "content": "what is left"}]

        messages = [{"role": "user", "content": "x"}]
        with patch.object(examiner, "time", Mock(monotonic=lambda: clock[0])):
            # The failed attempt took most of what its caller had (100 s of
            # 150): nothing is started that could not end, and the failure is
            # concluded at once.
            usage, model = Usage(), Slow(judge=[TimeoutError(), "late"])
            reply = await examiner._ask(
                model, usage, "judge", messages, 100, 120.0, again=150.0
            )
            self.assertIsNone(reply)
            self.assertEqual((model.roles(), usage.retried), (["judge"], []))
            self.assertEqual(usage.failed[0].cause, "timeout")
            # With as much time left as the first attempt took, it is made.
            usage, model = Usage(), Slow(judge=[TimeoutError(), "in time"])
            reply = await examiner._ask(
                model, usage, "judge", messages, 100, 120.0, again=200.0
            )
            self.assertEqual((reply, len(usage.retried)), ("in time", 1))
            # A second attempt with a quarter of the work left needs a quarter
            # of the time: the 50 s that were too short are then enough.
            usage, model = Usage(), Slow(judge=[TimeoutError(), "the rest"])
            reply = await examiner._ask(
                model,
                usage,
                "judge",
                messages,
                100,
                120.0,
                again=150.0,
                shorter=reduced,
                lighter=0.25,
            )
            self.assertEqual((reply, len(usage.retried)), ("the rest", 1))
            self.assertEqual(model.seen[1][1], reduced())
            # A call that failed at once is made again as before.
            clock[0] = 0.0
            usage, quick = Usage(), FakeModel(judge=[RuntimeError("x"), "again"])
            reply = await examiner._ask(
                quick, usage, "judge", messages, 100, 120.0, again=30.0
            )
            self.assertEqual((reply, len(usage.retried)), ("again", 1))

    async def test_a_conclusion_that_leaves_a_check_open_is_completed_once(
        self,
    ) -> None:
        model = FakeModel(judge=[verdicts(C2="proven"), verdicts(C1="proven")])
        result = await self.examine(model)
        self.assertEqual(result.state, "proven")
        self.assertEqual(
            {verdict.id: verdict.status for verdict in result.verdicts},
            {"C1": "proven", "C2": "proven"},
        )
        # The judge was told which check has no verdict, in the conversation
        # it was already in, with the rounds it still has.
        (_, first), (_, second) = model.seen
        self.assertIs(first, second)
        asked = second[-2]
        self.assertEqual(asked["role"], "user")
        self.assertIn(
            'no verdict for these checks of the exam: ["C1"]', asked["content"]
        )
        self.assertIn(f"[{examiner.ROUNDS - 1} round(s) left]", asked["content"])
        numbers = examiner.counts(result)
        self.assertEqual(
            (numbers["missing_verdicts_asked"], numbers["missing_verdicts_given"]),
            (1, 1),
        )
        # A judgement whose conclusion is whole asks nothing more.
        whole = await self.examine(
            FakeModel(judge=[verdicts(C1="proven", C2="proven")])
        )
        self.assertEqual(
            (whole.missing_verdicts_asked, whole.missing_verdicts_given), (0, 0)
        )

    async def test_a_judge_asked_for_a_missing_verdict_may_act_first(self) -> None:
        action = {
            "what_if": {
                "file": "dues.xlsx",
                "set": [{"sheet": "Dues", "cell": "B2", "value": 145}],
                "read": ["Dues!B4"],
            }
        }
        model = FakeModel(judge=[verdicts(C2="proven"), action, verdicts(C1="proven")])
        instruments = FakeInstruments(
            computed={("Dues", "B4"): 95},
            what_if={"changed": [], "changed_count": 0, "unchanged_count": 1},
        )
        result = await self.examine(model, instruments)
        # The tools serve the completion as they serve any round.
        self.assertEqual(result.state, "proven")
        self.assertEqual(len(result.rounds), 1)
        self.assertEqual([name for name, _ in instruments.used][-1], "what_if")
        self.assertEqual(
            (result.missing_verdicts_asked, result.missing_verdicts_given), (1, 1)
        )

    async def test_a_check_still_without_a_verdict_is_not_proven(self) -> None:
        # Asked once: a second conclusion that leaves the same check open
        # ends the judgement (a third call would find no answer here).
        model = FakeModel(judge=[verdicts(C2="proven"), verdicts(C2="proven")])
        result = await self.examine(model)
        by_id = {verdict.id: verdict for verdict in result.verdicts}
        self.assertEqual(model.roles(), ["judge", "judge"])
        self.assertEqual(
            (by_id["C1"].status, by_id["C1"].evidence),
            ("not_proven", "no verdict given"),
        )
        self.assertEqual(by_id["C2"].status, "proven")
        self.assertEqual(result.state, "partial")
        numbers = examiner.counts(result)
        self.assertEqual(
            (numbers["missing_verdicts_asked"], numbers["missing_verdicts_given"]),
            (1, 0),
        )

    async def test_no_missing_verdict_is_asked_without_a_round_or_the_time(
        self,
    ) -> None:
        observation = Observation(names=["dues.xlsx"])
        for limits in ({"rounds": 1}, {"seconds": examiner.RETRY_SECONDS}):
            with self.subTest(limits=limits):
                model = FakeModel(judge=[verdicts(C2="proven")])
                found, _, _, _, completed, _ = await examiner.judge(
                    EXAM,
                    MESSAGES,
                    self.files(),
                    observation,
                    model,
                    FakeInstruments(),
                    Usage(),
                    **limits,
                )
                self.assertEqual(model.roles(), ["judge"])
                self.assertEqual(completed, (0, 0))
                by_id = {verdict.id: verdict for verdict in found}
                self.assertEqual(
                    (by_id["C1"].status, by_id["C1"].evidence),
                    ("not_proven", "no verdict given"),
                )

    async def test_a_judge_that_never_concludes_proves_nothing(self) -> None:
        model = FakeModel(judge=["no JSON here"] * examiner.ROUNDS)
        result = await self.examine(model)
        self.assertEqual(result.state, "not_proven")
        self.assertEqual(len(result.rounds), examiner.ROUNDS)
        # Its last call asked for the verdicts alone, and nothing came.
        self.assertEqual(
            {verdict.evidence for verdict in result.verdicts},
            {"the judge did not conclude"},
        )
        self.assertEqual(
            (result.final_verdicts_asked, result.final_verdicts_given), (2, 0)
        )

    WHAT_IF = {
        "what_if": {
            "file": "dues.xlsx",
            "set": [{"sheet": "Dues", "cell": "B2", "value": 145}],
            "read": ["Dues!B4"],
        }
    }

    def acting(self) -> FakeInstruments:
        return FakeInstruments(
            computed={("Dues", "B4"): 95},
            what_if={"changed": [], "changed_count": 0, "unchanged_count": 1},
        )

    async def test_the_last_round_asks_for_the_verdicts_alone(self) -> None:
        # The judge acts round after round and settles one check on its way.
        settled = dict(verdicts(C2="proven"), **self.WHAT_IF)
        acts = [settled] + [self.WHAT_IF] * (examiner.ROUNDS - 2)
        model = FakeModel(judge=[*acts, verdicts(C1="proven")])
        instruments = self.acting()
        result = await self.examine(model, instruments)
        self.assertEqual(result.state, "proven")
        # Inside the rounds it always had, in the conversation it was in.
        self.assertEqual(model.roles(), ["judge"] * examiner.ROUNDS)
        self.assertIs(model.seen[0][1], model.seen[-1][1])
        requests = [
            message["content"]
            for message in model.seen[-1][1]
            if message["role"] == "user"
        ]
        asked = examiner.FINAL_VERDICTS.format(ids='["C1"]')
        self.assertTrue(requests[-1].endswith(asked))
        self.assertIn("unchanged", requests[-1])
        self.assertEqual(sum("your last call" in text for text in requests), 1)
        numbers = examiner.counts(result)
        self.assertEqual(
            (numbers["final_verdicts_asked"], numbers["final_verdicts_given"]), (1, 1)
        )

    async def test_an_action_sent_in_the_last_call_is_not_run(self) -> None:
        model = FakeModel(judge=[self.WHAT_IF] * examiner.ROUNDS)
        instruments = self.acting()
        result = await self.examine(model, instruments)
        self.assertEqual(result.state, "not_proven")
        used = [name for name, _ in instruments.used if name == "what_if"]
        self.assertEqual(len(used), examiner.ROUNDS - 1)
        # One that comes with the verdicts does not hold them back either.
        both = dict(verdicts(C1="proven", C2="not_proven"), **self.WHAT_IF)
        acts = [self.WHAT_IF] * (examiner.ROUNDS - 1)
        instruments = self.acting()
        result = await self.examine(FakeModel(judge=[*acts, both]), instruments)
        self.assertEqual(
            [(verdict.status, verdict.evidence) for verdict in result.verdicts],
            [("proven", "read for C1"), ("not_proven", "read for C2")],
        )

    async def test_no_last_call_is_made_once_every_check_is_settled(self) -> None:
        settled = dict(verdicts(C1="proven", C2="proven"), **self.WHAT_IF)
        model = FakeModel(judge=[settled] * (examiner.ROUNDS - 1))
        result = await self.examine(model, self.acting())
        self.assertEqual(result.state, "proven")
        self.assertEqual(len(model.seen), examiner.ROUNDS - 1)
        self.assertEqual(result.final_verdicts_asked, 0)

    async def test_a_conclusion_with_a_gap_is_completed_by_the_last_call(self) -> None:
        # The conclusion comes one round before the end and leaves C1 open:
        # one request only, the last call's own.
        acts = [self.WHAT_IF] * (examiner.ROUNDS - 2)
        model = FakeModel(judge=[*acts, verdicts(C2="proven"), verdicts(C1="proven")])
        result = await self.examine(model, self.acting())
        self.assertEqual(result.state, "proven")
        self.assertNotIn(
            "Your conclusion gives no verdict", model.seen[-1][1][-2]["content"]
        )
        self.assertEqual(
            (result.missing_verdicts_asked, result.final_verdicts_asked), (0, 1)
        )

    async def test_the_last_call_the_time_affords_asks_for_the_verdicts(self) -> None:
        clock = [0.0]

        class Slow(FakeModel):
            """Each call takes 40 s of the examiner's clock."""

            async def complete(self, *args: Any, **kwargs: Any) -> Reply:
                clock[0] += 40.0
                return await super().complete(*args, **kwargs)

        async def judged(seconds: float, *replies: Any) -> tuple[Any, FakeModel]:
            clock[0] = 0.0
            model = Slow(judge=list(replies))
            with patch.object(examiner, "time", Mock(monotonic=lambda: clock[0])):
                found = await examiner.judge(
                    EXAM,
                    MESSAGES,
                    self.files(),
                    Observation(names=["dues.xlsx"]),
                    model,
                    self.acting(),
                    Usage(),
                    seconds=seconds,
                )
            return found, model

        # 180 s, 30 of them for the second reading: two calls of 40 s leave
        # 70 s, where one more round and a last call do not both fit.
        given = verdicts(C1="proven", C2="proven")
        found, model = await judged(180.0, self.WHAT_IF, self.WHAT_IF, given)
        self.assertEqual({verdict.status for verdict in found[0]}, {"proven"})
        self.assertIn("[1 round(s) left", model.seen[-1][1][-2]["content"])
        self.assertIn("your last call", model.seen[-1][1][-2]["content"])
        self.assertEqual(found[5], (2, 2))
        # With the time, the same answers leave the judge its rounds.
        found, model = await judged(900.0, self.WHAT_IF, self.WHAT_IF, given)
        self.assertEqual((found[5], model.roles()), ((0, 0), ["judge"] * 3))
        # Without the time of one more call, nothing more is asked than before.
        found, model = await judged(50.0, self.WHAT_IF, TimeoutError())
        self.assertEqual({verdict.status for verdict in found[0]}, {"not_proven"})
        self.assertIn("the judge's call failed", found[0][0].evidence)

    async def test_an_overturned_failure_is_disputed_and_never_proven(self) -> None:
        model = FakeModel(
            judge=[verdicts(C1="failed", C2="proven")],
            confirm=[{"decision": "overturned", "reason": "B4 shows 95"}],
        )
        result = await self.examine(model)
        first = result.verdicts[0]
        # The second reader cast doubt on the failure: it proves nothing.
        self.assertEqual(
            (first.status, first.first_status, first.disputed),
            ("not_proven", "failed", True),
        )
        assert first.second_reader is not None
        self.assertEqual(first.second_reader.decision, "overturned")
        # Both readings are kept: the judge's evidence and the other's reason.
        self.assertEqual(first.evidence, "read for C1")
        self.assertEqual(first.second_reader.reason, "B4 shows 95")
        self.assertEqual(result.state, "partial")
        counted = examiner.counts(result)
        self.assertEqual(
            (
                counted["second_reader_overturned"],
                counted["disputed"],
                counted["proven"],
                counted["not_proven"],
                counted["failed"],
            ),
            (1, 1, 1, 1, 0),
        )
        self.assertEqual(examiner.failures(result), [])
        self.assertEqual(
            examiner.disputed(result),
            [
                {
                    "id": "C1",
                    "must_be_true": "The total of the fees is 95",
                    "expected": "40 + 55",
                    "first_reading_found_a_failure": "read for C1",
                    "second_reading_did_not_confirm_it": "B4 shows 95",
                    "critical": True,
                }
            ],
        )
        (open_point,) = [
            entry for entry in examiner.evidence(result) if "open_because" in entry
        ]
        self.assertEqual(
            (
                open_point["status"],
                open_point["evidence"],
                open_point["second_reading"],
            ),
            ("not_proven", "read for C1", "B4 shows 95"),
        )
        self.assertEqual(examiner.proven_critical(result), 0)
        self.assertTrue(result.record()["verdicts"][0]["disputed"])
        # The second reader receives the requirement, the evidence and the observation.
        sent = json.loads(model.seen[1][1][1]["content"])
        self.assertEqual(sent["requirement"]["id"], "C1")
        self.assertIn("WORKBOOK dues.xlsx", sent["observation"])

    async def test_a_confirmed_failure_stays_and_an_unclear_one_is_not_proven(
        self,
    ) -> None:
        model = FakeModel(
            judge=[verdicts(C1="failed", C2="failed")],
            confirm=[
                {"decision": "confirmed", "reason": "B4 shows 90"},
                {"decision": "unclear", "reason": "cannot tell"},
            ],
        )
        result = await self.examine(model)
        self.assertEqual(
            [verdict.status for verdict in result.verdicts], ["failed", "not_proven"]
        )
        self.assertEqual(
            [verdict.disputed for verdict in result.verdicts], [False, True]
        )
        self.assertEqual(result.state, "failed")

    async def test_a_second_reader_that_cannot_answer_confirms_nothing(self) -> None:
        model = FakeModel(
            judge=[verdicts(C1="failed", C2="proven")], confirm=[TimeoutError()]
        )
        result = await self.examine(model)
        self.assertEqual(result.verdicts[0].status, "not_proven")
        # The failure the judge found stands unconfirmed: an open check.
        self.assertTrue(result.verdicts[0].disputed)
        self.assertEqual(result.verdicts[0].evidence, "read for C1")
        self.assertEqual(result.state, "partial")

    async def test_a_what_if_runs_through_the_instrument_and_returns_text(self) -> None:
        outcome = {
            "edits": [{"cell": "Dues!B2", "before": 40, "after": 140}],
            "changed": [{"cell": "Dues!B4", "before": 95, "after": 195}],
            "changed_count": 1,
            "unchanged_count": 0,
            "read": {"Dues!B4": 195},
            "read_before": {"Dues!B4": 95},
        }
        action = {
            "what_if": {
                "file": "dues.xlsx",
                "set": [{"sheet": "Dues", "cell": "B2", "value": 140}],
                "read": ["Dues!B4"],
            }
        }
        model = FakeModel(judge=[action, verdicts(C1="proven", C2="proven")])
        instruments = FakeInstruments(computed={("Dues", "B4"): 95}, what_if=outcome)
        result = await self.examine(model, instruments)
        self.assertEqual(result.state, "proven")
        name, edits, read = instruments.used[-1][1]
        self.assertEqual((name, read), ("dues.xlsx", ["Dues!B4"]))
        self.assertEqual(edits, [{"sheet": "Dues", "cell": "B2", "value": 140}])
        self.assertIn("Dues!B4: 95 -> 195", result.rounds[0].output)
        self.assertIn("Dues!B4 = 195   (before: 95)", result.rounds[0].output)
        # What the action returned is what the judge reads next.
        self.assertIn("Dues!B4: 95 -> 195", model.seen[1][1][3]["content"])

    async def test_an_instrument_that_is_not_available_is_said_and_recorded(
        self,
    ) -> None:
        action = {"what_if": {"file": "dues.xlsx", "read": ["Dues!B4"]}}
        model = FakeModel(judge=[action, verdicts(C1="not_proven", C2="proven")])
        result = await self.examine(model)
        self.assertIn("not available here (no_workspace)", result.rounds[0].output)
        self.assertIn("what_if:no_workspace", result.could_not_run)
        self.assertEqual(result.state, "partial")

    async def test_a_look_is_refused_when_the_vision_call_cannot_be_made(self) -> None:
        action = {"look": {"file": "flag.png", "question": "Which colours?"}}
        model = FakeModel(
            judge=[action, verdicts(C1="not_proven", C2="not_proven")],
            look=[Unavailable("privacy_level")],
        )
        result = await examiner.examine(
            MESSAGES,
            [Delivered("flag.png", flag_image(), 1)],
            model,
            FakeInstruments(),
            exam=EXAM,
        )
        self.assertIn("not available here (privacy_level)", result.rounds[0].output)
        self.assertIn("look:privacy_level", result.could_not_run)
        self.assertEqual(result.state, "not_proven")

    async def read(self, *actions: dict[str, Any]) -> list[str]:
        """What the judge gets for each read of an invented source file whose
        end the observation does not show."""
        source = [f"def bed_{n}():\n    return {n}\n" for n in range(1, 401)]
        source.append("def water_beds(rain):\n    return max(0, 30 - rain)\n")
        files = [
            Delivered("garden/beds.py", "".join(source).encode(), 1),
            Delivered("garden/map.png", flag_image(), 1),
            Delivered("garden/plan.html", b"<p>Leeks, then beans</p>", 1),
            Delivered("garden/seeds.bin", bytes(range(256)), 1),
        ]
        model = FakeModel(
            judge=[
                *({"read": action} for action in actions),
                verdicts(C1="proven", C2="proven"),
            ]
        )
        result = await examiner.examine(
            MESSAGES, files, model, FakeInstruments(), exam=EXAM
        )
        self.assertEqual(result.state, "proven")
        self.assertEqual(examiner.counts(result)["reads"], len(actions))
        # The observation says how long the file is and how to read its end.
        self.assertIn("of 803: the rest of this file", result.observation)
        self.assertIn('the "read" action', result.observation)
        self.assertNotIn("water_beds", result.observation)
        return [item.output for item in result.rounds]

    async def test_reading_is_offered_only_when_a_text_file_is_cut(self) -> None:
        async def told(*files: Delivered) -> str:
            model = FakeModel(judge=[verdicts(C1="proven", C2="proven")])
            await examiner.examine(
                MESSAGES, list(files), model, FakeInstruments(), exam=EXAM
            )
            return str(model.seen[0][1][0]["content"])

        page = Delivered("plan.html", b"<p>Leeks, then beans</p>" * 900)
        short = Delivered("beds.py", b"BEDS = 12\n")
        long = Delivered("beds.py", b"BEDS = 12\n" * 900)
        self.assertEqual(await told(page, short), examiner.GRADE_SYS)
        self.assertNotIn('{"read"', examiner.GRADE_SYS)
        offered = await told(page, long)
        self.assertEqual(offered.replace(examiner.READ_ACTION, ""), examiner.GRADE_SYS)
        # Described with the other actions, before what ends the rounds.
        self.assertLess(offered.index('{"look"'), offered.index('{"read"'))
        self.assertLess(offered.index('{"read"'), offered.index('{"verdicts"'))

    async def test_a_part_of_a_long_source_file_is_read(self) -> None:
        name = "garden/beds.py"
        found, part, end = await self.read(
            {"file": name, "find": "water_beds"},
            {"file": name, "from": 799, "to": 802},
            {"file": "beds.py", "from": 802},
        )
        self.assertIn("the text is in 1 line(s)", found)
        self.assertIn("\n801: def water_beds(rain):", found)
        self.assertIn("lines 799 to 802 of 803", part)
        self.assertIn("\n802:     return max(0, 30 - rain)", part)
        self.assertIn("lines 803 to 803 are not shown here", part)
        self.assertNotIn("798:", part)
        self.assertIn("(end of the file)", end)

    async def test_a_read_outside_the_file_is_said(self) -> None:
        name = "garden/beds.py"
        past, turned, wrong, nowhere = await self.read(
            {"file": name, "from": 5000},
            {"file": name, "from": 40, "to": 20},
            {"file": name, "from": "line 3"},
            {"file": name, "find": "prune_roses"},
        )
        self.assertIn("has 803 lines: there is no line 5000", past)
        self.assertIn("comes before", turned)
        self.assertIn("line numbers", wrong)
        self.assertIn("nowhere in the file", nowhere)

    async def test_only_delivered_text_files_are_read(self) -> None:
        picture, page, packed, unknown, *paths = await self.read(
            {"file": "garden/map.png", "from": 1},
            {"file": "garden/plan.html", "from": 1},
            {"file": "garden/seeds.bin", "from": 1},
            {"file": "garden/tools.py", "from": 1},
            {"file": "../garden/beds.py", "from": 1},
            {"file": "garden/../../beds.py", "from": 1},
            {"file": "/etc/hostname", "from": 1},
            {"file": "/garden/beds.py", "from": 1},
        )
        # A page is judged by using it, not by its source.
        for output in (picture, page):
            self.assertIn("text and source files only", output)
        self.assertNotIn("Leeks", page)
        self.assertIn("not a text file", packed)
        self.assertIn("no such delivered file", unknown)
        for output in paths:
            self.assertIn("never another path", output)
            self.assertNotIn("def bed_1", output)

    async def test_what_a_read_returns_is_bounded_and_says_what_remains(self) -> None:
        name = "garden/beds.py"
        whole, many = await self.read({"file": name}, {"file": name, "find": "return"})
        for output in (whole, many):
            self.assertLessEqual(len(output), examiner.OUTPUT_CHARACTERS)
            self.assertNotIn("[output truncated]", output)
        last = int(whole.splitlines()[-2].split(":", 1)[0])
        self.assertIn(f"lines 1 to {last} of 803", whole)
        self.assertTrue(
            whole.endswith(f"... lines {last + 1} to 803 are not shown here")
        )
        self.assertIn("the text is in 401 line(s)", many)
        self.assertIn("more line(s) not shown", many)
        # One line longer than the answer: its beginning, or the part around
        # the text looked for.
        packed = ("plot;" * 4000 + "scarecrow;" + "plot;" * 4000).encode()
        start = examiner_observe.read_text("packed.js", packed)
        around = examiner_observe.read_text("packed.js", packed, find="scarecrow")
        self.assertLessEqual(len(start), examiner.OUTPUT_CHARACTERS)
        self.assertIn("more characters in this line", start)
        self.assertIn("scarecrow;plot;", around)
        self.assertLess(len(around), 800)

    async def test_a_provided_file_that_is_cut_offers_no_read(self) -> None:
        # No action reaches what the person provided.
        given = await examiner_observe.provided("seeds.txt", b"a bed of leeks\n" * 900)
        self.assertTrue(given.cut)
        self.assertNotIn('"read" action', given.text)

    async def test_a_web_page_is_operated_by_steps(self) -> None:
        def state(text: str, stored: dict[str, str]) -> dict[str, Any]:
            return {
                "title": "Seed swap",
                "text": text,
                "fields": [{"name": "seed", "value": ""}],
                "storage": {"localStorage": stored, "sessionStorage": {}},
            }

        kept = {"seeds": "borage"}
        used = {
            "loaded": True,
            "steps": [
                {"step": 0, "action": "open", "ok": True, "state": state("0", {})},
                {
                    "step": 1,
                    "action": "set",
                    "target": "Seed name",
                    "ok": True,
                    "found_by": "placeholder",
                    "state": state("0", {}),
                },
                {
                    "step": 2,
                    "action": "click",
                    "target": "Offer",
                    "ok": True,
                    "state": state("1 borage", kept),
                },
                {
                    "step": 3,
                    "action": "reload",
                    "ok": True,
                    "state": state("1 borage", kept),
                },
                {
                    "step": 4,
                    "action": "click",
                    "target": "Clear",
                    "ok": False,
                    "error": "target_not_found",
                    "state": state("1 borage", kept),
                },
            ],
            "page_errors": [],
            "blocked_requests": [],
            "dialogs": [],
        }
        steps = [
            {"action": "set", "target": "Seed name", "value": "borage"},
            {"action": "click", "target": "Offer"},
            {"action": "reload"},
            {"action": "click", "target": "Clear"},
        ]
        model = FakeModel(
            judge=[
                {"app": {"file": "swap.html", "steps": steps}},
                verdicts(C1="proven", C2="proven"),
            ]
        )
        instruments = FakeInstruments(app=used)
        result = await examiner.examine(
            MESSAGES,
            [Delivered("swap.html", b"<html></html>", 1)],
            model,
            instruments,
            exam=EXAM,
        )
        output = result.rounds[0].output
        self.assertIn("step 1: set 'Seed name' = \"borage\": ok", output)
        self.assertIn("visible text: 1 borage", output)
        self.assertIn('"seeds": "borage"', output)
        self.assertIn("step 3: reload: ok", output)
        self.assertIn("nothing changed on the page or in its stored data", output)
        self.assertIn("step 4: click 'Clear': NOT DONE: target_not_found", output)
        # The page was opened once to observe it, then operated.
        self.assertEqual(
            [(use, len(args[1])) for use, args in instruments.used],
            [("app", 0), ("app", 4)],
        )

    def test_a_picture_to_look_at_fits_in_the_request(self) -> None:
        import os

        from PIL import Image

        def raw(image: Any) -> bytes:
            output = io.BytesIO()
            image.save(output, "PNG")
            return output.getvalue()

        flat = Image.new("RGB", (1800, 1200), "#c0572b")
        detailed = Image.frombytes("RGB", (1800, 1400), os.urandom(1800 * 1400 * 3))
        for name, image, kind in (
            ("flat", flat, "image/png"),
            ("detailed", detailed, "image/jpeg"),
        ):
            with self.subTest(name):
                picture, sent = examiner._picture(raw(image))
                self.assertEqual(sent, kind)
                self.assertLessEqual(len(picture), examiner.LOOK_BYTES)
                with Image.open(io.BytesIO(picture)) as opened:
                    self.assertAlmostEqual(
                        opened.width / opened.height, image.width / image.height, 1
                    )
                    self.assertGreaterEqual(max(opened.size), 400)

    async def test_a_look_asks_the_vision_role_about_one_picture(self) -> None:
        action = {"look": {"file": "flag.png", "question": "Which colours?"}}
        model = FakeModel(
            judge=[action, verdicts(C1="proven", C2="proven")],
            look=["A red field under a blue band."],
        )
        result = await examiner.examine(
            MESSAGES,
            [Delivered("flag.png", flag_image(), 1)],
            model,
            FakeInstruments(),
            exam=EXAM,
        )
        self.assertEqual(result.rounds[0].output, "A red field under a blue band.")
        role, sent = model.seen[1]
        self.assertEqual(role, "look")
        question, picture = sent[1]["content"]
        self.assertEqual(question["text"], "Which colours?")
        self.assertTrue(
            picture["image_url"]["url"].startswith("data:image/png;base64,")
        )
        self.assertEqual(result.state, "proven")

    async def test_a_look_at_a_page_uses_the_rendering(self) -> None:
        action = {"look": {"file": "lease.docx", "page": 2, "question": "A table?"}}
        model = FakeModel(
            judge=[
                action,
                action | {"look": action["look"] | {"page": 5}},
                verdicts(C1="proven", C2="proven"),
            ],
            look=["No table on this page."],
        )
        instruments = FakeInstruments(pages=Pages(4, (flag_image(), flag_image())))
        result = await examiner.examine(
            MESSAGES,
            [Delivered("lease.docx", lease_document(), 1)],
            model,
            instruments,
            exam=EXAM,
        )
        self.assertEqual(result.rounds[0].output, "No table on this page.")
        self.assertIn(
            "no picture of page 5: 4 page(s), 2 drawn", result.rounds[1].output
        )

    async def test_earlier_deliveries_are_shown_as_described_then(self) -> None:
        earlier = [
            examiner.FileObservation(
                "minutes.docx", "document", "DOCUMENT minutes.docx: 1 page(s)", 1
            )
        ]
        model = FakeModel(judge=[verdicts(C1="proven", C2="proven")])
        await examiner.examine(
            [*MESSAGES, "And the same ledger with a total per member"],
            [Delivered("dues.xlsx", dues_workbook(), 2)],
            model,
            FakeInstruments(computed={("Dues", "B4"): 95}),
            exam=EXAM,
            earlier=earlier,
        )
        read = model.seen[0][1][1]["content"]
        self.assertIn(examiner.EARLIER_NOTE, read)
        self.assertIn("(delivered after message 1)\nDOCUMENT minutes.docx", read)
        self.assertIn('"delivered_after_message": 2', read)

    async def test_nothing_delivered_fails_when_a_file_was_asked(self) -> None:
        model = FakeModel()
        result = await examiner.examine(
            MESSAGES, [], model, FakeInstruments(), exam=EXAM
        )
        self.assertEqual((result.state, result.reason), ("failed", "nothing_delivered"))
        self.assertEqual(
            [verdict.status for verdict in result.verdicts], ["failed", "failed"]
        )
        self.assertEqual(model.seen, [])

    async def test_nothing_delivered_and_nothing_asked_is_not_examined(self) -> None:
        exam = Exam([Check("C1", "The reply explains the fee", on="answer")])
        result = await examiner.examine(
            ["Why is the fee 40?"], [], FakeModel(), FakeInstruments(), exam=exam
        )
        self.assertEqual(result.state, "not_applicable")
        result = await examiner.examine(
            ["Why is the fee 40?"],
            [],
            FakeModel(),
            FakeInstruments(),
            exam=exam,
            deliverable_asked=True,
        )
        self.assertEqual(result.state, "failed")

    def test_an_exam_with_file_checks_is_never_not_applicable(self) -> None:
        said = [*MESSAGES, "And which member pays the most?"]
        usage = Usage()
        # Nothing came in this turn and the last message asks for no file:
        # what the earlier turns left stands, whatever it was.
        for standing in ("proven", "partial", "failed"):
            result = examiner.conclude(said, [], EXAM, usage, standing=standing)
            assert result is not None
            self.assertEqual(
                (result.state, result.reason), (standing, examiner.STANDING_RESULT)
            )
            self.assertFalse(examiner.judged(result))
        # Without anything left by an earlier turn, nothing is proven.
        for nothing in (None, "not_proven", "not_applicable", "unknown"):
            result = examiner.conclude(said, [], EXAM, usage, standing=nothing)
            assert result is not None
            self.assertEqual(
                (result.state, result.reason), ("not_proven", "nothing_to_examine")
            )
        # Only an exam without any check about a file is not applicable.
        about_reply = Exam([Check("A1", "Names the member", on="answer")])
        result = examiner.conclude(said, [], about_reply, usage, standing="proven")
        assert result is not None
        self.assertEqual(result.state, "not_applicable")
        self.assertTrue(examiner.judged(Result("failed", reason="nothing_delivered")))

    def test_a_message_that_asks_to_go_on_awaits_the_file_of_the_work(self) -> None:
        go_on = [*MESSAGES, "It stopped. Please carry on and send it."]
        first = [replace(check, turn=1) for check in EXAM.checks]
        # No check stems from the last message: by the checks alone no file
        # would be awaited; the exam writer read the message as asking for it.
        self.assertFalse(examiner.deliverable_expected(Exam(first), 2))
        awaited = Exam(first, awaits_file=True)
        self.assertTrue(examiner.deliverable_expected(awaited, 2))
        self.assertFalse(
            examiner.deliverable_expected(Exam(first, awaits_file=False), 2)
        )
        # What the exam writer says never removes a file its checks await,
        # and never awaits a file the exam has no check about.
        latest = Exam(EXAM.checks, awaits_file=False)
        self.assertTrue(examiner.deliverable_expected(latest, 1))
        about_reply = Exam([Check("A1", "Says why", on="answer")], awaits_file=True)
        self.assertFalse(examiner.deliverable_expected(about_reply, 2))
        result = examiner.conclude(go_on, [], awaited, Usage(), standing="failed")
        assert result is not None
        self.assertEqual((result.state, result.reason), ("failed", "nothing_delivered"))
        # Work that already stands proven awaits nothing more: a message that
        # asks to go on finds it done.
        self.assertFalse(examiner.deliverable_expected(awaited, 2, "proven"))
        result = examiner.conclude(go_on, [], awaited, Usage(), standing="proven")
        assert result is not None
        self.assertEqual(
            (result.state, result.reason), ("proven", examiner.STANDING_RESULT)
        )

    async def test_the_exam_keeps_what_its_writer_says_of_the_last_message(
        self,
    ) -> None:
        draft = [{"id": "C1", "statement": "The total is 95"}]
        for said, kept in ((True, True), (False, False), ("yes", None), (None, None)):
            written: dict[str, Any] = {"checks": draft}
            if said is not None:
                written["awaits_file"] = said
            model = FakeModel(exam=[written], audit=[{"checks": draft}])
            exam = await examiner.write_exam(MESSAGES, model, Usage())
            assert exam is not None
            self.assertIs(exam.awaits_file, kept)
        self.assertIn('"awaits_file"', examiner.EXAM_SYS)

    async def test_no_exam_and_no_file_proves_nothing(self) -> None:
        model = FakeModel(exam=[TimeoutError()])
        result = await examiner.examine(MESSAGES, [], model, FakeInstruments())
        self.assertEqual((result.state, result.reason), ("not_proven", "no_exam"))
        # The turn's own router said a file was asked: then it is a failure.
        model = FakeModel(exam=[TimeoutError()])
        result = await examiner.examine(
            MESSAGES, [], model, FakeInstruments(), deliverable_asked=True
        )
        self.assertEqual((result.state, result.reason), ("failed", "nothing_delivered"))

    async def test_files_without_an_exam_prove_nothing(self) -> None:
        model = FakeModel(exam=[TimeoutError()])
        result = await examiner.examine(
            MESSAGES, self.files(), model, FakeInstruments()
        )
        self.assertEqual((result.state, result.reason), ("not_proven", "no_exam"))
        self.assertEqual(result.verdicts, [])


class ObservationTests(unittest.IsolatedAsyncioTestCase):
    async def observe(
        self, file: Delivered, instruments: FakeInstruments
    ) -> Observation:
        return await examiner_observe.observe([file], instruments, 30)

    async def test_a_workbook_shows_formulas_with_their_recomputed_results(
        self,
    ) -> None:
        observation = await self.observe(
            Delivered("dues.xlsx", dues_workbook()),
            FakeInstruments(computed={("Dues", "B4"): 95}),
        )
        text = observation.text()
        self.assertIn("DELIVERED: 1 file(s): ['dues.xlsx']", text)
        self.assertIn("2 sheet(s), in order: ['Dues', 'Notes']", text)
        self.assertIn("recomputed by an office engine", text)
        self.assertIn("A2: 'Okonkwo'", text)
        self.assertIn("B3: 55", text)
        # The formula, the engine's result, and the stored one, which differs.
        self.assertIn(
            "B4: =SUM(B2:B3)   => 95   [stored result in the file: None]", text
        )
        self.assertIn("--- sheet 'Notes': 1 rows x 1 columns", text)
        self.assertEqual(observation.could_not_run, [])

    async def test_a_workbook_without_the_engine_says_so(self) -> None:
        observation = await self.observe(
            Delivered("dues.xlsx", dues_workbook()), FakeInstruments()
        )
        text = observation.text()
        self.assertIn("recompute unavailable (office_engine_unavailable)", text)
        self.assertIn("(result stored in the file, not recomputed)", text)
        self.assertEqual(
            observation.could_not_run, ["recalculate:office_engine_unavailable"]
        )

    async def test_a_long_sheet_is_cut_and_says_so(self) -> None:
        import openpyxl

        book = openpyxl.Workbook()
        for row in range(1, examiner_observe.CELLS + 8):
            book.worksheets[0].cell(row=row, column=1, value=row)
        output = io.BytesIO()
        book.save(output)
        observation = await self.observe(
            Delivered("rows.xlsx", output.getvalue()), FakeInstruments()
        )
        self.assertIn("... 7 more non-empty cells not shown", observation.text())
        self.assertTrue(observation.cut)

    async def test_a_deck_shows_each_slide(self) -> None:
        text = (
            await self.observe(
                Delivered("plan.pptx", harvest_deck()), FakeInstruments()
            )
        ).text()
        self.assertIn("PRESENTATION plan.pptx: 2 slide(s)", text)
        self.assertIn("--- slide 1: title 'Orchard harvest plan'; 0 picture(s)", text)
        self.assertIn("- Three weeks, two crews", text)
        self.assertIn("--- slide 2: title 'Week one'", text)

    async def test_a_document_shows_styles_tables_and_rendered_pages(self) -> None:
        observation = await self.observe(
            Delivered("lease.docx", lease_document()),
            FakeInstruments(pages=Pages(3)),
        )
        text = observation.text()
        self.assertIn("DOCUMENT lease.docx: 3 page(s) when rendered; 1 table(s)", text)
        self.assertIn("[Heading 1] Boathouse lease", text)
        self.assertIn("[Normal] The rowing club rents the east shed", text)
        self.assertIn("   | Spring | 310", text)
        missing = await self.observe(
            Delivered("lease.docx", lease_document()), FakeInstruments()
        )
        self.assertIn("page count not available (render_unavailable)", missing.text())
        self.assertEqual(missing.could_not_run, ["pages:render_unavailable"])

    async def test_a_document_states_what_was_measured_of_its_last_page(self) -> None:
        async def head(pages: Pages) -> str:
            observation = await self.observe(
                Delivered("lease.docx", lease_document()), FakeInstruments(pages=pages)
            )
            return observation.text().split("\n\n")[1]

        text = await head(Pages(2, (), (0.81, 0.064)))
        # The measured counts open the description of the file.
        self.assertTrue(
            text.startswith(
                "DOCUMENT lease.docx: 2 page(s) when rendered, the text and "
                "pictures of page 2 spanning 6 % of its height; 1 table(s); "
            )
        )
        self.assertIn("--- table 1: 2 row(s)", text)
        # A single page says how much of it is spanned as well.
        self.assertIn(
            "1 page(s) when rendered, the text and pictures of page 1 spanning "
            "43 % of its height; ",
            await head(Pages(1, (), (0.43,))),
        )
        # A measure that does not reach the last page is not said of it.
        self.assertIn(
            "3 page(s) when rendered; 1 table(s)",
            await head(Pages(3, (), (0.81, 0.064))),
        )

    async def test_an_image_shows_its_size_ratio_and_colours(self) -> None:
        text = (
            await self.observe(Delivered("flag.png", flag_image()), FakeInstruments())
        ).text()
        self.assertIn("IMAGE flag.png: PNG, 300 x 200 pixels", text)
        self.assertIn("width:height 1.500, about 3:2", text)
        self.assertIn("#c81e1e 75%", text)
        self.assertIn("#143cb4 25%", text)

    async def test_a_web_page_shows_what_the_browser_showed(self) -> None:
        opened = {
            "loaded": True,
            "steps": [
                {
                    "step": 0,
                    "action": "open",
                    "ok": True,
                    "state": {
                        "title": "Seed swap",
                        "text": "Seeds offered: 0",
                        "fields": [{"name": "seed", "value": ""}],
                        "storage": {"localStorage": {}, "sessionStorage": {}},
                    },
                }
            ],
            "page_errors": [],
            "blocked_requests": [],
            "dialogs": [],
        }
        text = (
            await self.observe(
                Delivered("swap.html", b"<html></html>"), FakeInstruments(app=opened)
            )
        ).text()
        self.assertIn("BROWSER OBSERVATION of swap.html", text)
        self.assertIn("title 'Seed swap'", text)
        self.assertIn("visible text: Seeds offered: 0", text)
        self.assertIn('seed = ""', text)

    async def test_text_tests_and_unknown_files(self) -> None:
        observation = await examiner_observe.observe(
            [
                Delivered("tally.py", b"def tally(votes):\n    return sum(votes)\n"),
                Delivered("blob.bin", bytes(range(256))),
            ],
            FakeInstruments(tests=TestRun("python3 -m pytest -q", 0, "2 passed")),
            30,
        )
        text = observation.text()
        self.assertIn("TEXT FILE tally.py: 40 characters, 3 lines", text)
        self.assertIn("FILE blob.bin: 256 bytes (format not described)", text)
        self.assertIn("TESTS run with `python3 -m pytest -q` (exit 0)", text)
        self.assertIn("2 passed", text)

    async def test_an_instrument_slower_than_the_bound_is_cut_and_said(self) -> None:
        import asyncio

        class Slow(FakeInstruments):
            async def recalculate(
                self, name: str, content: bytes, seconds: float
            ) -> bytes:
                await asyncio.sleep(30)
                return content

        observation = await examiner_observe.observe(
            [Delivered("dues.xlsx", dues_workbook())], Slow(), 1.5
        )
        self.assertLess(observation.seconds, 5)
        self.assertIn("recompute unavailable (timeout)", observation.text())
        self.assertIn("A2: 'Okonkwo'", observation.text())
        self.assertEqual(observation.could_not_run, ["recalculate:timeout"])

    async def test_files_beyond_the_bound_are_listed_and_said_not_described(
        self,
    ) -> None:
        files = [
            Delivered(f"note-{number:02}.txt", b"a line")
            for number in range(examiner_observe.FILES + 3)
        ]
        observation = await examiner_observe.observe(files, FakeInstruments(), 30)
        text = observation.text()
        self.assertIn(f"DELIVERED: {len(files)} file(s)", text)
        self.assertIn("'note-42.txt'", text)
        self.assertIn("3 more file(s) are delivered and not described", text)
        self.assertNotIn("TEXT FILE note-42.txt", text)
        self.assertTrue(observation.cut)

    async def test_a_file_nobody_can_read_is_said(self) -> None:
        observation = await self.observe(
            Delivered("broken.xlsx", b"not a workbook"), FakeInstruments()
        )
        self.assertIn("UNREADABLE broken.xlsx", observation.text())
        # Said as a fact of the file, for whoever decides what was delivered.
        self.assertEqual([item.unreadable for item in observation.files], [True])
        readable = await self.observe(
            Delivered("note.txt", b"Dues: 95"), FakeInstruments()
        )
        self.assertEqual([item.unreadable for item in readable.files], [False])


class PrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_level_that_allows_no_independent_model_proves_nothing(
        self,
    ) -> None:
        sent: list[dict[str, Any]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            sent.append(payload)
            return {"text": json.dumps(verdicts(C1="proven", C2="proven"))}

        token = privacy.elevate("strict")
        try:
            caller = examiner_turn.GatewayCaller("atlas-glm", complete)
            usage = Usage()
            self.assertIsNone(await examiner.write_exam(MESSAGES, caller, usage))
            result = await examiner.examine(
                MESSAGES,
                [Delivered("dues.xlsx", dues_workbook(), 1)],
                caller,
                FakeInstruments(computed={("Dues", "B4"): 95}),
                exam=EXAM,
                usage=usage,
            )
        finally:
            privacy.reset(token)
        # Nothing left for a shared provider, and nothing is proven.
        self.assertEqual(sent, [])
        self.assertEqual(
            [verdict.status for verdict in result.verdicts],
            ["not_proven", "not_proven"],
        )
        self.assertEqual(result.state, "not_proven")
        self.assertEqual(
            examiner.counts(result)["failed_call_causes"],
            ["exam:privacy_level", "judge:privacy_level"],
        )

    async def test_the_readers_are_of_other_families_than_the_writer(self) -> None:
        with patch.dict(
            os.environ,
            SERVED,
        ):
            self.assertEqual(
                examiner_turn.independent_profiles("atlas-glm"),
                ("atlas-deepseek", "atlas-qwen"),
            )
            # The judge's default is the writer's own profile: another is taken,
            # and the second reader is of a third family.
            judge, second = examiner_turn.independent_profiles("atlas-deepseek")
            self.assertNotEqual(judge, "atlas-deepseek")
            self.assertNotIn(second, ("atlas-deepseek", judge))
        self.assertEqual(examiner_turn.family("vendor/alpha3.5-90b"), "alpha")
        self.assertEqual(
            examiner_turn.family("alpha3.5-90b"), examiner_turn.family("alpha4-8b")
        )

    async def test_a_call_carries_a_budget_sized_from_what_it_reads(self) -> None:
        sent: list[dict[str, Any]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            sent.append(payload)
            return {"text": "{}", "cost_eur": "0.0031"}

        with patch.dict(os.environ, SERVED):
            caller = examiner_turn.GatewayCaller("atlas-glm", complete)
        small = [{"role": "user", "content": "x" * 100}]
        large = [{"role": "user", "content": "x" * 40_000}]
        reply = await caller.complete("exam", small, max_tokens=6000, seconds=60)
        await caller.complete("judge", large, max_tokens=6000, seconds=60)
        await caller.complete("confirm", large * 4, max_tokens=3000, seconds=60)
        self.assertEqual(reply.cost_eur, Decimal("0.0031"))
        self.assertEqual(
            [payload["profile"] for payload in sent],
            ["atlas-deepseek", "atlas-deepseek", "atlas-qwen"],
        )
        budgets = [Decimal(payload["budget_eur"]) for payload in sent]
        self.assertLess(budgets[0], budgets[1])
        # Never above the gateway's own maximum for a call that reads files.
        self.assertEqual(budgets[2], Decimal("0.3000"))
        self.assertTrue(all(payload["single_attempt"] for payload in sent))
        self.assertNotIn("has_attachments", sent[0])
        self.assertTrue(sent[1]["has_attachments"])

    async def test_the_gateway_accepts_every_call_the_examiner_makes(self) -> None:
        from agent_provider import AgentRequest

        sent: list[dict[str, Any]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            sent.append(payload)
            if payload["messages"][0]["content"] == examiner.GRADE_SYS:
                if len(payload["messages"]) == 2:
                    look = {"file": "flag.png", "question": "Which colours?"}
                    return {"text": json.dumps({"look": look})}
                return {"text": json.dumps(verdicts(C1="failed", C2="proven"))}
            if payload["messages"][0]["content"] == examiner.LOOK_SYS:
                return {"text": "A red field under a blue band."}
            if payload["messages"][0]["content"] == examiner.CONFIRM_SYS:
                return {"text": json.dumps({"decision": "confirmed", "reason": "r"})}
            checks = [{"id": "C1", "statement": "A red flag", "critical": True}]
            return {"text": json.dumps({"checks": checks})}

        with patch.dict(os.environ, SERVED):
            caller = examiner_turn.GatewayCaller("atlas-glm", complete)
            result = await examiner.examine(
                ["A flag, red with a blue band, as a picture"],
                [Delivered("flag.png", flag_image(), 1)],
                caller,
                FakeInstruments(),
            )
            self.assertEqual(result.state, "failed")
            self.assertEqual(len(sent), 6)
            for payload in sent:
                request = AgentRequest.model_validate(payload)
                self.assertTrue(request.single_attempt)
        # The look carries the picture; every other call asks for JSON.
        self.assertNotIn("response_format", sent[3])
        self.assertEqual(sent[3]["messages"][1]["content"][1]["type"], "image_url")
        self.assertEqual(
            [("response_format" in payload) for payload in sent],
            [True, True, True, False, True, True],
        )


class RecordTests(unittest.IsolatedAsyncioTestCase):
    async def result(self) -> Result:
        model = FakeModel(
            judge=[verdicts(C1="failed", C2="proven")],
            confirm=[{"decision": "confirmed", "reason": "B4 shows Zanzibar"}],
        )
        return await examiner.examine(
            MESSAGES,
            [Delivered("dues.xlsx", dues_workbook(), 1)],
            model,
            FakeInstruments(computed={("Dues", "B4"): 90}),
            exam=EXAM,
        )

    async def test_the_event_carries_counts_and_no_content(self) -> None:
        result = await self.result()
        with self.assertLogs(examiner_turn.log, "WARNING") as logs:
            examiner_turn.log_event("session-1", 2, result, terminal="completed")
        line = logs.output[0]
        event = json.loads(line[line.index("{") :])
        self.assertEqual(event["event"], "examiner")
        self.assertEqual((event["state"], event["checks"]), ("failed", 2))
        self.assertEqual((event["failed"], event["critical_failed"]), (1, 1))
        self.assertEqual(event["second_reader_confirmed"], 1)
        self.assertEqual(event["formats"], [".xlsx"])
        self.assertGreater(event["observation_chars"], 0)
        self.assertEqual(event["calls"], 2)
        # No word of the person's message, of the file, of the exam, of the
        # evidence or of the second reader's reason.
        for word in ("Okonkwo", "Varga", "rowing", "Dues", "fees", "Zanzibar", "SUM"):
            self.assertNotIn(word, line)

    async def test_the_full_result_is_stored_by_session_and_turn(self) -> None:
        result = await self.result()
        with tempfile.TemporaryDirectory() as folder:
            with patch.dict(os.environ, {"ATLAS_DATA_DIR": folder}):
                examiner_store.save("session-1", 1, result.record())
                examiner_store.save("session-1", 2, {"state": "proven"})
                examiner_store.save("session-2", 1, {"state": "partial"})
                listed = examiner_store.results("session-1")
                self.assertEqual([item["turn"] for item in listed], [2, 1])
                stored = listed[1]
                self.assertEqual(stored["state"], "failed")
                self.assertEqual(stored["exam"]["checks"][0]["id"], "C1")
                self.assertEqual(stored["verdicts"][0]["status"], "failed")
                self.assertEqual(
                    stored["verdicts"][0]["second_reader"]["decision"], "confirmed"
                )
                self.assertIn("WORKBOOK dues.xlsx", stored["observation"])
                self.assertEqual(len(examiner_store.results()), 3)
                earlier = examiner_store.earlier("session-1", 2)
                assert earlier is not None
                self.assertEqual(earlier["turn"], 1)
                self.assertIsNone(examiner_store.earlier("session-2", 1))

    async def test_a_folder_is_read_as_delivered_files(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "src"))
            with open(os.path.join(folder, "src", "tally.py"), "w") as handle:
                handle.write("print(1)\n")
            files = examiner.files_from_folder(folder, after_message=2)
        self.assertEqual(
            [(file.name, file.after_message) for file in files], [("src/tally.py", 2)]
        )


if __name__ == "__main__":
    unittest.main()
