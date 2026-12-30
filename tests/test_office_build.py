"""Office files built by the ElixirOffice document engine (owner 2026-12-24)."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import subprocess
import unittest
import zipfile
from unittest.mock import AsyncMock, patch

from services.orchestrator import office_build, project_document_tools
from services.orchestrator.tool_failures import error_code
from services.orchestrator.work_tool_selection import WorkToolSelection


def package(text: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", f"<sst><si><t>{text}</t></si></sst>")
    return out.getvalue()


class Script(unittest.TestCase):
    def test_the_body_sits_between_the_blank_file_and_the_save(self) -> None:
        script = office_build.full_script(
            'Api.GetActiveSheet().SetName("Q1");', ".xlsx"
        )
        self.assertTrue(script.startswith('builder.OpenFile("empty/new.xlsx");'))
        self.assertLess(script.index("SetName"), script.index("catch (error)"))
        # The body runs through eval, so a syntax error is caught too.
        self.assertIn("eval(", script)
        self.assertIn('builder.SaveFile("xlsx", "result.xlsx");', script)

    def test_a_caught_error_is_read_back_from_the_package(self) -> None:
        caught = package(
            f"{office_build.MARKER} TypeError: Cannot read property &apos;x&apos;"
        )
        self.assertEqual(
            office_build.script_error(caught), "TypeError: Cannot read property 'x'"
        )
        self.assertIsNone(office_build.script_error(package("Totals 3960")))
        self.assertIsNone(office_build.script_error(b"not a package"))

    def test_the_line_of_an_error_is_told_apart_from_its_message(self) -> None:
        said = {}
        for line, text in ((3, "var tide = 2 metres;"), (9, "var fog = 1 day;")):
            error = "SyntaxError: Unexpected identifier"
            caught = package(
                f"{office_build.MARKER} {error} {office_build.PLACE} {line}: {text}"
            )
            found = office_build.script_error(caught)
            assert found is not None
            said[line] = office_build.explained(found)
            self.assertIn(
                f"The error is at line {line} of the script: {text}", said[line]
            )
            self.assertNotIn(office_build.PLACE, said[line])
        # The same error on another line is still the same error.
        codes = {error_code({"error": text}) for text in said.values()}
        self.assertEqual(len(codes), 1)
        self.assertEqual(
            office_build.explained("TypeError: x is null"),
            "script_error: TypeError: x is null. Correct the script and call "
            "build_office_file again.",
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the script")
    def test_the_script_finds_the_line_of_its_error(self) -> None:
        host = (
            "var said = '';"
            "var builder = {OpenFile() {}, SaveFile() {}, CloseFile() {}};"
            "var Api = {Save() {}, CreateParagraph() {"
            " return {AddText(text) { said = text; }}; },"
            " GetDocument() { return {Push() {}}; }};\n"
        )
        for body, message, place in (
            ("var a = 1;\nvar b = 2 c;\nvar d = 3;", "SyntaxError", "2: var b = 2 c;"),
            ("list(\n  1,\n  2 3\n);\nvar z = 1;", "SyntaxError", "3: 2 3"),
            (
                "var a = 1;\n\n  missing.call(a);",
                "ReferenceError",
                "3: missing.call(a);",
            ),
            ("var a = 1;\nthrow new Error('closed');", "Error: closed", "2: throw"),
            ("function open() {\n  return 1;\n", "SyntaxError", ""),
            ("var a = 1;", "", ""),
        ):
            done = subprocess.run(
                [
                    str(shutil.which("node")),
                    "-e",
                    host
                    + office_build.full_script(body, ".docx")
                    + "process.stdout.write(said);",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            with self.subTest(body=body):
                found, _, where = done.stdout.partition(f" {office_build.PLACE} ")
                self.assertIn(message, found)
                self.assertEqual(bool(found), bool(message))
                self.assertTrue(where.startswith(place), where)
                self.assertEqual(bool(where), bool(place))

    def test_without_the_engine_nothing_is_built(self) -> None:
        with patch.dict(os.environ, {"ATLAS_DOCENGINE_URL": ""}):
            self.assertFalse(office_build.enabled())
            with self.assertRaises(ValueError):
                asyncio.run(office_build.build("x", ".xlsx", 5))


def workbook(amount: object) -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.create_sheet("Q1", 0)
    del book[book.sheetnames[1]]
    sheet.append(["Month", "Gifts"])
    sheet.append(["January", amount])
    sheet.append(["Total", "=SUM(B2:B2)"])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


class NumbersAsText(unittest.TestCase):
    def test_a_number_written_as_text_is_found_with_its_cell(self) -> None:
        found = office_build.numbers_as_text(workbook("1200"))
        assert found is not None
        self.assertIn("B2", found)
        self.assertIn("Q1", found)

    def test_real_numbers_pass(self) -> None:
        self.assertIsNone(office_build.numbers_as_text(workbook(1200)))


class Tool(unittest.TestCase):
    def test_a_built_file_goes_through_publish_as_a_workspace_file(self) -> None:
        tools = AsyncMock()
        built = package("Totals 3960")
        with (
            patch.object(office_build, "build", AsyncMock(return_value=built)),
            patch.object(
                project_document_tools, "publish", AsyncMock(return_value={"ok": 1})
            ) as publish,
        ):
            result = asyncio.run(
                project_document_tools.build_and_publish(
                    tools, {"path": "budget.xlsx", "script": "x"}, 60
                )
            )
        self.assertEqual(result, {"ok": 1})
        self.assertEqual(publish.call_args.kwargs["raw"], built)
        self.assertEqual(publish.call_args.args[1]["path"], "budget.xlsx")

    def test_a_script_error_comes_back_for_a_correction(self) -> None:
        tools = AsyncMock()
        failed = package(f"{office_build.MARKER} ReferenceError: oSheet is not defined")
        with patch.object(office_build, "build", AsyncMock(return_value=failed)):
            with self.assertRaisesRegex(ValueError, "oSheet is not defined"):
                asyncio.run(
                    project_document_tools.build_and_publish(
                        tools, {"path": "budget.xlsx", "script": "x"}, 60
                    )
                )

    def test_other_formats_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            asyncio.run(
                project_document_tools.build_and_publish(
                    AsyncMock(), {"path": "notes.pdf", "script": "x"}, 60
                )
            )


class Groups(unittest.TestCase):
    def test_the_office_groups_offer_the_tool_where_the_engine_runs(self) -> None:
        with patch.dict(os.environ, {"ATLAS_DOCENGINE_URL": "http://127.0.0.1:9"}):
            chosen = WorkToolSelection("spreadsheets")
            chosen.memory_enabled = True
            chosen.reopen_enabled = True
            self.assertIn("build_office_file", chosen.names)
        with patch.dict(os.environ, {"ATLAS_DOCENGINE_URL": ""}):
            self.assertNotIn(
                "build_office_file", WorkToolSelection("spreadsheets").names
            )


if __name__ == "__main__":
    unittest.main()
