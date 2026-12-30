"""The form of a delivered file, checked by measure (examiner_craft.py).

The files are built here and invented; the thresholds are those of the checks
the measures reuse (packages/doc_render/form.py, references.py,
image_deliverables.py, app_render.py)."""

from __future__ import annotations

import io
import json
from typing import Any
import unittest
from unittest.mock import patch

from docx import Document
import openpyxl
from PIL import Image, ImageDraw
from reportlab.pdfgen import canvas

from packages.doc_render import form
from services.orchestrator import examiner, examiner_craft, examiner_observe
from services.orchestrator.examiner import (
    Check,
    Delivered,
    Exam,
    Measure,
    Observation,
    Pages,
    Usage,
)
from services.orchestrator.work_progress import PLAN_LABELS

from test_examiner import FakeInstruments, FakeModel, verdicts
from test_examiner_govern import RIGHT, WRONG, done, publication, run_turn

ASKED = ["A short report on the year of the Orsel bakery, in Word"]
EXAM = Exam([Check("C1", "The report covers the year", critical=True)])
SPREAD = "2 pages, filled to 9, 8 % of their height, where the content fits on about 1"


def facts(measures: list[Measure]) -> dict[str, str]:
    return {measure.point: measure.fact for measure in measures}


def report() -> bytes:
    document = Document()
    document.add_paragraph("The second oven opened in March.")
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def pdf(pages: list[list[float]], drawn: bool = False) -> bytes:
    """A PDF whose pages hold one line of text at each height given."""
    output = io.BytesIO()
    page = canvas.Canvas(output, pagesize=(600, 800))
    for heights in pages:
        for height in heights:
            page.drawString(72, height, f"A line of the report at {height:.0f}")
        if drawn:
            page.circle(300, 400, 90)
        page.showPage()
    page.save()
    return output.getvalue()


def workbook(*rows: list[Any]) -> bytes:
    book = openpyxl.Workbook()
    for row in rows:
        book.worksheets[0].append(row)
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


class PagesTests(unittest.TestCase):
    def test_pages_that_the_content_does_not_need(self) -> None:
        for shares, flagged in (
            # A break between two short sections; a blank page at the end; a
            # nearly empty page in the middle of a document that fits on less.
            ((0.09, 0.08), True),
            ((0.6, 0.18), True),
            ((0.86, 0.86, 0.0), True),
            ((0.86, 0.05, 0.86, 0.3), True),
            # One page, full pages with a short last one, a cover, and half
            # pages that a picture leaves.
            ((0.05,), False),
            ((0.86, 0.1), False),
            ((0.86, 0.86, 0.02), False),
            ((0.15, 0.86, 0.3), False),
            ((0.5, 0.5, 0.5), False),
            ((), False),
        ):
            with self.subTest(shares=shares):
                self.assertEqual(bool(form.spread(shares)), flagged)
        self.assertEqual(form.spread((0.09, 0.08)), SPREAD)

    def test_a_running_header_and_footer_are_no_content(self) -> None:
        text, running = [700.0, 686.0], [770.0, 40.0]
        self.assertEqual(
            form.measure(pdf([text + running, text + running])).filled(),
            form.measure(pdf([text, text])).filled(),
        )
        # On one page nothing repeats: it is content.
        self.assertGreater(form.measure(pdf([text + running])).filled()[0], 0.8)

    def test_a_drawing_alone_fills_its_page(self) -> None:
        self.assertEqual(form.measure(pdf([[], []], drawn=True)).filled(), (1.0, 1.0))
        self.assertEqual(form.measure(pdf([[700], []])).filled()[1], 0.0)

    def test_text_past_the_edge_of_its_page(self) -> None:
        body = [700.0 - 14 * line for line in range(55)]
        found = facts(examiner_craft.pdf("notes.pdf", pdf([[700.0], body])))
        self.assertIn("page 2, 4 line(s)", found["cut_text"])
        self.assertIn('"A line of the report at -14"', found["cut_text"])
        found = facts(examiner_craft.pdf("notes.pdf", pdf([body[:40]])))
        self.assertEqual(found, {"cut_text": "", "pages": ""})

    def test_slides_are_not_pages_of_a_document(self) -> None:
        sparse = Pages(3, filled=(0.1, 0.1, 0.1), landscape=True)
        # Each slide is its own, in a deck as in a deck printed to PDF.
        for flows in (False, True):
            measured = facts(examiner_craft.laid_out("deck", sparse, flows))
            self.assertEqual(measured, {"cut_text": ""})
        cut = Pages(1, outside=((1, "The last point"),))
        self.assertIn(
            "slide 1", facts(examiner_craft.laid_out("deck", cut, False))["cut_text"]
        )


