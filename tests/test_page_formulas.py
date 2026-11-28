import tempfile
import unittest
from pathlib import Path

import docx
from openpyxl import load_workbook

from packages.doc_render.page_formulas import computed
from packages.doc_render.renderer import render
from packages.doc_render.schema import Content


def content(
    rows: list[list[str]], headers: tuple[str, str] = ("Item", "Amount")
) -> Content:
    return Content.model_validate(
        {
            "title": "Plan",
            "sections": [
                {
                    "heading": "Costs",
                    "tables": [{"headers": list(headers), "rows": rows}],
                }
            ],
        }
    )


class PageFormulasTests(unittest.TestCase):
    def test_a_document_shows_the_sum_not_the_formula(self) -> None:
        table = content(
            [
                ["rental", "120"],
                ["snacks", "45"],
                ["posters", "80"],
                ["Total", "=SUM(B2:B4)"],
            ]
        )
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "plan.docx"
            render(table, out, image_root=Path(folder))
            cells = [
                cell.text for cell in docx.Document(str(out)).tables[0].rows[-1].cells
            ]
        self.assertEqual(cells, ["Total", "245"])

    def test_decimals_follow_the_column(self) -> None:
        table = content(
            [["Miete", "12,50"], ["Imbiss", "7,25"], ["Mittel", "=AVERAGE(B2:B3)"]],
            ("Posten", "Betrag"),
        )
        self.assertEqual(
            computed(table).sections[0].tables[0].rows[-1], ("Mittel", "9,88")
        )

    def test_arithmetic_is_computed(self) -> None:
        table = content([["base", "40"], ["double", "=B2*2"]])
        self.assertEqual(
            computed(table).sections[0].tables[0].rows[-1], ("double", "80")
        )

    def test_a_refused_formula_stops_the_render(self) -> None:
        table = content([["a", "1"], ["b", "=UNKNOWNFN(B2)"]])
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(ValueError):
            render(table, Path(folder) / "x.pdf", image_root=Path(folder))

    def test_a_workbook_keeps_its_formula(self) -> None:
        table = content([["rental", "120"], ["snacks", "45"], ["Total", "=SUM(B2:B3)"]])
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "plan.xlsx"
            render(table, out, image_root=Path(folder))
            sheet = load_workbook(out).active
            assert sheet is not None
            self.assertEqual(sheet.cell(4, 2).value, "=SUM(B2:B3)")

    def test_a_table_without_formula_is_unchanged(self) -> None:
        table = content([["rental", "120"]])
        self.assertIs(computed(table), table)


if __name__ == "__main__":
    unittest.main()
