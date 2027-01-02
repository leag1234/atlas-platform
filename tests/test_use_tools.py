"""Usage instruments: the agent uses its deliverable as the person will.

use_file recalculates a spreadsheet after edits made on a copy and lays out
documents and decks into pages; use_app runs the agent's own steps on an HTML
app, reload included. The office engine and the browser run for real when the
host has them (soffice, Playwright Chromium, the atlas-app-render image) and
are skipped otherwise; the rest of the logic is tested without them. Every
workbook, deck and page here is invented for the test.
"""

import asyncio
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import ValidationError

from services.orchestrator import app_render, app_render_worker, code_worker, use_tools
from services.orchestrator.loop import Call


def ledger_workbook(path: Path) -> None:
    """Inputs, a summary linked to them by formulas, and the same summary typed
    as constants (what a person would see as "not updating")."""
    import openpyxl

    book = openpyxl.Workbook()
    inputs = book.worksheets[0]
    inputs.title = "Inputs"
    inputs["A1"], inputs["B1"] = "Hours", 12
    inputs["A2"], inputs["B2"] = "Rate", 30
    inputs["A3"], inputs["B3"] = "Discount", 0.25
    linked = book.create_sheet("Linked")
    linked["A1"], linked["B1"] = "Gross", "=Inputs!B1*Inputs!B2"
    linked["A2"], linked["B2"] = "Net", "=B1*(1-Inputs!B3)"
    linked["A3"], linked["B3"] = "Per hour", "=B2/Inputs!B1"
    typed = book.create_sheet("Typed")
    typed["A1"], typed["B1"] = "Gross", 360
    typed["A2"], typed["B2"] = "Net", 270
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)


def deck(path: Path, titles: list[str]) -> None:
    from pptx import Presentation

    presentation = Presentation()
    for title in titles:
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text = title
    path.parent.mkdir(parents=True, exist_ok=True)
    presentation.save(str(path))


