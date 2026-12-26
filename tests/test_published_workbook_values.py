"""A published workbook opens with its computed values, a workspace file is
published under any spelling of its workspace path, and the use gate says
to use a changed file again (staging 375). Cases are invented."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import unittest
from typing import Any
from unittest.mock import patch

import test_use_evidence as base
from services.orchestrator import (
    code_worker,
    deliverable_check,
    spreadsheet_values,
    use_evidence,
)
from services.orchestrator.project_document_tools import execute
from services.orchestrator.terminal_client import VerifiedDocument


def scripted_workbook() -> bytes:
    """A workbook as a script writes it: formulas without their results."""
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "March"
    sheet.append(["Line", "Amount"])
    sheet.append(["Seeds", 140])
    sheet.append(["Tools", 85])
    sheet.append(["Total", "=SUM(B2:B3)"])
    summary = book.create_sheet("Year")
    summary["A1"] = "Projected"
    summary["B1"] = "=March!B4*12"
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def computed_workbook() -> bytes:
    """The same workbook with its values cached, as an office engine saves it."""
    import zipfile

    source = zipfile.ZipFile(io.BytesIO(scripted_workbook()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b"<f>SUM(B2:B3)</f><v></v>", b"<f>SUM(B2:B3)</f>")
                data = data.replace(
                    b"<f>SUM(B2:B3)</f>", b"<f>SUM(B2:B3)</f><v>225</v>"
                )
            if item.filename == "xl/worksheets/sheet2.xml":
                data = data.replace(b"<f>March!B4*12</f><v></v>", b"<f>March!B4*12</f>")
                data = data.replace(
                    b"<f>March!B4*12</f>", b"<f>March!B4*12</f><v>2700</v>"
                )
            target.writestr(item, data)
    return out.getvalue()


class EngineWorkspace(base.FakeWorkspace):
    """A workspace whose worker recalculates as the office engine would."""

    def __init__(self, reply: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.recalculations = 0
        self.reply = reply

    async def invoke(
        self, action: str, args: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        if action != "recalculate":
            return await super().invoke(action, args, timeout)
        self.recalculations += 1
        if self.reply is not None:
            return self.reply
        content = computed_workbook()
        return {
            "recalculated": True,
            "content": base64.b64encode(content).decode(),
            "formula_cells": 2,
            "missing": 2,
            "changed": 2,
        }


def document(raw: bytes) -> VerifiedDocument:
    return VerifiedDocument(raw, b"preview", hashlib.sha256(raw).hexdigest())


class Values(unittest.IsolatedAsyncioTestCase):
    def test_formula_cells_without_values_are_counted(self) -> None:
        self.assertEqual(spreadsheet_values.formula_state(scripted_workbook()), (2, 2))
        self.assertEqual(spreadsheet_values.formula_state(computed_workbook()), (2, 0))

    async def test_a_scripted_workbook_is_published_with_its_values(self) -> None:
        workspace = EngineWorkspace()
        tools = base.work_tools(workspace)
        result = await spreadsheet_values.computed(
            tools, document(scripted_workbook()), from_workspace=True, seconds=60
        )
        self.assertEqual(workspace.recalculations, 1)
        self.assertEqual(spreadsheet_values.formula_state(result.content), (2, 0))

    async def test_values_already_there_are_kept_byte_for_byte(self) -> None:
        workspace = EngineWorkspace()
        tools = base.work_tools(workspace)
        built = document(computed_workbook())
        # Built by an engine (not in the workspace): nothing to recompute.
        kept = await spreadsheet_values.computed(
            tools, built, from_workspace=False, seconds=60
        )
        self.assertIs(kept, built)
        self.assertEqual(workspace.recalculations, 0)
        # Built by a script: the engine confirms the values, the bytes stay.
        workspace.reply = {"recalculated": False, "formula_cells": 2, "changed": 0}
        kept = await spreadsheet_values.computed(
            tools, built, from_workspace=True, seconds=60
        )
        self.assertIs(kept, built)
        self.assertEqual(workspace.recalculations, 1)

    async def test_an_engine_failure_publishes_the_file_as_it_was(self) -> None:
        workspace = EngineWorkspace({"error": "office_engine_unavailable"})
        tools = base.work_tools(workspace)
        built = document(scripted_workbook())
        with self.assertLogs(spreadsheet_values.log, "WARNING"):
            kept = await spreadsheet_values.computed(
                tools, built, from_workspace=True, seconds=60
            )
        self.assertIs(kept, built)


@unittest.skipUnless(shutil.which("soffice"), "office engine not installed")
class Engine(unittest.TestCase):
    def test_the_worker_recalculates_then_keeps_a_computed_workbook(self) -> None:
        from openpyxl import load_workbook

        first = code_worker.recalculate_action(
            {"content": base64.b64encode(scripted_workbook()).decode()}
        )
        self.assertTrue(first["recalculated"], first)
        self.assertEqual(first["missing"], 2)
        raw = base64.b64decode(first["content"])
        values = load_workbook(io.BytesIO(raw), data_only=True)
        self.assertEqual(values["March"]["B4"].value, 225)
        self.assertEqual(values["Year"]["B1"].value, 2700)
        formulas = load_workbook(io.BytesIO(raw))
        self.assertEqual(formulas["Year"]["B1"].value, "=March!B4*12")
        again = code_worker.recalculate_action({"content": first["content"]})
        self.assertFalse(again["recalculated"], again)


class Publication(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {"ATLAS_USE_GATE": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        self.checked: list[bytes] = []

        def substance(tools: Any, raw: bytes, seconds: float) -> str:
            self.checked.append(raw)
            return ""

        for patcher in (
            patch.object(deliverable_check, "substance_enabled", return_value=True),
            patch(
                "services.orchestrator.project_document_tools.substance_check",
                side_effect=substance,
            ),
            patch(
                "services.orchestrator.work_save.project_file_paths",
                side_effect=base.Published(),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.workspace = EngineWorkspace()
        self.tools = base.work_tools(self.workspace)

    async def publish(self, **arguments: Any) -> None:
        await execute(
            self.tools,
            "publish_document",
            json.dumps({"sources": [], **arguments}),
            60,
        )

    async def test_the_use_of_the_built_file_holds_after_recalculation(
        self,
    ) -> None:
        raw = scripted_workbook()
        self.workspace.files["plan.xlsx"] = raw
        await use_evidence.observe(
            self.tools,
            "use_file",
            json.dumps({"path": "/workspace/plan.xlsx", "edits": []}),
            {"path": "plan.xlsx", "sha256": hashlib.sha256(raw).hexdigest()},
        )
        with self.assertRaises(base.Published):
            await self.publish(path="/workspace/plan.xlsx")
        # Checked and published: the engine's workbook, with its values.
        self.assertEqual(spreadsheet_values.formula_state(self.checked[0]), (2, 0))
        evidence = use_evidence.of(self.tools)
        assert evidence is not None
        self.assertEqual(
            evidence.derived[hashlib.sha256(self.checked[0]).hexdigest()],
            hashlib.sha256(raw).hexdigest(),
        )

    async def test_a_workspace_file_is_published_under_any_spelling(self) -> None:
        self.workspace.files["plan.xlsx"] = computed_workbook()
        for spelling in ("/workspace/plan.xlsx", "./plan.xlsx"):
            with self.assertRaises(ValueError) as refused:
                await self.publish(path=spelling, title="Plan", formulas=True)
            # Past the arguments and the path: only the use is missing.
            self.assertIn("use_not_shown", str(refused.exception))
            self.assertIn("at plan.xlsx", str(refused.exception))
            self.tools.use_evidence.refused.clear()

    async def test_an_empty_content_is_no_content(self) -> None:
        self.workspace.files["plan.xlsx"] = computed_workbook()
        with self.assertRaises(ValueError) as refused:
            await self.publish(path="plan.xlsx", content=" ")
        self.assertIn("use_not_shown", str(refused.exception))

    async def test_a_path_outside_the_workspace_is_refused_with_the_form_asked(
        self,
    ) -> None:
        with self.assertRaises(ValueError) as refused:
            await self.publish(path="/tmp/plan.xlsx")
        message = str(refused.exception)
        self.assertTrue(message.startswith("invalid_deliverable_path"), message)
        self.assertIn("/workspace/report.xlsx", message)
        self.assertIn(".xlsx", message)

    async def test_switched_off_the_arguments_are_read_as_before(self) -> None:
        self.workspace.files["plan.xlsx"] = scripted_workbook()
        with patch.dict(
            os.environ, {"ATLAS_USE_GATE": "0", "ATLAS_SPREADSHEET_RECALC": "0"}
        ):
            with self.assertRaises(ValueError) as refused:
                await self.publish(path="/workspace/plan.xlsx")
            self.assertEqual(
                str(refused.exception), "Invalid deliverable path or format"
            )
            with self.assertRaises(ValueError) as refused:
                await self.publish(path="plan.xlsx", title="Plan")
            self.assertIn("title: unknown field", str(refused.exception))
            with self.assertRaises(base.Published):
                await self.publish(path="plan.xlsx")
        self.assertEqual(self.workspace.recalculations, 0)
        # Published as built: no value was computed into it.
        self.assertEqual(
            [spreadsheet_values.formula_state(raw) for raw in self.checked], [(2, 2)]
        )

    async def test_gate_off_a_workbook_still_opens_with_its_values(self) -> None:
        # The recalculation belongs to the delivered file, not to the use gate.
        self.workspace.files["plan.xlsx"] = scripted_workbook()
        with patch.dict(os.environ, {"ATLAS_USE_GATE": "0"}):
            with self.assertRaises(base.Published):
                await self.publish(path="plan.xlsx")
        self.assertEqual(self.workspace.recalculations, 1)

    async def test_a_file_changed_after_its_use_is_to_be_used_again(self) -> None:
        self.workspace.files["plan.xlsx"] = computed_workbook()
        await use_evidence.observe(
            self.tools,
            "use_file",
            json.dumps({"path": "plan.xlsx"}),
            {"path": "plan.xlsx", "sha256": hashlib.sha256(b"before").hexdigest()},
        )
        with self.assertRaises(ValueError) as refused:
            await self.publish(path="plan.xlsx")
        message = str(refused.exception)
        self.assertIn("use it again before publishing", message)
        self.assertIn("changed since you last used it", message)


class Saving(unittest.IsolatedAsyncioTestCase):
    async def test_the_agent_file_a_publication_delivered_is_not_saved_again(
        self,
    ) -> None:
        import test_work_save as saving
        from services.orchestrator import terminal_client, work_save

        raw = scripted_workbook()
        patch_text = (
            "diff --git a/plan.xlsx b/plan.xlsx\nnew file mode 100644\n"
            "--- /dev/null\n+++ b/plan.xlsx\n@@ -0,0 +1 @@\n+created\n"
        )
        with patch.dict(os.environ, {"ATLAS_USE_GATE": "1"}):
            tools: Any = saving.FakeTools()
            use_evidence.of(tools, create=True)
            # Published recalculated: the workspace keeps the bytes built.
            use_evidence.delivered(tools, "plan.xlsx", raw)
            with patch.object(
                terminal_client, "ProjectPublisher", saving.FakePublisher
            ):
                saving.FakePublisher.instances = []
                report = await work_save.save_new_files(
                    saving.FakeExecution(),
                    saving.FakeWorkspace(patch_text, {"plan.xlsx": raw}),
                    tools,
                    [],
                )
        self.assertEqual(report["saved"], [])
        self.assertEqual(
            report["skipped"], [{"path": "plan.xlsx", "reason": "publication_copy"}]
        )


if __name__ == "__main__":
    unittest.main()
