"""Office files a Work turn built with code are saved (staging 360)."""

from __future__ import annotations

import io
import unittest

from openpyxl import Workbook

from services.orchestrator.work_save import office_preview, skip_reason


def workbook() -> bytes:
    book = Workbook()
    sheet = book.create_sheet("Summary", 0)
    del book[book.sheetnames[1]]
    sheet.append(["Month", "Balance"])
    sheet.append(["January", "=January!B6"])
    january = book.create_sheet("January")
    january.append(["Item", "Amount"])
    january.append(["Salary", 2950])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


class OfficeFiles(unittest.TestCase):
    def test_a_workbook_a_script_wrote_is_saved_with_a_text_preview(self) -> None:
        raw = workbook()
        self.assertIsNone(skip_reason("budget.xlsx", raw))
        preview = office_preview("budget.xlsx", raw)
        assert preview is not None
        self.assertIn("Salary", preview.decode())

    def test_an_unreadable_office_file_is_not_saved(self) -> None:
        self.assertEqual(skip_reason("budget.xlsx", b"not a workbook"), "type")
        self.assertIsNone(office_preview("budget.xlsx", b"not a workbook"))

    def test_other_binary_files_stay_unsaved(self) -> None:
        self.assertEqual(skip_reason("data.bin", b"\x00\x01"), "type")


if __name__ == "__main__":
    unittest.main()
