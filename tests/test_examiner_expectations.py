"""An exam's expected value is itself examined: by the audit before the work
is judged (examiner.py)."""

from __future__ import annotations

import io
import json
import unittest
from typing import Any

from services.orchestrator import examiner
from services.orchestrator.examiner import Check, Delivered, Exam, Usage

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


class WrongResultTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_wrong_result_fails_and_goes_back(self) -> None:
        model = FakeModel(judge=[verdicts(C1="failed")])
        result = await examiner.examine(
            MESSAGES,
            [Delivered("outing.xlsx", outing_workbook("=ROUNDDOWN(B1/B2,0)"), 1)],
            model,
            FakeInstruments(computed={("Outing", "B3"): 2}),
            exam=exam(NAIVE),
        )
        self.assertEqual(result.state, "failed")
        (failure,) = examiner.failures(result)
        self.assertEqual(failure["id"], "C1")
        self.assertEqual(failure["observed"], "read for C1")


if __name__ == "__main__":
    unittest.main()
