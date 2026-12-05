"""Charts of a produced workbook are counted from the file itself (staging 2026-12-05:
a script-made workbook with its chart counted 0 charts when opened read-only, and the
requested chart blocked its publication)."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

import openpyxl
from openpyxl.chart import BarChart, LineChart, Reference

from packages.doc_render.readback import xlsx_chart_counts
from services.orchestrator.constraints import views


def workbook(charts_per_sheet: list[int]) -> bytes:
    book = openpyxl.Workbook()
    for default in list(book.worksheets):
        book.remove(default)
    for index, count in enumerate(charts_per_sheet):
        sheet = book.create_sheet(f"Sheet {index + 1}")
        for row in range(1, 6):
            sheet.append([f"Q{row}", row * 3, row * 5])
        for k in range(count):
            chart = (BarChart if k % 2 == 0 else LineChart)()
            chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=5, max_col=3))
            sheet.add_chart(chart, f"E{1 + 15 * k}")
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


class ChartCounts(unittest.TestCase):
    def test_counts_per_sheet_from_the_package(self) -> None:
        for layout in ([0], [1], [2, 0, 1], [0, 3]):
            with self.subTest(layout=layout):
                self.assertEqual(xlsx_chart_counts(workbook(layout)), layout)

    def test_the_file_view_sees_the_charts_of_a_produced_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "made-by-a-script.xlsx"
            path.write_bytes(workbook([1, 2]))
            view = views._workbook(path)
        self.assertEqual(sum(block.kind == "chart" for block in view.blocks), 3)


if __name__ == "__main__":
    unittest.main()