class WorkbookTests(unittest.TestCase):
    def test_a_formula_in_error(self) -> None:
        content = workbook(["Lent", 12], ["Share", "=B1/0"])
        computed = workbook(["Lent", 12], ["Share", "#DIV/0!"])
        found = facts(examiner_craft.workbook("tools.xlsx", content, computed))
        self.assertEqual(found["formulas"], "1 formula(s) in error: Sheet!B2 = #DIV/0!")
        self.assertEqual(found["empty_totals"], "")
        fine = workbook(["Lent", 12], ["Share", 6])
        found = facts(examiner_craft.workbook("tools.xlsx", content, fine))
        self.assertEqual(found["formulas"], "")

    def test_an_error_of_one_engine_against_the_value_the_file_holds(self) -> None:
        content = workbook(["Lent", 12], ["Again", "=1!B1"])
        computed = workbook(["Lent", 12], ["Again", "#VALUE!"])
        load = openpyxl.load_workbook

        def opened(source: Any, **settings: Any) -> Any:
            book = load(source, **settings)
            cell = book.worksheets[0]["B2"]
            if settings.get("data_only") and cell.value is None:
                cell.value = 12
            return book

        with patch.object(openpyxl, "load_workbook", opened):
            found = facts(examiner_craft.workbook("tools.xlsx", content, computed))
        self.assertEqual(found["formulas"], "")

    def test_a_total_of_empty_cells(self) -> None:
        empty = workbook(["Month", "Hours"], ["May", None], ["Total", "=SUM(B2:B2)"])
        found = facts(examiner_craft.workbook("hours.xlsx", empty, None))
        self.assertIn("Sheet!B3", found["empty_totals"])
        filled = workbook(["Month", "Hours"], ["May", 4], ["Total", "=SUM(B2:B2)"])
        found = facts(examiner_craft.workbook("hours.xlsx", filled, None))
        self.assertEqual(found["empty_totals"], "")


class PictureAndPageTests(unittest.TestCase):
    def test_a_picture_blank_or_unreadable(self) -> None:
        def saved(image: Image.Image, kind: str = "PNG") -> bytes:
            output = io.BytesIO()
            image.save(output, kind)
            return output.getvalue()

        plain = Image.new("RGB", (60, 40), "#1f6f8b")
        drawn = plain.copy()
        ImageDraw.Draw(drawn).ellipse((5, 5, 30, 30), fill="#ffffff")
        for content, expected in (
            (saved(plain), ("picture", "one flat colour")),
            (saved(drawn), ("picture", "")),
            (saved(drawn, "JPEG"), ("picture", "image_format_mismatch")),
            (saved(drawn)[:60], ("opens", "invalid_image")),
        ):
            (measure,) = examiner_craft.picture("sign.png", content)
            self.assertEqual(measure.point, expected[0])
            self.assertIn(expected[1], measure.fact)
            self.assertEqual(bool(measure.fact), bool(expected[1]))

    def test_a_page_that_raises_an_error_when_it_opens(self) -> None:
        error = [{"step": 0, "message": "rows is not defined"}]
        for outcome, expected in (
            ({"loaded": True, "page_errors": []}, {"app_error": ""}),
            (
                {"loaded": True, "page_errors": error},
                {
                    "app_error": "error(s) raised when the page opens: rows is not defined"
                },
            ),
            (
                {"loaded": False, "page_errors": [{"message": "not_loaded: late"}]},
                {"opens": "the page never loads: not_loaded: late"},
            ),
            (
                {"error": "app_not_responding"},
                {"app_error": "the page stops responding once it is open"},
            ),
            # Without network here, what is missing may be why it failed; and
            # a browser that could not run measured nothing.
            ({"page_errors": error, "blocked_requests": ["https://cdn"]}, {}),
            ({"error": "app_runtime_busy", "unavailable": True}, {}),
        ):
            with self.subTest(outcome=outcome):
                found = facts(examiner_craft.page_opened("tides.html", outcome))
                self.assertEqual(found, expected)


