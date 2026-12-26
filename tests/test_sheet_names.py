"""Sheet names in workbook formulas follow Excel's grammar.

Staging, 2026-12-25: quarterly workbooks named their sections by quarter and
their yearly sheet summed the quarters with bare prefixes (a quarter's total
read as <quarter>!C8). A quarter's name looks like a cell, so Excel needs it
quoted, and the renderer's sheets are numbered: every such workbook was
refused with a bare unknown_formula_sheet that named nothing, and the writer
could not repair it. A sheet prefix now resolves against the names a sheet is
known by, without case, is written back quoted exactly when Excel needs it,
and an unknown one is refused with its name, its cell and the names that
exist. A rendered workbook names each sheet after its section's heading (an
independent tester: tabs were numbered although the labels existed); the
heading as written and the section's number keep naming it.

The sheet names below are invented.
"""

from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook, load_workbook
from packages.doc_render import render
from packages.doc_render.formulas import (
    cache_formulas,
    needs_quotes,
    quote_sheet,
    resolve_sheets,
    split_sheet,
)
from packages.doc_render.schema import Content
from packages.doc_render.spreadsheet import sheet_titles
from services.orchestrator.presentation_delivery import build_project_document
from services.orchestrator.project_document_input import normalize


def content(markdown: str) -> Content:
    value = normalize(dict(path="book.xlsx", formulas=True, content=markdown))
    return Content.model_validate(value["content"])


def period(heading: str, first: int, second: int) -> str:
    return (
        f"## {heading}\n| Line | Amount |\n| --- | --- |\n"
        f"| Seeds | {first} |\n| Tools | {second} |\n| Total | =SUM(B2:B3) |\n"
    )


