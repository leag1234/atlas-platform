"""Acceptance by use: a deliverable is used as the person will before it is
published (use_evidence.py). Cases are invented."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from services.orchestrator import (
    deliverable_check,
    expectations,
    office_build,
    use_evidence,
)
from services.orchestrator.code_tools import WorkTools
from services.orchestrator.project_document_tools import execute
from services.orchestrator.work_tool_selection import WorkToolSelection


def workbook(rent: int = 1200) -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["Item", "Amount"])
    sheet.append(["Rent", rent])
    sheet.append(["Groceries", 300])
    sheet.append(["Total", "=SUM(B2:B3)"])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


class FakeWorkspace:
    def __init__(self, writer: bool = True) -> None:
        self.files: dict[str, bytes] = {}
        self.writes: list[str] = []
        self.reads = 0
        if not writer:
            self.write_bytes = None  # type: ignore[assignment]

    async def write_bytes(self, path: str, content: bytes, timeout: float) -> int:
        self.writes.append(path)
        self.files[path] = content
        return len(content)

    async def invoke(
        self, action: str, args: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        assert action == "read_file_bytes", action
        self.reads += 1
        if args["path"] not in self.files:
            return {"error": "missing"}
        return {"content": base64.b64encode(self.files[args["path"]]).decode()}


class Published(RuntimeError):
    """Raised where publication goes on after the gate (the project listing)."""


def work_tools(workspace: FakeWorkspace) -> SimpleNamespace:
    async def public(method: str, path: str, **_: Any) -> tuple[int, Any]:
        if path == "":
            return 200, {"deliverables_folder_id": "folder-1"}
        return 200, {"items": [{"id": "folder-1", "revision": "r1"}]}

    execution = SimpleNamespace(
        check=AsyncMock(), broker=SimpleNamespace(public=public)
    )
    tools = SimpleNamespace(
        execution=execution,
        workspace=workspace,
        deliverables=[],
        requested_suffix=None,
        numbered_copies=False,
    )
    use_evidence.of(tools, create=True)
    return tools


def build(path: str = "budget.xlsx") -> str:
    return json.dumps({"path": path, "script": "sheet.GetRange('B2').SetValue(1200)"})


class Publication(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {"ATLAS_USE_GATE": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        self.seen: list[list[str]] = []

        async def listing(*_: Any) -> Any:
            self.seen.append(use_evidence.current(self.tools))
            raise Published()

        listed = patch(
            "services.orchestrator.work_save.project_file_paths", side_effect=listing
        )
        listed.start()
        self.addCleanup(listed.stop)
        self.workspace = FakeWorkspace()
        self.tools = work_tools(self.workspace)

    async def built(self, raw: bytes, path: str = "budget.xlsx") -> Any:
        with patch.object(office_build, "build", AsyncMock(return_value=raw)):
            return await execute(self.tools, "build_office_file", build(path), 60)

    async def test_a_built_workbook_is_written_to_the_workspace_and_named(
        self,
    ) -> None:
        raw = workbook()
        with self.assertRaises(ValueError) as refused:
            await self.built(raw)
        self.assertEqual(self.workspace.files["budget.xlsx"], raw)
        message = str(refused.exception)
        self.assertTrue(message.startswith("use_not_shown"), message)
        self.assertIn("budget.xlsx", message)
        self.assertIn("no content", message)

    async def test_refused_once_then_published_with_a_log(self) -> None:
        raw = workbook()
        with self.assertRaises(ValueError):
            await self.built(raw)
        with self.assertLogs(use_evidence.log, "WARNING") as logged:
            with self.assertRaises(Published):
                await self.built(raw)
        self.assertIn("use_missing", "\n".join(logged.output))
        self.assertEqual(self.seen, [[]])

    async def test_a_command_that_recomputes_the_file_lets_it_through(self) -> None:
        raw = workbook()
        with self.assertRaises(ValueError):
            await self.built(raw)
        await use_evidence.observe(
            self.tools,
            "run_command",
            json.dumps({"command": "python3 recompute.py budget.xlsx --set B2=900"}),
            {"exit_code": 0, "output": "Total: 1200", "workspace_changed": False},
        )
        self.assertEqual(self.workspace.reads, 0)
        # The file used is published as it is, from the workspace.
        with self.assertRaises(Published):
            await execute(
                self.tools,
                "publish_document",
                json.dumps({"path": "budget.xlsx", "sources": []}),
                60,
            )
        self.assertEqual(len(self.seen), 1)
        self.assertIn("recompute.py", self.seen[0][0])
        self.assertIn("Total: 1200", self.seen[0][0])

    async def test_a_use_before_publication_passes_the_first_time(self) -> None:
        raw = workbook()
        self.workspace.files["budget.xlsx"] = raw
        await use_evidence.observe(
            self.tools,
            "use_file",
            json.dumps({"path": "/workspace/budget.xlsx", "action": "recompute"}),
            {"values": {"B4": 1500}},
        )
        with self.assertRaises(Published):
            await execute(
                self.tools,
                "publish_document",
                json.dumps({"path": "budget.xlsx", "sources": []}),
                60,
            )
        self.assertIn("use_file", self.seen[0][0])

    async def test_a_rebuilt_file_needs_a_new_use(self) -> None:
        first = workbook(1200)
        self.workspace.files["budget.xlsx"] = first
        await use_evidence.observe(
            self.tools,
            "use_file",
            json.dumps({"path": "budget.xlsx", "action": "read"}),
            {"text": "Rent 1200"},
        )
        with self.assertRaises(ValueError) as refused:
            await self.built(workbook(1350))
        self.assertIn("use_not_shown", str(refused.exception))

    async def test_switched_off_nothing_changes(self) -> None:
        with patch.dict(os.environ, {"ATLAS_USE_GATE": "0"}):
            tools = work_tools(self.workspace)
            self.tools = tools
            self.assertIsNone(use_evidence.of(tools, create=True))
            with self.assertRaises(Published):
                with patch.object(
                    office_build, "build", AsyncMock(return_value=workbook())
                ):
                    await execute(tools, "build_office_file", build(), 60)
            selection = WorkToolSelection("documents")
        self.assertEqual(self.workspace.writes, [])
        self.assertNotIn("run_command", selection.groups["documents"])

    async def test_without_a_workspace_writer_the_file_is_published_as_before(
        self,
    ) -> None:
        self.workspace = FakeWorkspace(writer=False)
        self.tools = work_tools(self.workspace)
        with self.assertRaises(Published):
            await self.built(workbook())

    async def test_another_refusal_names_the_file_in_the_workspace(self) -> None:
        with (
            patch.object(deliverable_check, "substance_enabled", return_value=True),
            patch(
                "services.orchestrator.project_document_tools.substance_check",
                side_effect=ValueError("a formula reads the wrong line"),
            ),
        ):
            with self.assertRaises(ValueError) as refused:
                await self.built(workbook())
        message = str(refused.exception)
        self.assertIn("a formula reads the wrong line", message)
        self.assertIn("budget.xlsx in the workspace", message)


class Evidence(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {"ATLAS_USE_GATE": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        self.workspace = FakeWorkspace()
        self.tools = work_tools(self.workspace)
        evidence = use_evidence.of(self.tools)
        assert evidence is not None
        self.evidence: use_evidence.UseEvidence = evidence

    async def command(
        self, text: str, output: str = "", changed: bool = False, code: int = 0
    ) -> None:
        await use_evidence.observe(
            self.tools,
            "run_command",
            json.dumps({"command": text}),
            {"exit_code": code, "output": output, "workspace_changed": changed},
        )

    def used(self, path: str) -> list[str]:
        raw = self.workspace.files[path]
        import hashlib

        return self.evidence.summaries(path, hashlib.sha256(raw).hexdigest())

    async def test_the_command_that_writes_a_file_is_not_its_use(self) -> None:
        self.workspace.files["plan.docx"] = b"first draft"
        await self.command("python3 make_plan.py", "wrote plan.docx.", changed=True)
        self.assertEqual(self.used("plan.docx"), [])
        await self.command(
            "python3 -c \"print(open('plan.docx','rb').read()[:4])\"", "b'firs'"
        )
        self.assertEqual(len(self.used("plan.docx")), 1)

    async def test_an_edit_invalidates_the_earlier_uses(self) -> None:
        self.workspace.files["notes.md"] = b"# Notes\n"
        await use_evidence.observe(
            self.tools, "use_file", json.dumps({"path": "notes.md"}), {"text": "x"}
        )
        self.assertEqual(len(self.used("notes.md")), 1)
        await use_evidence.observe(
            self.tools,
            "write_file",
            json.dumps({"path": "notes.md", "content": "# Notes, again\n"}),
            {"diff": "..."},
        )
        self.workspace.files["notes.md"] = b"# Notes, again\n"
        self.assertEqual(self.used("notes.md"), [])
        # Read again after the change, a command that names it is a use.
        await self.command("cat notes.md", "# Notes, again", changed=True)
        self.assertEqual(self.used("notes.md"), [])
        await self.command("wc -l notes.md", "1 notes.md")
        self.assertEqual(len(self.used("notes.md")), 1)

    async def test_a_failed_or_refused_call_is_no_use(self) -> None:
        self.workspace.files["deck.pptx"] = b"slides"
        self.evidence.known["deck.pptx"] = None
        await use_evidence.observe(
            self.tools,
            "use_file",
            json.dumps({"path": "deck.pptx", "action": "render"}),
            {"error": "tool_not_selected"},
        )
        await self.command("python3 count.py deck.pptx", "Traceback", code=1)
        self.assertEqual(self.used("deck.pptx"), [])

    async def test_an_instrument_use_counts_for_the_bytes_it_used(self) -> None:
        import hashlib

        self.workspace.files["budget.xlsx"] = workbook(1200)
        other = hashlib.sha256(b"an earlier version").hexdigest()
        await use_evidence.observe(
            self.tools,
            "use_file",
            json.dumps({"path": "budget.xlsx", "edits": []}),
            {"path": "budget.xlsx", "sha256": other, "kind": "spreadsheet"},
        )
        # Used on other bytes than those in the workspace: no use of these.
        self.assertEqual(self.used("budget.xlsx"), [])
        self.assertEqual(len(self.evidence.summaries("budget.xlsx", other)), 1)
        self.assertEqual(self.workspace.reads, 0)

    async def test_the_app_instrument_records_its_steps(self) -> None:
        self.workspace.files["timer.html"] = b"<html></html>"
        await use_evidence.observe(
            self.tools,
            "use_app",
            json.dumps(
                {"path": "timer.html", "steps": [{"click": "Start"}, {"reload": True}]}
            ),
            {"state": {"text": "00:05"}, "screenshot": "A" * 5000},
        )
        [summary] = self.used("timer.html")
        self.assertIn("Start", summary)
        self.assertIn("00:05", summary)
        self.assertIn("<5000 characters>", summary)

    async def test_the_work_tools_record_every_result(self) -> None:
        tools = WorkTools.__new__(WorkTools)
        tools.workspace = self.workspace  # type: ignore[assignment]
        result = {"exit_code": 0, "output": "Total 700", "workspace_changed": False}
        tools.execute_call = AsyncMock(return_value=result)  # type: ignore[method-assign]
        self.workspace.files["sums.xlsx"] = b"cells"
        call: Any = SimpleNamespace(
            name="run_command",
            arguments=json.dumps({"command": "python3 check.py sums.xlsx"}),
        )
        self.assertEqual(await WorkTools.execute(tools, call, 30), result)
        found = use_evidence.of(tools)
        assert found is not None
        # First met with a command: its content is known, not yet used.
        self.assertIn("sums.xlsx", found.known)
        await WorkTools.execute(tools, call, 30)
        import hashlib

        self.assertEqual(
            len(found.summaries("sums.xlsx", hashlib.sha256(b"cells").hexdigest())), 1
        )

    def test_a_copy_atlas_wrote_is_not_saved_again(self) -> None:
        raw = workbook()
        asyncio.run(use_evidence.materialize(self.tools, "budget.xlsx", raw, 10))
        self.assertTrue(use_evidence.placed_copy(self.tools, "budget.xlsx", raw))
        self.assertFalse(
            use_evidence.placed_copy(self.tools, "budget.xlsx", workbook(10))
        )

    def test_paths_are_read_in_commands_and_outputs(self) -> None:
        self.assertEqual(
            use_evidence.named_paths(
                "cd /workspace && python3 -c \"load('./out/q3.xlsx')\" > log.txt; "
                "echo saved report.pdf."
            ),
            ["out/q3.xlsx", "log.txt", "report.pdf"],
        )
        self.assertEqual(use_evidence.relative("/tmp/q3.xlsx"), "")
        self.assertEqual(use_evidence.relative("../q3.xlsx"), "")


class Saving(unittest.IsolatedAsyncioTestCase):
    """What the harness writes in the workspace never becomes a project file."""

    async def test_instrument_output_and_atlas_copies_are_not_saved(self) -> None:
        import test_work_save as saving
        from services.orchestrator import terminal_client, work_save

        raw = workbook()
        page = io.BytesIO()
        from PIL import Image

        Image.new("RGB", (4, 3), (200, 40, 40)).save(page, "PNG")
        files = {
            "out/use/budget-1a2b3c4d-1.png": page.getvalue(),
            "out/use/run.log": b"rendered 1 page\n",
            "budget.xlsx": raw,
            "notes.md": b"# Field notes\n\nTwo sites visited.\n",
        }
        patch_text = "".join(
            f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
            f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+created\n"
            for path in files
        )
        with patch.dict(os.environ, {"ATLAS_USE_GATE": "1"}):
            tools: Any = saving.FakeTools()
            use_evidence.of(tools, create=True)
            tools.workspace = FakeWorkspace()
            await use_evidence.materialize(tools, "budget.xlsx", raw, 10)
            with patch.object(
                terminal_client, "ProjectPublisher", saving.FakePublisher
            ):
                saving.FakePublisher.instances = []
                report = await work_save.save_new_files(
                    saving.FakeExecution(),
                    saving.FakeWorkspace(patch_text, files),
                    tools,
                    [],
                )
        self.assertEqual([item["path"] for item in report["saved"]], ["notes.md"])
        skipped = {item["path"]: item["reason"] for item in report["skipped"]}
        self.assertEqual(skipped["out/use/budget-1a2b3c4d-1.png"], "harness_area")
        self.assertEqual(skipped["out/use/run.log"], "harness_area")
        self.assertEqual(skipped["budget.xlsx"], "publication_copy")
        self.assertEqual(len(tools.deliverables), 1)

    def test_the_harness_area_is_the_workspace_one(self) -> None:
        self.assertTrue(use_evidence.harness_file("/workspace/out/use/p-1.png"))
        self.assertTrue(use_evidence.harness_file("out/use"))
        self.assertFalse(use_evidence.harness_file("out/user-guide.md"))
        self.assertFalse(use_evidence.harness_file("folder-a/out/use/p.png"))


class Groups(unittest.TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {"ATLAS_USE_GATE": "1"})
        environment.start()
        self.addCleanup(environment.stop)

    def selection(self, group: str) -> WorkToolSelection:
        with patch.dict(os.environ, {"ATLAS_USE_TOOLS": "on"}):
            return WorkToolSelection(group)

    def test_every_group_that_makes_files_can_use_them(self) -> None:
        for group in ("documents", "spreadsheets", "presentations", "code"):
            tools = self.selection(group).groups[group]
            for name in (*use_evidence.USE_TOOLS, "run_command"):
                self.assertIn(name, tools, group)
        files = self.selection("files").groups["files"]
        self.assertLessEqual(set(use_evidence.USE_TOOLS), set(files))
        self.assertNotIn("run_command", files)

    def test_the_instruments_stay_offered_when_no_use_is_required(self) -> None:
        with patch.dict(os.environ, {"ATLAS_USE_GATE": "0"}):
            for group in (
                "code",
                "files",
                "documents",
                "spreadsheets",
                "presentations",
            ):
                with self.subTest(group=group):
                    selection = self.selection(group)
                    self.assertEqual(selection.use_names, ())
                    selection.reopen_enabled = True
                    selection.memory_enabled = True
                    selection.skills_enabled = True
                    selection.schedules_enabled = True
                    names = selection.names
                    self.assertIn("use_app", names)
                    self.assertIn("publish_document", names)
                    self.assertLessEqual(len(names), 16)
            self.assertNotIn("run_command", self.selection("documents").names)

    def test_the_use_tools_stay_declared_while_the_file_is_pending(self) -> None:
        selection = self.selection("documents")
        selection.memory_enabled = True
        selection.reopen_enabled = True
        pending = [True]
        selection.deliverable_pending = lambda: pending[0]
        names = selection.names
        for name in (*use_evidence.USE_TOOLS, "run_command", "publish_document"):
            self.assertIn(name, names)
        self.assertLessEqual(len(names), 16)
        self.assertEqual(len(selection.declarations()), len(names))
        pending[0] = False
        # With the earlier five-slot cut they leave once the file is published;
        # declared to the gateway capacity, they stay while there is room.
        with patch.dict(os.environ, {"ATLAS_DELIVERY_TOOLS_DECLARED": "0"}):
            self.assertNotIn("use_app", selection.names)
        self.assertIn("use_app", selection.names)

    def test_without_the_instruments_only_commands_are_added(self) -> None:
        with patch.dict(os.environ, {"ATLAS_USE_TOOLS": "off"}):
            tools = WorkToolSelection("documents").groups["documents"]
        self.assertIn("run_command", tools)
        self.assertNotIn("use_file", tools)


class Judges(unittest.IsolatedAsyncioTestCase):
    USES = ["run_command python3 recompute.py budget.xlsx -> exit 0: Total: 1500"]

    async def test_the_request_check_reads_the_uses(self) -> None:
        from decimal import Decimal

        model = SimpleNamespace(
            profile="atlas-qwen",
            strict=False,
            spent=Decimal(0),
            allowance=Decimal("0.1"),
        )
        tools = SimpleNamespace(
            check_model=model,
            request_text="A monthly budget whose total follows the amounts",
            earlier_requests=[],
            deliverable_checks=0,
            deliverable_refused=False,
            file_uses=list(self.USES),
        )
        complete = AsyncMock(return_value={"text": '{"gaps": [], "variants": []}'})
        text = b"Item,Amount\nRent,1200\nTotal,1500\n"
        await deliverable_check.review(
            tools, ".csv", None, text, text, [], complete=complete
        )
        awaited = complete.await_args
        assert awaited is not None
        payload = awaited.args[0]
        body = json.loads(payload["messages"][-1]["content"])
        self.assertEqual(body["facts"]["observed_uses"], self.USES)
        self.assertIn("observed_uses", payload["messages"][0]["content"])

    async def test_the_requirements_judge_reads_the_uses(self) -> None:
        seen: list[dict[str, Any]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            data = json.loads(payload["messages"][-1]["content"])
            seen.append(data)
            return {
                "text": json.dumps(
                    {
                        "results": [
                            {"id": item["id"], "met": True, "why": "recomputed"}
                            for item in data["requirements"]
                        ]
                    }
                )
            }

        ledger = expectations.Ledger("workbook")
        ledger.apply(
            {
                "new": [
                    {
                        "statement": "The total follows a changed amount",
                        "method": "judge",
                    }
                ]
            },
            1,
            ["A budget whose total follows the amounts"],
        )
        turn = expectations.TurnLedger(
            "workbook:x", ledger, "atlas-unconfigured", "en", complete=complete
        )
        turn.uses = list(self.USES)
        await turn.check_document(None, "Rent 1200 Total 1500", 30)
        self.assertEqual(seen[0]["facts"]["observed_uses"], self.USES)


if __name__ == "__main__":
    unittest.main()