def blank_pdf(path: Path, pages: int) -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=300, height=400)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        writer.write(stream)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Workspace:
    """The Work container's worker, run in this process on a temporary root."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def invoke(
        self, action: str, args: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        self.calls.append((action, args))
        try:
            return await asyncio.to_thread(code_worker.perform, self.root, action, args)
        except (ValueError, OSError, KeyError) as exc:
            # The container's entry point answers these as a result.
            return {"error": str(exc)}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)


class SchemaTests(unittest.TestCase):
    def test_both_tools_are_declared_with_their_arguments(self) -> None:
        declared: Any = json.loads(json.dumps(use_tools.declarations()))
        found = {item["function"]["name"]: item for item in declared}
        self.assertEqual(set(found), {"use_file", "use_app"})
        file_schema = found["use_file"]["function"]["parameters"]
        self.assertEqual(file_schema["required"], ["path"])
        self.assertEqual(
            set(file_schema["properties"]), {"path", "edits", "read", "render"}
        )
        app_schema = found["use_app"]["function"]["parameters"]
        self.assertEqual(set(app_schema["properties"]), {"path", "steps", "read"})
        step = app_schema["$defs"]["AppStep"]["properties"]["action"]["enum"]
        self.assertEqual(
            set(step), {"click", "set", "key", "reload", "wait", "hold", "drag"}
        )

    def test_arguments_are_validated(self) -> None:
        good = use_tools.arguments(
            "use_file",
            json.dumps(
                {
                    "path": "out/plan.xlsx",
                    "edits": [{"sheet": "Inputs", "cell": "b2", "value": 4.5}],
                    "read": ["Linked!B1:B3"],
                }
            ),
        )
        self.assertEqual(good["edits"][0]["value"], 4.5)
        self.assertFalse(good["render"])
        for wrong in (
            {"path": "x.xlsx", "edits": [{"cell": "not a cell"}]},
            {"path": "x.xlsx", "colour": "red"},
            {"path": "x.xlsx", "read": ["A1" * 200]},
            {"path": ""},
        ):
            with self.assertRaises(ValidationError):
                use_tools.arguments("use_file", json.dumps(wrong))
        app = use_tools.arguments("use_app", json.dumps({"path": "out/app.html"}))
        self.assertEqual(app["read"], list(use_tools.READ_ALL))
        with self.assertRaises(ValidationError):
            use_tools.arguments(
                "use_app",
                json.dumps({"path": "a.html", "steps": [{"action": "juggle"}]}),
            )

    def test_the_switch_declares_or_hides_them(self) -> None:
        from services.orchestrator.code_tools import declarations

        def names(scoped: bool = True) -> set[str]:
            declared: Any = json.loads(json.dumps(declarations(scoped=scoped)))
            return {str(item["function"]["name"]) for item in declared}

        with patch.dict(os.environ, {"ATLAS_USE_TOOLS": "off"}):
            self.assertFalse({"use_file", "use_app"} & names())
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ATLAS_USE_TOOLS", None)
            self.assertLessEqual({"use_file", "use_app"}, names())
        # The unscoped code mode never had them.
        self.assertFalse({"use_file", "use_app"} & names(scoped=False))


class FileWithoutEngineTests(Case):
    """The comparison logic, the office engine replaced by a stand-in."""

    def test_an_edit_changes_linked_formulas_only(self) -> None:
        ledger_workbook(self.root / "out" / "ledger.xlsx")
        before = digest(self.root / "out" / "ledger.xlsx")
        seen: list[list[str]] = []

        def convert(sources: list[Path], to: str, outdir: Path, *_: Any) -> list[Path]:
            seen.append([source.name for source in sources])
            outdir.mkdir(parents=True, exist_ok=True)
            results = []
            for source in sources:
                result = outdir / (source.stem + "." + to)
                shutil.copyfile(source, result)
                results.append(result)
            return results

        computed = {
            "before": {"Linked!B1": 360, "Linked!B2": 270, "Linked!B3": 22.5},
            "after": {"Linked!B1": 600, "Linked!B2": 450, "Linked!B3": 22.5},
        }

        def values(path: Path, keys: list[str]) -> dict[str, Any]:
            return {key: computed[path.stem][key] for key in keys}

        with (
            patch.object(code_worker, "office_convert", convert),
            patch.object(code_worker, "use_values", values),
        ):
            result = code_worker.perform(
                self.root,
                "use_file",
                {
                    "path": "/workspace/out/ledger.xlsx",
                    "edits": [{"sheet": "Inputs", "cell": "B1", "value": 20}],
                    "read": ["Typed!B1:B2", "Inputs!B1"],
                },
            )
        self.assertNotIn("error", result, result)
        self.assertEqual(seen, [["before.xlsx", "after.xlsx"]])
        self.assertEqual(result["sha256"], before)
        self.assertTrue(result["original_unchanged"])
        self.assertEqual(digest(self.root / "out" / "ledger.xlsx"), before)
        self.assertEqual(result["formula_cells"], 3)
        self.assertEqual(
            [item["cell"] for item in result["formulas"]],
            ["Linked!B1", "Linked!B2", "Linked!B3"],
        )
        self.assertEqual(
            result["edits"], [{"cell": "Inputs!B1", "before": 12, "after": 20}]
        )
        self.assertEqual(
            [
                (item["cell"], item["before"], item["after"])
                for item in result["changed"]
            ],
            [("Linked!B1", 360, 600), ("Linked!B2", 270, 450)],
        )
        self.assertEqual(result["unchanged_count"], 1)
        # The typed summary holds no formula: an edit can never reach it.
        self.assertEqual(result["read"]["Typed!B1"], 360)
        self.assertEqual(result["read"]["Inputs!B1"], 20)
        self.assertEqual(result["read_before"]["Inputs!B1"], 12)

    def test_formula_errors_are_listed(self) -> None:
        ledger_workbook(self.root / "a.xlsx")

        def convert(sources: list[Path], to: str, outdir: Path, *_: Any) -> list[Path]:
            outdir.mkdir(parents=True, exist_ok=True)
            for source in sources:
                shutil.copyfile(source, outdir / source.name)
            return [outdir / source.name for source in sources]

        with (
            patch.object(code_worker, "office_convert", convert),
            patch.object(
                code_worker,
                "use_values",
                lambda path, keys: {key: "#DIV/0!" for key in keys},
            ),
        ):
            result = code_worker.perform(self.root, "use_file", {"path": "a.xlsx"})
        self.assertEqual(len(result["formula_errors"]), 3)
        self.assertNotIn("changed", result)

    def test_a_missing_engine_is_said(self) -> None:
        ledger_workbook(self.root / "a.xlsx")
        with patch("shutil.which", return_value=None):
            result = code_worker.perform(self.root, "use_file", {"path": "a.xlsx"})
        self.assertEqual(result["error"], "office_engine_unavailable")

    def test_unknown_sheet_and_bad_reference_are_said(self) -> None:
        import openpyxl

        ledger_workbook(self.root / "a.xlsx")
        book = openpyxl.load_workbook(self.root / "a.xlsx")
        with self.assertRaisesRegex(
            ValueError, "unknown_sheet: Nowhere; sheets: Inputs"
        ):
            code_worker.use_sheet(book, "Nowhere")
        with self.assertRaisesRegex(ValueError, "invalid_cell_reference"):
            code_worker.use_read(book, ["Inputs!B"])
        values, truncated = code_worker.use_read(book, ["'Inputs'!A1:B2", "B3"])
        self.assertEqual(
            values,
            {
                "Inputs!A1": "Hours",
                "Inputs!B1": 12,
                "Inputs!A2": "Rate",
                "Inputs!B2": 30,
                "Inputs!B3": 0.25,
            },
        )
        self.assertFalse(truncated)

    def test_other_files_and_paths_are_refused(self) -> None:
        (self.root / "notes.txt").write_text("plain")
        (self.root / "page.html").write_text("<p>x</p>")
        blank_pdf(self.root / "two.pdf", 2)
        cases = {
            "notes.txt": "unsupported_file_type",
            "page.html": "use_app",
            "missing.xlsx": "file_not_found",
            "../outside.xlsx": "path_must_be_relative_and_inside_workspace",
        }
        for path, expected in cases.items():
            result = code_worker.perform(self.root, "use_file", {"path": path})
            self.assertIn(expected, result["error"], path)
        result = code_worker.perform(
            self.root,
            "use_file",
            {"path": "two.pdf", "edits": [{"cell": "A1", "value": 1}]},
        )
        self.assertEqual(result["error"], "edits_apply_to_spreadsheets_only")

    def test_a_pdf_is_counted_without_the_engine(self) -> None:
        blank_pdf(self.root / "out" / "two.pdf", 2)
        result = code_worker.perform(self.root, "use_file", {"path": "out/two.pdf"})
        self.assertEqual(result["page_count"], 2)
        self.assertEqual(result["empty_pages"], [1, 2])
        self.assertEqual(result["sha256"], digest(self.root / "out" / "two.pdf"))

    def test_a_corrupt_file_is_a_typed_error(self) -> None:
        (self.root / "broken.xlsx").write_bytes(b"not a zip")
        result = code_worker.perform(self.root, "use_file", {"path": "broken.xlsx"})
        self.assertEqual(result["error"], "file_unreadable")
        self.assertNotIn("not a zip", json.dumps(result))


@unittest.skipUnless(shutil.which("soffice"), "no office engine on this host")
class FileWithEngineTests(Case):
    """The real office engine: what the Work image runs."""

    def test_an_edit_reaches_the_linked_summary_not_the_typed_one(self) -> None:
        ledger_workbook(self.root / "out" / "ledger.xlsx")
        result = code_worker.perform(
            self.root,
            "use_file",
            {
                "path": "out/ledger.xlsx",
                "edits": [{"sheet": "Inputs", "cell": "B1", "value": 20}],
                "read": ["Linked!B1:B2", "Typed!B1:B2"],
            },
        )
        self.assertNotIn("error", result, result)
        changed = {
            item["cell"]: (item["before"], item["after"]) for item in result["changed"]
        }
        self.assertEqual(changed, {"Linked!B1": (360, 600), "Linked!B2": (270, 450)})
        self.assertEqual(result["read"]["Typed!B1"], 360)
        self.assertEqual(result["read"]["Linked!B1"], 600)
        self.assertTrue(result["original_unchanged"])

    def test_cached_values_are_never_trusted(self) -> None:
        import zipfile

        ledger_workbook(self.root / "plain.xlsx")
        stale = io.BytesIO()
        with (
            zipfile.ZipFile(self.root / "plain.xlsx") as source,
            zipfile.ZipFile(stale, "w") as copy,
        ):
            for item in source.infolist():
                data = source.read(item.filename)
                if item.filename.endswith("sheet2.xml"):
                    data = data.replace(
                        b"<f>Inputs!B1*Inputs!B2</f><v></v>",
                        b"<f>Inputs!B1*Inputs!B2</f><v>999</v>",
                    )
                    self.assertIn(b"999", data)
                copy.writestr(item, data)
        (self.root / "stale.xlsx").write_bytes(stale.getvalue())
        result = code_worker.perform(self.root, "use_file", {"path": "stale.xlsx"})
        values = {item["cell"]: item["value"] for item in result["formulas"]}
        self.assertEqual(values["Linked!B1"], 360)

    def test_a_deck_is_counted_and_drawn(self) -> None:
        deck(self.root / "out" / "talk.pptx", ["Opening", "Middle", "Closing"])
        result = code_worker.perform(
            self.root, "use_file", {"path": "out/talk.pptx", "render": True}
        )
        self.assertNotIn("error", result, result)
        self.assertEqual((result["slide_count"], result["page_count"]), (3, 3))
        self.assertEqual(
            [page["text"] for page in result["pages"]], ["Opening", "Middle", "Closing"]
        )
        if shutil.which("pdftoppm"):
            self.assertEqual(len(result["rendered"]), 3)
            for image in result["rendered"]:
                drawn = self.root / image.removeprefix("/workspace/")
                self.assertTrue(drawn.read_bytes().startswith(b"\x89PNG"))

    def test_a_document_is_laid_out_into_pages(self) -> None:
        from docx import Document

        document = Document()
        for number in range(3):
            document.add_paragraph("Section text " + str(number))
            document.add_page_break()  # type: ignore[no-untyped-call]
        document.add_paragraph("Last")
        document.save(str(self.root / "memo.docx"))
        result = code_worker.perform(self.root, "use_file", {"path": "memo.docx"})
        self.assertEqual(result["page_count"], 4)
        self.assertIn("Section text 0", result["pages"][0]["text"])


class FakeTools:
    def __init__(self, root: Path) -> None:
        self.workspace = Workspace(root)


class ExecuteTests(Case):
    def setUp(self) -> None:
        super().setUp()
        self.tools = FakeTools(self.root)

    def run_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return asyncio.run(
            use_tools.execute(self.tools, name, json.dumps(arguments), 30)
        )

    def test_invalid_arguments_are_a_tool_result(self) -> None:
        result = self.run_tool("use_file", {"path": "a.xlsx", "edits": [{"cell": "?"}]})
        self.assertEqual(result["error"], "invalid_tool_arguments")
        self.assertEqual(self.tools.workspace.calls, [])

    def test_use_file_runs_in_the_workspace(self) -> None:
        blank_pdf(self.root / "one.pdf", 1)
        result = self.run_tool("use_file", {"path": "one.pdf"})
        self.assertEqual(result["page_count"], 1)
        self.assertEqual(self.tools.workspace.calls[0][0], "use_file")

    def test_use_app_opens_the_exact_workspace_bytes(self) -> None:
        page = b"<!DOCTYPE html><html><head></head><body><p>Board</p></body></html>"
        (self.root / "out").mkdir()
        (self.root / "out" / "board.html").write_bytes(page)
        used = AsyncMock(return_value={"loaded": True, "steps": []})
        with patch.object(app_render, "use", used):
            result = self.run_tool(
                "use_app",
                {
                    "path": "out/board.html",
                    "steps": [{"action": "reload"}],
                    "read": ["storage"],
                },
            )
        self.assertEqual(result["sha256"], hashlib.sha256(page).hexdigest())
        self.assertTrue(result["loaded"])
        assert used.await_args is not None
        document, steps, read, _ = used.await_args.args
        self.assertEqual(document, page)
        self.assertEqual(
            steps,
            [
                {
                    "action": "reload",
                    "target": "",
                    "value": None,
                    "content": None,
                    "times": 1,
                }
            ],
        )
        self.assertEqual(read, ["storage"])

    def test_use_app_takes_html_only(self) -> None:
        result = self.run_tool("use_app", {"path": "out/plan.xlsx"})
        self.assertEqual(result["error"], "unsupported_file_type")
        result = self.run_tool("use_app", {"path": "missing.html"})
        self.assertIn("error", result)

    def test_off_means_not_run(self) -> None:
        with patch.dict(os.environ, {"ATLAS_USE_TOOLS": "0"}):
            result = self.run_tool("use_file", {"path": "one.pdf"})
        self.assertEqual(result["error"], "unknown_code_tool")


class WorkToolsTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_work_turn_dispatches_and_reports_the_tool(self) -> None:
        from services.orchestrator.code_tools import WorkTools

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        blank_pdf(root / "out" / "brief.pdf", 3)
        execution = MagicMock()
        execution.check = AsyncMock()
        tools = WorkTools(Workspace(root), execution)  # type: ignore[arg-type]
        emitted = AsyncMock()
        with patch.object(tools, "emit", emitted):
            result = await tools.execute(
                Call("u1", "use_file", json.dumps({"path": "out/brief.pdf"})), 30
            )
            with patch.dict(os.environ, {"ATLAS_USE_TOOLS": "off"}):
                hidden = await tools.execute(
                    Call("u2", "use_file", json.dumps({"path": "out/brief.pdf"})), 30
                )
        self.assertEqual(result["trust"], "untrusted")
        self.assertEqual(result["page_count"], 3)
        statuses = [call.kwargs["status"] for call in emitted.await_args_list[:2]]
        self.assertEqual(statuses, ["running", "completed"])
        self.assertEqual(hidden["error"], "unknown_code_tool")


class AppRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        app_render._semaphore = None

    async def test_off_and_short_deadlines_are_said(self) -> None:
        with patch.dict(os.environ, {"ATLAS_APP_RENDER": "off"}):
            result = await app_render.use(b"<p>x</p>", [], ["text"])
        self.assertEqual(result, {"error": "app_runtime_unavailable", "reason": "off"})
        with patch.dict(os.environ, {"ATLAS_APP_RENDER": "docker"}):
            result = await app_render.use(
                b"<p>x</p>", [], ["text"], app_render.MINIMUM_SECONDS - 1
            )
        self.assertEqual(result["reason"], "deadline")

    async def test_the_steps_go_to_the_worker_with_their_own_limit(self) -> None:
        run = AsyncMock(return_value=(["launched", "loaded"], {"loaded": True}))
        steps = [{"action": "click", "target": "Go", "value": None}] * 40
        with (
            patch.dict(os.environ, {"ATLAS_APP_RENDER": "docker"}),
            patch.object(app_render, "_run", run),
        ):
            result = await app_render.use(b"<p>x</p>", steps, ["text", "storage"])
        self.assertEqual(result, {"loaded": True})
        assert run.await_args is not None
        document, seconds, config, limit = run.await_args.args
        self.assertEqual(document, b"<p>x</p>")
        self.assertLessEqual(seconds, app_render.USE_SECONDS)
        self.assertEqual(len(config["use"]["steps"]), app_render.USE_STEPS)
        self.assertEqual(config["use"]["read"], ["text", "storage"])
        self.assertEqual(limit, app_render.USE_CONTAINER_SECONDS)

    async def test_a_page_that_hangs_on_a_step_does_not_respond(self) -> None:
        with (
            patch.dict(os.environ, {"ATLAS_APP_RENDER": "docker"}),
            patch.object(
                app_render,
                "_run",
                AsyncMock(return_value=(["launched", "loaded"], None)),
            ),
        ):
            result = await app_render.use(b"<p>x</p>", [], ["text"])
        self.assertEqual(result["error"], "app_not_responding")

    def test_the_container_limit_and_the_reaper_cover_a_use_run(self) -> None:
        with patch.dict(os.environ, {"ATLAS_APP_RENDER": "docker"}):
            command = app_render._command(
                "atlas-app-render-x", "pass", "{}", app_render.USE_CONTAINER_SECONDS
            )
        joined = " ".join(command)
        self.assertIn("--network none", joined)
        self.assertIn("KILL " + str(int(app_render.USE_CONTAINER_SECONDS)), joined)
        self.assertGreaterEqual(
            app_render.REAP_AFTER_SECONDS, app_render.USE_CONTAINER_SECONDS
        )

    def test_the_worker_runs_the_use_mode_on_request(self) -> None:
        with (
            patch("sys.argv", ["w", json.dumps({"use": {}})]),
            patch("sys.stdin", MagicMock()),
            patch.object(app_render_worker, "use_main", return_value=0) as used,
        ):
            self.assertEqual(app_render_worker.main(), 0)
        used.assert_called_once()


class FakeLocator:
    def __init__(self, count: int, visible: bool = True) -> None:
        self.total, self.visible = count, visible

    def count(self) -> int:
        return self.total

    def nth(self, index: int) -> "FakeLocator":
        return self

    def is_visible(self) -> bool:
        return self.visible

    @property
    def first(self) -> "FakeLocator":
        return self


class FakePage:
    """Only the ways in `present` find something."""

    def __init__(self, present: set[str]) -> None:
        self.present = present

    def locator(self, target: str) -> FakeLocator:
        return FakeLocator(int("selector" in self.present))

    def get_by_label(self, target: str, exact: bool = False) -> FakeLocator:
        return FakeLocator(int(("label" if exact else "label_partial") in self.present))

    def get_by_placeholder(self, target: str, exact: bool = False) -> FakeLocator:
        return FakeLocator(0)

    def get_by_role(self, role: str, name: str, exact: bool) -> FakeLocator:
        return FakeLocator(int((role if exact else role + "_partial") in self.present))

    def get_by_text(self, target: str, exact: bool = False) -> FakeLocator:
        return FakeLocator(int(("text" if exact else "text_partial") in self.present))


class LocatorOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            import playwright.sync_api  # noqa: F401
        except ImportError:
            self.skipTest("playwright is not installed")

    def test_a_selector_wins_then_the_action_picks_the_kind(self) -> None:
        both = FakePage({"selector", "label", "button"})
        self.assertEqual(
            app_render_worker.use_locator(both, "#qty", "set")[1], "selector"
        )
        named = FakePage({"label", "button"})
        self.assertEqual(
            app_render_worker.use_locator(named, "Total", "set")[1], "label"
        )
        self.assertEqual(
            app_render_worker.use_locator(named, "Total", "click")[1], "button"
        )
        self.assertEqual(
            app_render_worker.use_locator(FakePage({"text_partial"}), "Sav", "click")[
                1
            ],
            "text_partial",
        )
        # One word alone is a name before it is a tag of the page.
        self.assertEqual(
            app_render_worker.use_locator(both, "Label", "set")[1], "label"
        )
        tag = FakePage({"selector", "label_partial"})
        self.assertEqual(
            app_render_worker.use_locator(tag, "canvas", "click")[1], "selector"
        )
        self.assertEqual(
            app_render_worker.use_locator(FakePage(set()), "x", "click"), (None, "")
        )


NOTES = """<!DOCTYPE html><html><head><title>Errands</title></head><body>
<label for="entry">New errand</label><input id="entry">
<button id="add">Add</button><button id="wipe">Remove all</button>
<label>Boxes <input type="number" id="boxes" value="1"></label><output id="weight">2</output>
<ul id="list"></ul><button id="bad">Explode</button>
<script>
const load = () => JSON.parse(localStorage.getItem('errands') || '[]');
const draw = () => { document.getElementById('list').innerHTML = load().map((x) => '<li>' + x + '</li>').join(''); };
document.getElementById('add').onclick = () => {
  const all = load(); all.push(document.getElementById('entry').value);
  localStorage.setItem('errands', JSON.stringify(all)); draw();
};
document.getElementById('wipe').onclick = () => { if (confirm('Remove?')) { localStorage.removeItem('errands'); draw(); } };
document.getElementById('boxes').addEventListener('change', (e) => {
  document.getElementById('weight').textContent = String(Number(e.target.value) * 2);
});
document.getElementById('bad').onclick = () => { missingHelper(); };
draw();
</script></body></html>"""
SKETCH = """<!DOCTYPE html><html><head><title>Sketch</title></head><body>
<button onclick="ink.fillRect(at += 20, 10, 15, 15)">Draw</button>
<button>Idle</button>
<button onclick="setInterval(() => ink.fillRect(at += 1, 40, 1, 9), 16)">Run</button>
<canvas id="board" width="900" height="80"></canvas>
<script>const ink = document.getElementById("board").getContext("2d"); let at = 0;</script>
</body></html>"""

GARDEN = """<!DOCTYPE html><html><head><title>Garden</title><style>
#garden { display: grid; grid-template-columns: repeat(3, 60px); gap: 4px; }
.bed { height: 60px; background: #ddd; } .planted { background: #4a4; }
#pond { width: 200px; height: 100px; background: #ace; }
</style></head><body><button id="pump">Pump</button>
<button>Tools</button><button>Seeds</button>
<div id="garden"></div><div id="pond"></div><p id="told"></p><div id="shed"></div>
<div hidden><button id="cellar">Cellar</button></div>
<script>
const told = document.getElementById('told'), pond = document.getElementById('pond');
for (let i = 0; i < 6; i += 1) {
  const bed = document.createElement('div'); bed.className = 'bed';
  bed.addEventListener('click', () => bed.classList.toggle('planted'));
  document.getElementById('garden').append(bed);
}
let from = null, since = 0;
const across = (event) => Math.round(event.offsetX / 2);
pond.addEventListener('pointerdown', (event) => { from = across(event); });
pond.addEventListener('pointerup', (event) => {
  told.textContent = 'slid from ' + from + ' to ' + across(event);
});
pump.onpointerdown = () => { since = Date.now(); };
pump.onpointerup = () => {
  told.textContent = Date.now() - since > 600 ? 'pumped long enough' : 'too short';
};
document.querySelectorAll('button')[1].onclick = () => {
  document.getElementById('shed').innerHTML = '<button id="rake">Rake</button>';
};
</script></body></html>"""
HORN = """<!DOCTYPE html><html><head><title>Horn</title></head><body>
<button id="soft">Soft</button><button id="harsh">Harsh</button>
<button id="stop">Stop</button><button id="rec">Record</button>
<button id="save">Save</button><p id="told"></p>
<script>
let context, horn, level;
const play = (gain) => {
  if (!context) {
    context = new AudioContext(); horn = context.createOscillator();
    level = context.createGain(); horn.connect(level).connect(context.destination);
    horn.start();
  }
  level.gain.value = gain;
};
document.getElementById('soft').onclick = () => play(0.5);
document.getElementById('harsh').onclick = () => play(3);
document.getElementById('stop').onclick = () => level.disconnect(context.destination);
document.getElementById('rec').onclick = async () => {
  const input = await navigator.mediaDevices.getUserMedia({ audio: true });
  const recorder = new MediaRecorder(input);
  recorder.ondataavailable = (event) => {
    if (event.data.size) document.getElementById('told').textContent = 'recorded';
  };
  recorder.start(); setTimeout(() => recorder.stop(), 500);
};
document.getElementById('save').onclick = () => {
  const link = document.createElement('a'); link.download = 'horn.txt';
  link.href = URL.createObjectURL(new Blob(['tones'])); link.click();
};
</script></body></html>"""
STEPS: list[dict[str, Any]] = [
    {"action": "set", "target": "New errand", "value": "Post office"},
    {"action": "click", "target": "Add"},
    {"action": "set", "target": "Boxes", "value": 5},
    {"action": "reload"},
    {"action": "click", "target": "Not on the page"},
    {"action": "click", "target": "Explode"},
    {"action": "click", "target": "#wipe"},
]


def _local_browser() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            playwright.chromium.launch(headless=True).close()
    except Exception:  # noqa: BLE001 - any failure means no usable browser
        return False
    return True


def _docker_image() -> bool:
    if shutil.which("docker") is None:
        return False
    return (
        subprocess.run(
            ["docker", "image", "inspect", app_render.DEFAULT_IMAGE],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


class AppSteps(unittest.IsolatedAsyncioTestCase):
    mode = ""

    def setUp(self) -> None:
        if not self.mode:
            self.skipTest("runtime chosen by the subclasses")
        environment = patch.dict(os.environ, {"ATLAS_APP_RENDER": self.mode})
        environment.start()
        self.addCleanup(environment.stop)
        app_render._semaphore = None

    async def test_a_change_that_is_only_drawn_is_told(self) -> None:
        from services.orchestrator.examiner_observe import describe_app

        steps: list[dict[str, Any]] = [
            dict(action="click", target=name, value=None)
            for name in ("Draw", "Idle", "Run", "Idle")
        ]
        read: list[str] = [*use_tools.READ_ALL]
        result = await app_render.use(SKETCH.encode(), steps, read, step_text=4000)
        states = [step["state"].get("drawn") for step in result["steps"]]
        self.assertEqual(states, [None, "changed", None, "moves", "moves"])
        told = describe_app("sketch.html", result, asked=steps)
        self.assertEqual(told.count("only what is drawn changed"), 1)
        self.assertEqual(told.count("nothing changed on the page"), 1)
        self.assertEqual(told.count("the drawing moves by itself"), 2)
        # The one who writes the page is not charged the time it takes.
        plain = await app_render.use(SKETCH.encode(), steps[:1], read)
        self.assertNotIn("drawn", plain["steps"][1]["state"])

    async def test_a_field_is_typed_and_a_file_is_picked(self) -> None:
        from services.orchestrator.examiner_observe import describe_app

        page = """<!DOCTYPE html><title>Seed trays</title>
<label>Rows <input id="rows" type="number" value="20"></label>
<label>Label <input id="label"></label>
<button id="keep">Keep</button><label>Open <input id="open" type="file"></label>
<p id="told"></p><script>
const rows = document.getElementById('rows'), told = document.getElementById('told');
rows.oninput = () => { rows.value = Math.max(30, Number(rows.value)); };
document.getElementById('keep').onclick = () => {
  const link = document.createElement('a'); link.download = 'trays.json';
  link.href = URL.createObjectURL(new Blob([document.getElementById('label').value]));
  link.click();
};
document.getElementById('open').onchange = async (event) => {
  const file = event.target.files[0]; told.textContent = file.name + ': ' + await file.text();
};
</script>"""
        steps: list[dict[str, Any]] = [
            dict(action="set", target="Rows", value=75),
            dict(action="set", target="Label", value="Basil"),
            dict(action="click", target="Keep", value=None),
            dict(action="set", target="Open", value="trays.json"),
            dict(action="set", target="Open", value="old/first.json"),
            dict(action="set", target="Open", value="absent.json"),
            dict(
                action="set",
                target="#open",
                value="2019.json",
                content="Sage, version 1",
            ),
        ]
        result = await app_render.use(
            page.encode(),
            steps,
            [*use_tools.READ_ALL],
            beside={"old/first.json": b"Mint"},
        )
        typed, label, _, again, earlier, absent, written = result["steps"][1:]
        # The 7 became 30 before the 5 came.
        self.assertEqual(typed["field_shows"], "305")
        self.assertNotIn("field_shows", label)
        self.assertIn("trays.json: Basil", again["state"]["text"])
        self.assertIn("first.json: Mint", earlier["state"]["text"])
        self.assertFalse(absent["ok"])
        self.assertIn("trays.json", absent["error"])
        self.assertIn("2019.json: Sage, version 1", written["state"]["text"])
        told = describe_app("trays.html", result, asked=steps)
        self.assertIn("the field shows '305'", told)

    async def test_a_limit_is_passed_and_an_export_is_read(self) -> None:
        from services.orchestrator.examiner_observe import describe_app

        page = """<!DOCTYPE html><title>Ferry seats</title>
<button id="seat">Seat</button><button id="list">List</button>
<button id="photo">Photo</button><p id="sold">0 sold of 24</p><script>
let sold = 0;
const give = (name, parts) => { const link = document.createElement('a');
  link.download = name; link.href = URL.createObjectURL(new Blob(parts)); link.click(); };
document.getElementById('seat').onclick = () => {
  sold += 1; document.getElementById('sold').textContent = sold + ' sold of 24'; };
document.getElementById('list').onclick = () => give('crossing.csv', ['seat;price\\n'
  + Array.from({length: sold * 20}, (_, n) => n + ';7.50').join('\\n') + '\\nlast line']);
document.getElementById('photo').onclick = () =>
  give('deck.bin', [new Uint8Array([255, 216, 0, 200])]);
</script>"""
        steps: list[dict[str, Any]] = [
            dict(action="click", target="Seat", value=None, times=30),
            dict(action="click", target="List", value=None),
            dict(action="click", target="Photo", value=None),
        ]
        result = await app_render.use(page.encode(), steps, [*use_tools.READ_ALL])
        listed, photo = result["downloads"]
        self.assertTrue(listed["text"].startswith("seat;price\n0;7.50"))
        self.assertTrue(listed["text"].endswith("last line"))
        self.assertIn("characters not shown", listed["text"])
        self.assertEqual(photo["size_bytes"], 4)
        self.assertNotIn("text", photo)
        told = describe_app("ferry.html", result, asked=steps)
        self.assertIn("(30 times)", told)
        self.assertIn("30 sold of 24", told)
        self.assertIn("WHAT crossing.csv SAYS:\nseat;price", told)
        self.assertIn("last line", told)

    async def test_a_page_that_only_works_from_a_server_is_told(self) -> None:
        from services.orchestrator.examiner_observe import describe_app

        page = (
            "<!DOCTYPE html><title>Shelf</title><p>Shelf</p>"
            '<script {kind} src="parts/list.js"></script>'
        )
        script = (
            b"const b = document.createElement('button');"
            b"b.textContent = 'Add a book'; document.body.append(b);"
        )
        told = {}
        for kind in ('type="module"', "defer"):
            result = await app_render.use(
                page.replace("{kind}", kind).encode(),
                [dict(action="click", target="Add a book", value=None)],
                [*use_tools.READ_ALL],
                beside={"parts/list.js": script},
            )
            self.assertTrue(result["steps"][1]["ok"])
            told[kind] = result
        alone = told['type="module"']["opened_by_double_click"]
        self.assertEqual(alone["controls"], 0)
        self.assertIn("parts/list.js", alone["errors"][0])
        self.assertIn(
            "THE FILE DOES NOT GIVE THIS PAGE: it shows 0 kinds of controls instead "
            "of the 1 of these trials",
            describe_app("shelf.html", told['type="module"'], asked=[]),
        )
        self.assertNotIn("opened_by_double_click", told["defer"])

    async def test_controls_without_a_label_are_named_and_used(self) -> None:
        steps = [
            {"action": action, "target": target, "value": value}
            for action, target, value in (
                ("click", "div.bed:visible >> nth=4", None),
                ("drag", "#pond", "10,90>80,20"),
                ("hold", "#pump", 700),
                ("click", "Tools", None),
                ("hold", "Nowhere", 10),
                ("click", "#cellar", None),
            )
        ]
        result = await app_render.use(GARDEN.encode(), steps, list(use_tools.READ_ALL))
        self.assertEqual(result["page_errors"], [], result)
        opened, planted, slid, held, tools, missed, hidden = result["steps"]
        controls = {item["target"]: item for item in opened["state"]["controls"]}
        beds = controls["div.bed"]
        self.assertEqual((beds["count"], beds["laid_out"]), (6, "2 rows of 3"))
        # Two buttons share a tag with a third that has its own name.
        self.assertEqual(controls["button"]["places"], [1, 2])
        self.assertEqual(controls["button"]["named"], [[1, "Tools"], [2, "Seeds"]])
        self.assertIn("#pond", controls)
        # The frame around the beds only listens for them.
        self.assertNotIn("#garden", controls)
        self.assertTrue(planted["ok"], planted)
        self.assertEqual(len(planted["state"]["looks_changed"]), 1)
        self.assertIn("bed planted", planted["state"]["looks_changed"][0])
        # The same controls are not told again.
        self.assertNotIn("controls", planted["state"])
        self.assertIn("slid from 10 to 80", slid["state"]["text"])
        self.assertIn("pumped long enough", held["state"]["text"])
        self.assertIn("#rake", [c["target"] for c in tools["state"]["controls"]])
        self.assertEqual(missed["error"], "target_not_found")
        self.assertIn("hidden now", hidden["error"])

    async def test_what_the_page_plays_records_and_gives_is_reported(self) -> None:
        steps = [
            {"action": action, "target": target, "value": value}
            for action, target, value in (
                ("click", "Soft", None),
                ("wait", "", 400),
                ("click", "Harsh", None),
                ("wait", "", 400),
                ("click", "Stop", None),
                ("wait", "", 400),
                ("wait", "", 400),
                ("click", "Record", None),
                ("wait", "recorded", None),
                ("click", "Save", None),
                ("wait", "", 400),
            )
        ]
        result = await app_render.use(HORN.encode(), steps, list(use_tools.READ_ALL))
        self.assertEqual(result["page_errors"], [], result)
        states = [step["state"] for step in result["steps"]]
        # Nothing plays before the page makes a sound.
        self.assertNotIn("sound", states[0])
        self.assertTrue(0.3 < states[2]["sound"]["peak"] <= 1, states[2])
        self.assertNotIn("distorted", states[2]["sound"])
        self.assertTrue(states[4]["sound"]["distorted"], states[4])
        self.assertEqual(states[7]["sound"]["peak"], 0)
        self.assertIn("recorded", states[9]["text"])
        given = result["downloads"]
        self.assertEqual(
            [(file["name"], file["size_bytes"], file["step"]) for file in given],
            [("horn.txt", 5, 10)],
        )
        # The plain page of the other tests plays nothing and gives nothing.
        quiet = await app_render.use(NOTES.encode(), [], list(use_tools.READ_ALL))
        self.assertEqual(quiet["downloads"], [])
        self.assertNotIn("sound", quiet["steps"][0]["state"])

    async def test_a_place_among_others_says_which_one_it_is(self) -> None:
        """A tester took the key beside for the one it meant, and a page that
        worked was reported broken."""
        page = """<div id=keys><button>7</button><button aria-label=Comma>,</button>
        <button onclick="this.remove()">0</button></div>"""
        names = ["#keys button >> nth=1", "#keys button >> nth=2", "7"]
        steps: list[dict[str, Any]] = [
            dict(action="click", target=name, value=None) for name in names
        ]
        result = await app_render.use(page.encode(), steps, list(use_tools.READ_ALL))
        self.assertEqual(
            [step.get("named") for step in result["steps"]], [None, "Comma", "0", None]
        )
        from services.orchestrator.examiner_observe import describe_app

        told = describe_app("keys.html", result, asked=steps)
        self.assertIn('ok (found by selector: "Comma")', told)

    async def test_what_is_out_of_the_screen_is_said(self) -> None:
        """The browser scrolls by itself to what a step uses: a product whose main
        button is under the edge was found easy to use."""
        page = """<div style="height:200px;overflow:auto"><button>Water</button>
        <div style="height:900px"></div><button>Harvest</button></div>
        <button style="margin-top:3000px">Sell</button>"""
        steps: list[dict[str, Any]] = [
            dict(action="click", target=name, value=None)
            # Once scrolled to, it is there to see.
            for name in ("Water", "Harvest", "Harvest", "Sell")
        ]
        result = await app_render.use(page.encode(), steps, list(use_tools.READ_ALL))
        self.assertTrue(all(step["ok"] for step in result["steps"]), result)
        self.assertEqual(
            [step.get("off_screen", False) for step in result["steps"]],
            [False, False, True, False, True],
        )
        from services.orchestrator.examiner_observe import describe_app

        told = describe_app("farm.html", result, asked=steps)
        self.assertEqual(told.count("it was out of the screen"), 2)

    async def test_what_a_page_asks_is_answered_and_told(self) -> None:
        """A question was answered with nothing, and nobody was told: a working
        product was reported stuck on it."""
        page = """<p id=who>nobody</p>
        <button onclick="who.textContent = prompt('Who waters?', 'Ann') ?? 'left'">Ask</button>
        <button onclick="who.textContent = confirm('Dig?') ? 'dug' : 'kept'">Dig</button>"""
        steps: list[dict[str, Any]] = [
            dict(action="click", target=target, value=value)
            for target, value in (
                ("Ask", "Basil"),
                ("Ask", None),
                ("Ask", False),
                ("Dig", None),
                ("Dig", False),
            )
        ]
        result = await app_render.use(page.encode(), steps, list(use_tools.READ_ALL))
        said = [step["state"]["text"].split()[0] for step in result["steps"]]
        self.assertEqual(said, ["nobody", "Basil", "Ann", "left", "dug", "kept"])
        from services.orchestrator.examiner_observe import describe_app

        told = describe_app("plot.html", result, asked=steps)
        for line in (
            "Who waters? (answered Basil)",
            "Who waters? (left as it opened, with OK",
            "Who waters? (cancelled)",
            "Dig? (answered OK)",
            "Dig? (cancelled)",
        ):
            self.assertIn(line, told)

    async def test_steps_reload_and_storage(self) -> None:
        result = await app_render.use(NOTES.encode(), STEPS, list(use_tools.READ_ALL))
        self.assertTrue(result["loaded"], result)
        steps = result["steps"]
        self.assertEqual([step["step"] for step in steps], list(range(8)))
        self.assertEqual(steps[1]["found_by"], "label")
        self.assertIn("Post office", steps[2]["state"]["text"])
        self.assertEqual(
            steps[2]["state"]["storage"]["localStorage"], {"errands": '["Post office"]'}
        )
        weight = {
            field["name"]: field["value"] for field in steps[3]["state"]["fields"]
        }
        self.assertEqual(weight["weight"], "10")
        # After the reload, what was stored is still shown; the typed field is not.
        self.assertTrue(steps[4]["ok"])
        self.assertIn("Post office", steps[4]["state"]["text"])
        reloaded = {
            field["name"]: field["value"] for field in steps[4]["state"]["fields"]
        }
        self.assertEqual(reloaded["boxes"], "1")
        self.assertEqual(steps[5]["error"], "target_not_found")
        self.assertIn("missingHelper", steps[6]["page_errors"][0])
        self.assertEqual(result["dialogs"][0]["type"], "confirm")
        self.assertEqual(steps[7]["state"]["storage"]["localStorage"], {})


@unittest.skipUnless(_local_browser(), "no Playwright Chromium on this host")
class LocalAppSteps(AppSteps):
    mode = "local"


@unittest.skipUnless(_docker_image(), "atlas-app-render image not built")
class ContainerAppSteps(AppSteps):
    mode = "docker"


if __name__ == "__main__":
    unittest.main()