def rendered(
    markdown: str,
) -> tuple[dict[str, dict[str, object]], dict[str, dict[str, object]]]:
    """Per sheet and cell, the formula text and the cached value."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "book.xlsx"
        render(content(markdown), path, image_root=path.parent)
        return read(path)


def read(
    path: Path,
) -> tuple[dict[str, dict[str, object]], dict[str, dict[str, object]]]:
    formulas = load_workbook(path, data_only=False)
    values = load_workbook(path, data_only=True)
    try:
        return (
            {s.title: {c.coordinate: c.value for r in s for c in r} for s in formulas},
            {s.title: {c.coordinate: c.value for r in s for c in r} for s in values},
        )
    finally:
        formulas.close()
        values.close()


class GrammarTests(unittest.TestCase):
    def test_names_that_excel_quotes(self) -> None:
        for name in (
            "T1",
            "q4",
            "ABC12",
            "XFD1048576",
            "R1C1",
            "R",
            "c",
            "RC",
            "R12",
            "2025",
            "3rd",
            "Sales EU",
            "North-East",
            "O'Brien",
            "TRUE",
            "Ventes été",
            ".hidden",
            "",
        ):
            with self.subTest(name=name):
                self.assertTrue(needs_quotes(name))
        for name in (
            "Data",
            "Summary",
            "Sales_2025",
            "_draft",
            "v2.final",
            "XFE1",
            "ABCD1",
            "Rates",
            "Crops",
        ):
            with self.subTest(name=name):
                self.assertFalse(needs_quotes(name))

    def test_quoting_doubles_inner_apostrophes(self) -> None:
        self.assertEqual(quote_sheet("O'Brien"), "'O''Brien'")
        self.assertEqual(quote_sheet("Data"), "Data")
        self.assertEqual(quote_sheet("7"), "'7'")
        self.assertEqual(split_sheet("'O''Brien'!B2"), ("O'Brien", "B2"))
        self.assertEqual(split_sheet("T1!$C$8"), ("T1", "$C$8"))
        self.assertEqual(split_sheet("C8"), (None, "C8"))

    def test_prefixes_are_resolved_without_case_and_written_as_excel_reads_them(
        self,
    ) -> None:
        names = {"t1": "T1", "sales eu": "Sales EU", "data": "Data"}
        self.assertEqual(
            resolve_sheets("=t1!C8+'Sales EU'!B2*DATA!A1", names),
            "='T1'!C8+'Sales EU'!B2*Data!A1",
        )
        # A formula without a sheet prefix is returned unchanged.
        self.assertEqual(resolve_sheets("=SUM(B2:B5) * 2", names), "=SUM(B2:B5) * 2")


class EvaluatorTests(unittest.TestCase):
    """A workbook written by other code (the office engine) names its sheets."""

    def book(self, titles: list[str], summary: str) -> Path:
        workbook = Workbook()
        workbook.remove(workbook.worksheets[0])
        for number, title in enumerate(titles, 1):
            sheet = workbook.create_sheet(title)
            sheet.append(["Line", "Amount"])
            sheet.append(["Seeds", number * 10])
            sheet.append(["Total", "=SUM(B2:B2)"])
        workbook.create_sheet("Year").append(["Total", summary])
        path = Path(self.directory.name) / "book.xlsx"
        workbook.save(path)
        return path

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def test_cross_sheet_formulas_compute_with_any_spelling_of_the_name(self) -> None:
        for titles, summary in (
            (["T1", "T2", "T3", "T4"], "=T1!B3+t2!B3+'T3'!B3+'t4'!$B$3"),
            (["Q1", "Q2"], "=SUM(Q1!B2:B2)+q2!B3"),
            (["2025", "Sales EU"], "='2025'!B3+'sales eu'!B3"),
            (["O'Brien", "Plain"], "='O''Brien'!B3+PLAIN!B3"),
        ):
            with self.subTest(titles=titles):
                path = self.book(titles, summary)
                cache_formulas(path)
                _, values = read(path)
                expected = sum(number * 10 for number in range(1, len(titles) + 1))
                self.assertEqual(values["Year"]["B1"], expected)

    def test_an_unknown_sheet_is_named_with_its_cell_and_the_sheets(self) -> None:
        path = self.book(["T1", "T2"], "=T1!B3+T5!B3")
        with self.assertRaisesRegex(
            ValueError,
            "^unknown_formula_sheet:T5:cell_B1:sheet_Year:sheets_T1_T2_Year$",
        ):
            cache_formulas(path)


class SheetTitleTests(unittest.TestCase):
    """Each sheet carries its section's label, as Excel can keep it."""

    @staticmethod
    def titles(*labels: str) -> list[str]:
        return sheet_titles([dict(heading=label) for label in labels])

    def test_labels_in_any_language_are_kept(self) -> None:
        self.assertEqual(
            self.titles("Récoltes d'été", "Ventas 2026", "年度汇总", "Übersicht"),
            ["Récoltes d'été", "Ventas 2026", "年度汇总", "Übersicht"],
        )

    def test_excel_rules_are_applied(self) -> None:
        self.assertEqual(
            self.titles(
                "Costs: north/south [draft]?",
                "A very long heading that goes well past the limit",
                "'quoted'",
                "*/?",
                "history",
            ),
            [
                "Costs north south draft",
                "A very long heading that goes",
                "quoted",
                "4",
                "history (2)",
            ],
        )
        for title in self.titles("x" * 40, "Plan", "plan", "PLAN"):
            self.assertLessEqual(len(title), 31)

    def test_names_never_clash_without_case(self) -> None:
        self.assertEqual(
            self.titles("Plan", "plan", "PLAN", "plan (2)"),
            ["Plan", "plan (2)", "PLAN (3)", "plan (2) (2)"],
        )
        long = "y" * 31
        self.assertEqual(self.titles(long, long), [long, "y" * 27 + " (2)"])

    def test_a_sub_heading_names_its_section(self) -> None:
        self.assertEqual(
            sheet_titles(
                [dict(heading="Year", subheading="Spring"), dict(heading="Year")]
            ),
            ["Spring", "Year"],
        )