class ExamTests(unittest.IsolatedAsyncioTestCase):
    async def written(self, answer: dict[str, Any]) -> Exam:
        drafted = {"checks": [{"id": "C1", "statement": "It covers the year"}]}
        model = FakeModel(exam=[{**drafted, **answer}], audit=[drafted])
        exam = await examiner.write_exam(ASKED, model, Usage())
        assert exam is not None
        return exam

    async def test_the_exam_writer_says_what_the_request_makes_irrelevant(
        self,
    ) -> None:
        for point in examiner.FORM_POINTS:
            self.assertIn(f'"{point}": ', examiner.EXAM_SYS)
        named = [
            {"point": "pages", "reason": "each part on its own page"},
            {"point": "opens", "reason": "never"},
            {"point": "taste"},
            "pages",
        ]
        exam = await self.written({"form_not_wanted": named})
        self.assertEqual(exam.set_aside, {"pages": "each part on its own page"})
        self.assertEqual((await self.written({})).set_aside, {})
        self.assertEqual(
            (await self.written({"form_not_wanted": "none"})).set_aside, {}
        )

    def test_a_failed_point_is_a_check_and_a_point_set_aside_is_not(self) -> None:
        measures = [
            Measure("pages", "a.docx", SPREAD),
            Measure("pages", "b.docx", SPREAD),
            Measure("cut_text", "a.docx"),
            Measure("opens", "c.docx", "the file cannot be opened (BadZipFile)"),
        ]
        checks, found, record = examiner_craft.judged(measures, EXAM, "fr")
        self.assertEqual(
            [(check.id, check.origin, check.critical) for check in checks],
            [("form-pages", "craft", False), ("form-opens", "craft", True)],
        )
        self.assertIn("a.docx, b.docx : pas de page presque vide", checks[0].statement)
        self.assertEqual([verdict.status for verdict in found], ["failed", "failed"])
        self.assertIn(f"b.docx: {SPREAD}", found[0].evidence)
        self.assertEqual(
            [item["state"] for item in record], ["failed", "failed", "holds", "failed"]
        )
        # What the request looks like is no defect; a broken file always is.
        asked = Exam(EXAM.checks, set_aside={"pages": "a page each", "opens": "x"})
        checks, _, record = examiner_craft.judged(measures, asked, "en")
        self.assertEqual([check.id for check in checks], ["form-opens"])
        self.assertEqual(
            (record[0]["state"], record[0]["reason"]), ("set_aside", "a page each")
        )

    def test_every_point_is_said_in_every_language(self) -> None:
        for language, words in PLAN_LABELS.items():
            for point in ("opens", *examiner.FORM_POINTS):
                with self.subTest(language=language, point=point):
                    self.assertIn("{files}", words["craft_" + point])


