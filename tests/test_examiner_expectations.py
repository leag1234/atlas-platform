"""An exam's expected value is itself examined: by the audit before the work
is judged, and by the second reader before a failure stands (examiner.py)."""

from __future__ import annotations

import io
import json
import unittest
from typing import Any

from services.orchestrator import examiner
from services.orchestrator.examiner import Check, Delivered, Exam, Result, Usage

from test_examiner import FakeInstruments, FakeModel, verdicts

MESSAGES = [
    "A sheet for the school outing: 120 pupils, coaches of 50 seats, "
    "how many coaches must we book?"
]
NAIVE = "120 / 50 = 2.4 coaches"
SOUND = "3 coaches: every pupil travels and a coach is whole"


def outing_workbook(coaches: str = "=ROUNDUP(B1/B2,0)") -> bytes:
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.title = "Outing"
    for row in (("Pupils", 120), ("Seats per coach", 50), ("Coaches", coaches)):
        sheet.append(row)
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def exam(expected: str) -> Exam:
    return Exam(
        [
            Check(
                "C1",
                "The number of coaches to book",
                "computed",
                "file",
                expected,
                True,
            )
        ]
    )


def draft(expected: Any) -> dict[str, Any]:
    return {
        "checks": [
            {
                "id": "C1",
                "statement": "The number of coaches to book",
                "kind": "computed",
                "expected": expected,
                "critical": True,
            }
        ]
    }


class AuditedExpectationTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_audit_corrects_a_value_impossible_for_the_quantity(self) -> None:
        model = FakeModel(exam=[draft(NAIVE)], audit=[draft(SOUND)])
        written = await examiner.write_exam(MESSAGES, model, Usage())
        assert written is not None
        self.assertTrue(written.audited)
        self.assertEqual(written.checks[0].expected, SOUND)
        # The draft is kept beside the audited exam, and the check keeps its id.
        self.assertEqual(written.draft[0].expected, NAIVE)
        self.assertEqual(written.checks[0].id, written.draft[0].id)
        # The auditor had the person's words and the drafted value to recompute.
        sent = json.loads(model.seen[1][1][1]["content"])
        self.assertEqual(sent["person_messages"], MESSAGES)
        self.assertEqual(sent["draft_exam"][0]["expected"], NAIVE)

    async def test_an_expectation_may_name_several_acceptable_results(self) -> None:
        both = ["12.5 % of the budget", "13 % when given in whole percent"]
        model = FakeModel(exam=[draft(both)], audit=[draft(both)])
        written = await examiner.write_exam(MESSAGES, model, Usage())
        assert written is not None
        for acceptable in both:
            self.assertIn(acceptable, written.checks[0].expected)

    async def test_the_judge_and_the_writer_get_the_audited_expectation(self) -> None:
        model = FakeModel(
            exam=[draft(NAIVE)], audit=[draft(SOUND)], judge=[verdicts(C1="proven")]
        )
        result = await examiner.examine(
            MESSAGES,
            [Delivered("outing.xlsx", outing_workbook(), 1)],
            model,
            FakeInstruments(computed={("Outing", "B3"): 3}),
        )
        self.assertEqual(result.state, "proven")
        read = model.seen[2][1][1]["content"]
        self.assertIn(SOUND, read)
        self.assertNotIn(NAIVE, read)
        assert result.exam is not None
        (done,) = examiner.definition_of_done(result.exam)
        self.assertEqual(done["expected"], SOUND)


class SecondReadingTests(unittest.IsolatedAsyncioTestCase):
    async def examine(self, model: FakeModel, coaches: int, formula: str) -> Result:
        return await examiner.examine(
            MESSAGES,
            [Delivered("outing.xlsx", outing_workbook(formula), 1)],
            model,
            FakeInstruments(computed={("Outing", "B3"): coaches}),
            exam=exam(NAIVE),
        )

    async def test_a_failure_the_second_reader_overturns_is_disputed(self) -> None:
        reason = "The person asks how many coaches to book: B3 gives 3, 2.4 cannot be"
        model = FakeModel(
            judge=[verdicts(C1="failed")],
            confirm=[{"decision": "overturned", "reason": reason}],
        )
        result = await self.examine(model, 3, "=ROUNDUP(B1/B2,0)")
        (verdict,) = result.verdicts
        # The second reader casts doubt on the failure; it never proves the
        # check: its own reading may be the wrong one.
        self.assertEqual(
            (verdict.status, verdict.first_status, verdict.disputed),
            ("not_proven", "failed", True),
        )
        assert verdict.second_reader is not None
        self.assertEqual(verdict.second_reader.reason, reason)
        self.assertEqual(result.state, "partial")
        # It does not go back as a failure, but as a check nobody settled,
        # with both readings: the writer verifies it against the request.
        self.assertEqual(examiner.failures(result), [])
        (doubt,) = examiner.disputed(result)
        self.assertEqual(doubt["first_reading_found_a_failure"], "read for C1")
        self.assertEqual(doubt["second_reading_did_not_confirm_it"], reason)
        self.assertEqual(examiner.counts(result)["second_reader_overturned"], 1)

    async def test_the_second_reader_has_what_it_needs_to_judge_the_expectation(
        self,
    ) -> None:
        model = FakeModel(
            judge=[verdicts(C1="failed")],
            confirm=[{"decision": "overturned", "reason": "B3 gives 3"}],
        )
        await self.examine(model, 3, "=ROUNDUP(B1/B2,0)")
        role, messages = model.seen[1]
        self.assertEqual(role, "confirm")
        self.assertEqual(messages[0]["content"], examiner.CONFIRM_SYS)
        sent = json.loads(messages[1]["content"])
        # The person's own words, the expectation as the exam holds it, what the
        # judge said and what the file holds.
        self.assertEqual(sent["person_messages"], MESSAGES)
        self.assertEqual(sent["requirement"]["expected"], NAIVE)
        self.assertEqual(sent["grader_evidence"], "read for C1")
        self.assertIn("B3: =ROUNDUP(B1/B2,0)   => 3", sent["observation"])

    async def test_a_wrong_result_still_fails_and_goes_back_with_both_readings(
        self,
    ) -> None:
        reason = "B3 gives 2: 20 pupils would stay behind"
        model = FakeModel(
            judge=[verdicts(C1="failed")],
            confirm=[{"decision": "confirmed", "reason": reason}],
        )
        result = await self.examine(model, 2, "=ROUNDDOWN(B1/B2,0)")
        self.assertEqual(result.state, "failed")
        (failure,) = examiner.failures(result)
        self.assertEqual(failure["id"], "C1")
        self.assertEqual(failure["second_reader"], reason)
        self.assertEqual(failure["observed"], "read for C1")

    async def test_a_second_reader_that_cannot_tell_proves_nothing(self) -> None:
        model = FakeModel(
            judge=[verdicts(C1="failed")],
            confirm=[{"decision": "unclear", "reason": "no coach count in the file"}],
        )
        result = await self.examine(model, 3, "=ROUNDUP(B1/B2,0)")
        self.assertEqual(result.verdicts[0].status, "not_proven")
        self.assertTrue(result.verdicts[0].disputed)
        self.assertEqual(examiner.failures(result), [])
        self.assertEqual(result.state, "partial")


if __name__ == "__main__":
    unittest.main()