class RenderedWorkbookTests(unittest.TestCase):
    """A formula names a sheet by its tab, its section's heading or number."""

    PERIODS = "".join(
        period(name, number * 10, number)
        for number, name in enumerate(("P1", "P2", "Été", "Fourth part"), 1)
    )

    def test_tabs_carry_the_headings(self) -> None:
        formulas, _ = rendered("# Garden accounts\n" + self.PERIODS)
        self.assertEqual(list(formulas), ["P1", "P2", "Été", "Fourth part"])

    def test_a_summary_naming_sheets_by_tab_heading_or_number(self) -> None:
        markdown = (
            "# Garden accounts\n"
            + self.PERIODS
            + "## Year\n| Line | Amount |\n| --- | --- |\n"
            "| All | =P1!B4+p2!B4+'été'!B4+'Fourth part'!$B$4 |\n"
            "| First | =2*1!B4 |\n"
            "| Last | =4!B4 |\n"
        )
        formulas, values = rendered(markdown)
        self.assertEqual(
            formulas["Year"]["B2"], "='P1'!B4+'P2'!B4+'Été'!B4+'Fourth part'!$B$4"
        )
        self.assertEqual(formulas["Year"]["B3"], "=2*'P1'!B4")
        self.assertEqual(formulas["Year"]["B4"], "='Fourth part'!B4")
        self.assertEqual(values["Year"]["B2"], 110)
        self.assertEqual(values["Year"]["B3"], 22)
        self.assertEqual(values["Year"]["B4"], 44)
        # Formulas of one sheet are written as they were.
        self.assertEqual(formulas["P1"]["B4"], "=SUM(B2:B3)")

    def test_a_heading_excel_cannot_keep_whole_still_names_its_sheet(self) -> None:
        markdown = (
            "# Orchard\n"
            + period("North/south field", 4, 6)
            + period("Ana's plot", 1, 2)
            + "## Both\n| Line | Amount |\n| --- | --- |\n"
            "| Sum | ='north/south field'!B4+'Ana''s plot'!B4 |\n"
        )
        formulas, values = rendered(markdown)
        self.assertEqual(
            formulas["Both"]["B2"], "='North south field'!B4+'Ana''s plot'!B4"
        )
        self.assertEqual(values["Both"]["B2"], 13)

    def test_an_unknown_sheet_names_what_exists(self) -> None:
        markdown = (
            "# Garden accounts\n"
            + self.PERIODS
            + "## Year\n| Line | Amount |\n| --- | --- |\n| All | =P1!B4+P5!B4 |\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "book.xlsx"
            with self.assertRaisesRegex(
                ValueError,
                "^unknown_formula_sheet:P5:cell_B2:sheet_Year:sheets_1_to_5$",
            ):
                render(content(markdown), path, image_root=path.parent)

    def test_the_agent_reads_the_unknown_name_and_the_tabs(self) -> None:
        markdown = (
            "# Garden accounts\n"
            + period("P1", 1, 2)
            + period("P2", 3, 4)
            + "## Year\n| Line | Amount |\n| --- | --- |\n| All | =P7!B4 |\n"
        )
        with self.assertRaisesRegex(
            ValueError,
            "unknown_formula_sheet:P7:cell_B2:sheet_Year:sheets_1_to_3"
            r":named_P1_P2_Year \(formulas support",
        ):
            build_project_document(
                content(markdown), ".xlsx", [], max_bytes=16777216, timeout=60
            )


class LookupTests(unittest.TestCase):
    TABLE = (
        "# Stock\n## Fruit\n| Fruit | Crates | Price |\n| --- | --- | --- |\n"
        "| Apples | 4 | 2.5 |\n| Pears | 7 | 3 |\n| Plums | 2 | 4 |\n"
    )

    def value(self, formula: str) -> object:
        _, values = rendered(self.TABLE + f"| Lookup | {formula} | |\n")
        return values["Fruit"]["B5"]

    def test_exact_match_and_index(self) -> None:
        cases = {
            '=MATCH("pears",A2:A4,0)': 2,
            "=MATCH(2,B2:B4,0)": 3,
            '=INDEX(C2:C4,MATCH("Plums",A2:A4,0))': 4,
            "=INDEX(A2:C4,2,3)": 3,
            "=INDEX(A3:C3,2)": 7,
            '=IFERROR(MATCH("Figs",A2:A4,0),"none")': "none",
            '=IFERROR(INDEX(C2:C4,9),"none")': "none",
        }
        for formula, expected in cases.items():
            with self.subTest(formula=formula):
                self.assertEqual(self.value(formula), expected)

    def test_lookups_outside_what_is_computed_are_named(self) -> None:
        for formula, reason in (
            ('=MATCH("Pears",A2:A4)', "unsupported_formula_match_type"),
            ('=MATCH("Pears",A2:A4,1)', "unsupported_formula_match_type"),
            ('=MATCH("P*",A2:A4,0)', "unsupported_formula_wildcard"),
            ('=MATCH("Pears",A2:C4,0)', "formula_lookup_needs_one_row_or_column"),
            ("=INDEX(A2:C4,2)", "formula_index_needs_column"),
            ("=INDEX(C2:C4,0)", "unsupported_formula_index"),
            ("=INDEX(5,1)", "formula_lookup_needs_range"),
            ("=VLOOKUP(2,B2:C4,2,FALSE)", "unsupported_formula_function:VLOOKUP"),
        ):
            with self.subTest(formula=formula):
                with self.assertRaisesRegex(ValueError, "^" + reason + "$"):
                    self.value(formula)


if __name__ == "__main__":
    unittest.main()