class ExaminationTests(unittest.IsolatedAsyncioTestCase):
    async def examined(self, pages: Pages, exam: Exam = EXAM) -> examiner.Result:
        self.model = FakeModel(judge=[verdicts(C1="proven")])
        return await examiner.examine(
            ASKED,
            [Delivered("year.docx", report(), 1)],
            self.model,
            FakeInstruments(pages=pages),
            exam=exam,
        )

    async def test_a_defect_of_form_fails_a_proven_result(self) -> None:
        result = await self.examined(Pages(2, filled=(0.09, 0.08)))
        self.assertEqual(result.state, "partial")
        (failure,) = examiner.failures(result)
        self.assertEqual(failure["id"], "form-pages")
        self.assertIn(SPREAD, failure["observed"])
        self.assertFalse(failure["critical"])
        # Code decided it: the judge was asked about the person's checks only.
        self.assertNotIn("form-pages", json.dumps(self.model.seen))
        self.assertEqual(len(EXAM.checks), 1)
        assert result.exam is not None
        self.assertEqual(
            result.record()["exam"]["checks"][1]["origin"],
            "craft",
        )
        self.assertEqual(
            examiner.counts(result)["craft"], ["cut_text:holds", "pages:failed"]
        )

    async def test_what_holds_or_was_asked_adds_no_check(self) -> None:
        for pages, exam in (
            (Pages(1, filled=(0.4,)), EXAM),
            (
                Pages(2, filled=(0.09, 0.08)),
                Exam(EXAM.checks, set_aside={"pages": "a page each"}),
            ),
            # Not measured is no defect.
            (Pages(2), EXAM),
        ):
            result = await self.examined(pages, exam)
            self.assertEqual((result.state, len(result.verdicts)), ("proven", 1))

    async def test_a_file_nobody_can_open_fails_the_result(self) -> None:
        self.model = FakeModel(judge=[verdicts(C1="not_proven")])
        result = await examiner.examine(
            ASKED,
            [Delivered("year.docx", b"PK broken", 1)],
            self.model,
            FakeInstruments(),
            exam=EXAM,
        )
        self.assertEqual(result.state, "failed")
        self.assertEqual(examiner.failures(result)[0]["id"], "form-opens")

    async def test_a_measure_that_breaks_measures_nothing(self) -> None:
        with patch.object(form, "spread", side_effect=RuntimeError):
            result = await self.examined(Pages(2, filled=(0.09, 0.08)))
        self.assertEqual(result.state, "proven")
        self.assertIn("form:RuntimeError", result.could_not_run)


class GovernedTurnTests(unittest.IsolatedAsyncioTestCase):
    """The defect goes back with its measure, and is said while it stands."""

    async def turn(self, versions: list[bytes], **given: Any) -> Any:
        real = examiner_observe.observe

        async def observed(files: Any, *rest: Any) -> Observation:
            observation = await real(files, *rest)
            observation.measures = [
                Measure("pages", file.name, SPREAD if file.content == WRONG else "")
                for file in files
            ]
            return observation

        with patch.object(examiner_observe, "observe", observed):
            return await run_turn(
                "govern",
                versions=versions,
                judged=lambda _: dict.fromkeys(("C1", "C2", "C3"), "proven"),
                **given,
            )

    async def test_it_goes_back_once_measured_and_disappears_when_repaired(
        self,
    ) -> None:
        outcome = await self.turn(
            [WRONG, RIGHT],
            script=[publication(), done(), publication(), done("Repaired.")],
        )
        self.assertIn(SPREAD, str(outcome.rounds[2][-1]["content"]))
        self.assertIn("3 of 3 proven", outcome.item.reponse)
        self.assertNotIn("nearly empty", outcome.item.reponse)
        self.assertEqual(outcome.stored[0]["state"], "proven")

    async def test_it_is_said_in_one_sentence_and_the_file_is_delivered(self) -> None:
        outcome = await self.turn([WRONG], lang="fr")
        self.assertIn(
            "- En échec : tally.csv : pas de page presque vide quand le contenu "
            "tient sur moins de pages",
            outcome.item.reponse,
        )
        self.assertNotIn(SPREAD, outcome.item.reponse)
        self.assertEqual((outcome.item.state, outcome.terminal), ("done", "completed"))
        self.assertEqual(
            outcome.stored[0]["reported"],
            "delivered_with_open_checks",
        )


if __name__ == "__main__":
    unittest.main()
