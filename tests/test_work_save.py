"""Work turn file saving (option A, step A1): new files become project files."""

from __future__ import annotations

import base64
import io
import os
import tarfile
import unittest
from typing import Any
from unittest import mock

from PIL import Image

from services.orchestrator import terminal_client, work_save
from services.orchestrator.code_tools import wait_for_approval
from services.orchestrator.work_save import (
    archive_files,
    base_workspace_paths,
    changed,
    enabled,
    save_modified_files,
    save_new_files,
    save_turn_files,
    skip_reason,
)

from patch_changes import listed

PATCH = """diff --git a/folder-a/new.py b/folder-a/new.py
new file mode 100644
index 0000000..1111111
--- /dev/null
+++ b/folder-a/new.py
@@ -0,0 +1 @@
+print("hi")
diff --git a/folder-a/old.py b/folder-a/old.py
index 1111111..2222222 100644
--- a/folder-a/old.py
+++ b/folder-a/old.py
@@ -1 +1,2 @@
-old
+new
diff --git a/folder-a/bin.dat b/folder-a/bin.dat
new file mode 100644
index 0000000..3333333
GIT binary patch
diff --git a/folder-a/node_modules/x/index.js b/folder-a/node_modules/x/index.js
new file mode 100644
--- /dev/null
+++ b/folder-a/node_modules/x/index.js
@@ -0,0 +1 @@
+ignored
diff --git a/folder-a/image.png b/folder-a/image.png
new file mode 100644
--- /dev/null
+++ b/folder-a/image.png
@@ -0,0 +1 @@
+not text
diff --git a/folder-a/Dockerfile b/folder-a/Dockerfile
new file mode 100644
--- /dev/null
+++ b/folder-a/Dockerfile
@@ -0,0 +1 @@
+FROM scratch
"""


def make_archive(files: dict[str, bytes]) -> str:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return base64.b64encode(buffer.getvalue()).decode()


class FakeWorkspace:
    def __init__(self, patch: str, files: dict[str, bytes]) -> None:
        self.patch = patch
        self.files = files
        self.metadata_value: dict[str, object] = {"baseline": "a" * 40}
        self.invocations: list[tuple[str, dict[str, object]]] = []

    def metadata(self) -> dict[str, object]:
        return dict(self.metadata_value)

    async def invoke(
        self, action: str, args: dict[str, object], timeout: float
    ) -> dict[str, object]:
        self.invocations.append((action, args))
        if action == "export":
            return {
                "changes": listed(self.patch),
                "archive": make_archive(self.files),
            }
        raise AssertionError(action)


class FakeBroker:
    def __init__(self) -> None:
        self.org, self.project = "org", "project"
        self.files: list[dict[str, object]] = []

    async def public(self, method: str, path: str) -> tuple[int, dict[str, object]]:
        if path == "files/f1":
            return 200, {"id": "f1", "folder_id": "folder-a", "relative_path": "old.py"}
        if path == "files?limit=100":
            return 200, {"items": list(self.files), "next_cursor": None}
        return 200, {
            "items": [
                {"id": "folder-a", "revision": 7},
                {"id": "folder-b", "revision": 3},
            ]
        }


class FakeExecution:
    def __init__(self) -> None:
        self.broker = FakeBroker()
        self.session = {
            "base_file_versions": [
                {
                    "file_id": "f1",
                    "version_id": "v1",
                    "folder_id": "folder-a",
                    "relative_path": "old.py",
                },
            ]
        }

    async def check(self) -> None:
        return None


class FakeTools:
    def __init__(self) -> None:
        self.deliverables: list[dict[str, object]] = []


class FakePublisher:
    instances: list["FakePublisher"] = []

    def __init__(self, execution: object) -> None:
        self.execution = execution
        self.calls: list[dict[str, object]] = []
        FakePublisher.instances.append(self)

    async def publish(
        self,
        document: Any,
        name: str,
        strategy: str,
        source_version_ids: list[str],
        expected_parent_revision: int,
        key: str,
        timeout: float,
    ) -> dict[str, object]:
        self.calls.append(
            dict(
                name=name,
                strategy=strategy,
                source_version_ids=source_version_ids,
                expected_parent_revision=expected_parent_revision,
                content=document.content,
            )
        )
        return {"file_version_id": "new-" + name, "id": "receipt-" + name}


class ListingTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_page_of_a_large_folder_is_read(self) -> None:
        """Staging 2026-11-21: 1,188 chat files, read 20 pages of 50 at most."""
        from services.orchestrator.work_save import project_file_paths

        asked: list[str] = []

        class Pages:
            async def public(self, method: str, path: str) -> tuple[int, Any]:
                asked.append(path)
                number = int(path.split("cursor=")[1]) if "cursor=" in path else 0
                items = [
                    dict(
                        id=f"f{number}-{i}",
                        folder_id="folder-a",
                        relative_path=f"deck ({number * 100 + i}).pptx",
                    )
                    for i in range(100 if number < 24 else 88)
                ]
                return 200, dict(
                    items=items, next_cursor=str(number + 1) if number < 24 else None
                )

        execution = mock.Mock(broker=Pages())
        paths = await project_file_paths(execution, "folder-a")
        self.assertEqual(len(paths), 2488)
        self.assertEqual(len(asked), 25)
        self.assertTrue(all("limit=100" in path for path in asked))
        self.assertTrue(
            all(path.startswith("files?limit=100&folder_id=folder-a") for path in asked)
        )


class ParsePatchTests(unittest.TestCase):
    def test_binary_patch_paths_keep_new_or_modified_classification(self) -> None:
        patch = (
            "diff --git a/folder-a/chart.png b/folder-a/chart.png\n"
            "new file mode 100644\nindex 0000000..1111111\nGIT binary patch\n"
            "diff --git a/folder-a/data.csv b/folder-a/data.csv\n"
            "index 1111111..2222222 100644\n--- a/folder-a/data.csv\n"
            "+++ b/folder-a/data.csv\nGIT binary patch\n"
        )
        new, modified, binary = changed({"changes": listed(patch)})
        self.assertEqual(new, ["folder-a/chart.png"])
        self.assertEqual(modified, ["folder-a/data.csv"])
        self.assertEqual(binary, {"folder-a/chart.png", "folder-a/data.csv"})

    def test_new_modified_and_binary(self) -> None:
        new, modified, binary = changed({"changes": listed(PATCH)})
        self.assertEqual(
            new,
            [
                "folder-a/new.py",
                "folder-a/bin.dat",
                "folder-a/node_modules/x/index.js",
                "folder-a/image.png",
                "folder-a/Dockerfile",
            ],
        )
        self.assertEqual(modified, ["folder-a/old.py"])
        self.assertEqual(binary, {"folder-a/bin.dat"})

    def test_folder_prefix_and_base_paths(self) -> None:
        bases = base_workspace_paths(
            [{"folder_id": "folder-a", "relative_path": "old.py"}]
        )
        self.assertEqual(bases, {"folder-a/old.py"})

    def test_skip_reasons(self) -> None:
        self.assertEqual(skip_reason("x/node_modules/y.js", b"x"), "cache")
        self.assertEqual(skip_reason("x/.git/config", b"x"), "cache")
        self.assertEqual(skip_reason("x/a.pyc", b"x"), "cache")
        self.assertEqual(skip_reason("x/image.png", b"\x89PNG"), "type")
        self.assertEqual(skip_reason("x/a.py", b"\xff\xfe"), "binary")
        from packages.text_deliverables import TEXT_CHARACTER_LIMIT

        self.assertEqual(
            skip_reason("x/a.py", b"x" * (TEXT_CHARACTER_LIMIT + 1)), "size"
        )
        self.assertEqual(skip_reason("x/a.py", b"  \n"), "empty")
        self.assertIsNone(skip_reason("x/a.py", b"print(1)"))
        self.assertIsNone(skip_reason("x/Dockerfile", b"FROM scratch"))
        self.assertIsNone(skip_reason("x/Makefile", b"all:"))
        self.assertIsNone(skip_reason("x/LICENSE", b"Use it as you like."))
        self.assertEqual(skip_reason("x/LICENSE", b"\x00\x01"), "type")


def image_bytes(format: str, color: tuple[int, int, int]) -> bytes:
    buffer = io.BytesIO()
    with Image.new("RGB", (3, 2), color) as image:
        image.save(buffer, format=format)
    return buffer.getvalue()


class SaveNewFilesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        FakePublisher.instances = []
        self.files = {
            "folder-a/new.py": b'print("hi")\n',
            "folder-a/old.py": b"new\n",
            "folder-a/bin.dat": b"\x00\x01",
            "folder-a/node_modules/x/index.js": b"ignored\n",
            "folder-a/image.png": b"\x89PNG",
            "folder-a/Dockerfile": b"FROM scratch\n",
        }
        self.workspace = FakeWorkspace(PATCH, self.files)
        self.execution = FakeExecution()
        self.tools = FakeTools()

    async def test_publishes_new_allowed_files_only(self) -> None:
        with mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher):
            report = await save_new_files(
                self.execution,
                self.workspace,
                self.tools,
                self.execution.session["base_file_versions"],
            )
        publisher = FakePublisher.instances[0]
        names = [call["name"] for call in publisher.calls]
        self.assertEqual(names, ["new.py", "Dockerfile"])
        for call in publisher.calls:
            self.assertEqual(call["strategy"], "created")
            self.assertEqual(call["source_version_ids"], ["v1"])
            self.assertEqual(call["expected_parent_revision"], 7)
        self.assertEqual(publisher.calls[0]["content"], b'print("hi")\n')
        self.assertEqual(len(self.tools.deliverables), 2)
        self.assertEqual([s["path"] for s in report["saved"]], ["new.py", "Dockerfile"])
        skipped = {s["path"]: s["reason"] for s in report["skipped"]}
        self.assertEqual(skipped.get("folder-a/node_modules/x/index.js"), "cache")
        self.assertEqual(skipped.get("folder-a/image.png"), "invalid_image")
        self.assertEqual(
            [(item.name, item.code) for item in report["refused"]],
            [("image.png", "invalid_image")],
        )
        self.assertEqual(report["modified"], ["folder-a/old.py"])
        self.assertEqual(report["not_saved"], [])

    async def test_publishes_computed_images_in_varied_formats(self) -> None:
        cases = [
            ("folder-a/temperature.png", image_bytes("PNG", (10, 40, 90))),
            ("folder-a/ventilation.jpg", image_bytes("JPEG", (200, 120, 40))),
            ("folder-a/flux.webp", image_bytes("WEBP", (30, 180, 120))),
            ("folder-a/animation.gif", image_bytes("GIF", (90, 20, 160))),
        ]
        patch = "".join(
            f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
            "--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+binary\n"
            for path, _ in cases
        )
        workspace = FakeWorkspace(patch, dict(cases))
        with mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher):
            report = await save_new_files(self.execution, workspace, self.tools, [])
        publisher = FakePublisher.instances[0]
        self.assertEqual(
            [call["name"] for call in publisher.calls],
            [path.rsplit("/", 1)[1] for path, _ in cases],
        )
        for call, (_, content) in zip(publisher.calls, cases, strict=True):
            self.assertEqual(call["content"], content)
        self.assertEqual(len(self.tools.deliverables), len(cases))
        self.assertTrue(
            all(
                str(item.get("relative_path", "")).endswith(
                    (".png", ".jpg", ".webp", ".gif")
                )
                for item in self.tools.deliverables
            )
        )
        self.assertEqual(
            [item["path"] for item in report["saved"]],
            [path.rsplit("/", 1)[1] for path, _ in cases],
        )

    async def test_publishes_command_created_files_in_subfolders(self) -> None:
        cases = [
            ("folder-a/results/survey.csv", b"city,visits\nParis,12\n"),
            ("folder-a/reports/notes.md", b"# Field notes\n\nThree sites visited.\n"),
            ("folder-a/results/plain.txt", b"Measurements complete.\n"),
        ]
        patch = "".join(
            f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
            f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+created\n"
            for path, _ in cases
        )
        workspace = FakeWorkspace(patch, dict(cases))
        execution = FakeExecution()
        tools = FakeTools()
        with mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher):
            report = await save_new_files(execution, workspace, tools, [])
        publisher = FakePublisher.instances[0]
        self.assertEqual(
            [call["name"] for call in publisher.calls],
            ["results/survey.csv", "reports/notes.md", "results/plain.txt"],
        )
        self.assertEqual(
            [item["path"] for item in report["saved"]],
            ["results/survey.csv", "reports/notes.md", "results/plain.txt"],
        )

    async def test_command_created_cache_and_binary_files_stay_out(self) -> None:
        cases = [
            ("folder-a/.pytest_cache/cache.txt", b"cache\n"),
            ("folder-a/build/output.bin", b"\x00\x01"),
        ]
        patch = "".join(
            f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
            f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+created\n"
            for path, _ in cases
        )
        workspace = FakeWorkspace(patch, dict(cases))
        execution = FakeExecution()
        tools = FakeTools()
        with mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher):
            report = await save_new_files(execution, workspace, tools, [])
        self.assertEqual(report["saved"], [])
        self.assertEqual(FakePublisher.instances[0].calls, [])
        self.assertEqual(
            report["skipped"],
            [
                {"path": "folder-a/.pytest_cache/cache.txt", "reason": "cache"},
                {"path": "folder-a/build/output.bin", "reason": "type"},
            ],
        )

    async def test_malformed_image_binaries_are_not_published(self) -> None:
        cases = [
            ("folder-a/temperature.png", b"not a picture"),
            ("folder-a/ventilation.jpg", b"\xff\xd8\xff\xe0broken"),
        ]
        patch = "".join(
            f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
            "--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+binary\n"
            for path, _ in cases
        )
        workspace = FakeWorkspace(patch, dict(cases))
        with mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher):
            report = await save_new_files(self.execution, workspace, self.tools, [])
        self.assertEqual(report["saved"], [])
        self.assertEqual(self.tools.deliverables, [])
        self.assertEqual(
            report["skipped"],
            [{"path": path, "reason": "invalid_image"} for path, _ in cases],
        )

    async def test_a_nested_repository_is_saved_as_its_files(self) -> None:
        # "Commit it in a local git repository": the workspace diff shows the
        # new repository as one gitlink entry (mode 160000), never its files.
        patch = (
            "diff --git a/folder-a/counter b/folder-a/counter\n"
            "new file mode 160000\n"
            "index 0000000..1234567\n"
            "--- /dev/null\n"
            "+++ b/folder-a/counter\n"
            "@@ -0,0 +1 @@\n"
            "+Subproject commit 1234567890abcdef1234567890abcdef12345678\n"
        )
        files = {
            "folder-a/counter/count.py": b"print(1)\n",
            "folder-a/counter/README.md": b"# Counter\n",
            "folder-a/counter/.git/HEAD": b"ref: refs/heads/main\n",
            "folder-a/counter/.git/config": b"[core]\n",
        }
        workspace = FakeWorkspace(patch, files)
        with mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher):
            report = await save_new_files(
                self.execution,
                workspace,
                self.tools,
                self.execution.session["base_file_versions"],
            )
        saved = sorted(s["path"] for s in report["saved"])
        self.assertEqual(saved, ["counter/README.md", "counter/count.py"])
        self.assertFalse(any(".git" in str(s) for s in report["skipped"]))

    async def test_a_cloned_repository_is_not_saved(self) -> None:
        # A clone is material, not the user's work: it has a remote.
        patch = (
            "diff --git a/folder-a/lib b/folder-a/lib\n"
            "new file mode 160000\n"
            "--- /dev/null\n+++ b/folder-a/lib\n@@ -0,0 +1 @@\n"
            "+Subproject commit 1234567890abcdef1234567890abcdef12345678\n"
        )
        files = {
            "folder-a/lib/README.md": b"# Library\n",
            "folder-a/lib/core.py": b"print(1)\n",
            "folder-a/lib/.git/config": b'[core]\n[remote "origin"]\n\turl = https://example.org/lib.git\n',
        }
        workspace = FakeWorkspace(patch, files)
        with mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher):
            report = await save_new_files(
                self.execution,
                workspace,
                self.tools,
                self.execution.session["base_file_versions"],
            )
        self.assertEqual(report["saved"], [])

    def test_nested_repository_entries_are_marked(self) -> None:
        patch = (
            "diff --git a/repo b/repo\nnew file mode 160000\n"
            "--- /dev/null\n+++ b/repo\n@@ -0,0 +1 @@\n+Subproject commit abc\n"
        )
        new, _, _ = changed({"changes": listed(patch)})
        self.assertEqual(new, ["repo/"])

    async def test_base_file_new_mode_is_not_saved(self) -> None:
        patch = PATCH + (
            "diff --git a/folder-a/old.py b/folder-a/old.py\n"
            "new file mode 100644\n--- /dev/null\n+++ b/folder-a/old.py\n"
        )
        self.workspace.patch = patch
        with mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher):
            report = await save_new_files(
                self.execution,
                self.workspace,
                self.tools,
                self.execution.session["base_file_versions"],
            )
        names = [c["name"] for c in FakePublisher.instances[0].calls]
        self.assertNotIn("old.py", names)
        self.assertEqual(report["saved"][0]["path"], "new.py")

    async def test_fifty_file_cap(self) -> None:
        files: dict[str, bytes] = {}
        sections = []
        for index in range(60):
            path = f"folder-a/f{index}.py"
            files[path] = b"x = 1\n"
            sections.append(
                f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
                f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+x = 1\n"
            )
        self.workspace.patch = "".join(sections)
        self.workspace.files = files
        with mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher):
            report = await save_new_files(
                self.execution,
                self.workspace,
                self.tools,
                self.execution.session["base_file_versions"],
            )
        self.assertEqual(len(report["saved"]), work_save.MAX_SAVED_FILES)
        self.assertEqual(len(report["not_saved"]), 10)
        self.assertEqual(len(self.tools.deliverables), work_save.MAX_SAVED_FILES)

    async def test_export_error_reports_and_saves_nothing(self) -> None:
        async def failing(
            action: str, args: dict[str, object], timeout: float
        ) -> dict[str, object]:
            return {"error": "export_failed"}

        self.workspace.invoke = failing  # type: ignore[method-assign]
        report = await save_new_files(self.execution, self.workspace, self.tools, [])
        self.assertEqual(report["error"], "export_failed")
        self.assertEqual(report["saved"], [])


class SettingTests(unittest.IsolatedAsyncioTestCase):
    async def test_nothing_runs_when_setting_off(self) -> None:
        workspace = FakeWorkspace(PATCH, {})
        tools = FakeTools()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ATLAS_WORK_SAVE", None)
            self.assertFalse(enabled())
            report = await save_turn_files(
                FakeExecution(), workspace, tools, [], "done"
            )
        self.assertEqual(report["saved"], [])
        self.assertEqual(workspace.invocations, [])

    async def test_a_stopped_turn_saves_the_new_files_it_made(self) -> None:
        # What exists is handed over with the turn's honest status, and a
        # project file it changed goes the same way (test_kept_work.py).
        workspace = FakeWorkspace(PATCH, {})
        with mock.patch.dict(os.environ, {"ATLAS_WORK_SAVE": "1"}):
            self.assertTrue(enabled())
            report = await save_turn_files(
                FakeExecution(), workspace, FakeTools(), [], "failed"
            )
        self.assertEqual(report["modified"], ["folder-a/old.py"])
        self.assertEqual(report["turn_state"], "failed")
        self.assertEqual([name for name, _ in workspace.invocations], ["export"])

    async def test_runs_when_setting_on_and_done(self) -> None:
        files = {"folder-a/new.py": b"x = 1\n"}
        workspace = FakeWorkspace(PATCH, files)
        tools = FakeTools()
        with (
            mock.patch.dict(os.environ, {"ATLAS_WORK_SAVE": "1"}),
            mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher),
        ):
            report = await save_turn_files(
                FakeExecution(),
                workspace,
                tools,
                FakeExecution().session["base_file_versions"],
                "done",
            )
        self.assertEqual([s["path"] for s in report["saved"]], ["new.py"])

    async def test_what_a_tool_installed_never_loses_the_work(self) -> None:
        """One link of a package installed to test a page refused the export."""
        import tempfile
        from pathlib import Path

        from services.orchestrator.code_worker import perform

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            held = make_archive({"folder-a/old.py": b"x = 1\n"})
            baseline = perform(root, "import", dict(archive=held))["baseline"]
            (root / "folder-a/old.py").write_text("x = 2\n")
            (root / "new.py").write_text("y = 1\n")
            for path in ("node_modules/leaf/cli.js", "tools/env/pyvenv.cfg"):
                (root / path).parent.mkdir(parents=True)
                (root / path).write_text("z\n")
            (root / "node_modules/.bin").mkdir()
            (root / "node_modules/.bin/leaf").symlink_to("../leaf/cli.js")
            (root / "tools/env/python").symlink_to("/usr/bin/python3")
            (root / "here").symlink_to("new.py")
            with self.assertRaises(ValueError):
                perform(root, "export", dict(baseline=baseline))

            workspace = FakeWorkspace("", {})
            workspace.metadata_value["baseline"] = baseline
            execution = FakeExecution()
            execution.broker.files = [
                dict(id="f1", folder_id="folder-a", relative_path="old.py", sha256="0")
            ]
            with (
                mock.patch.dict(os.environ, {"ATLAS_WORK_SAVE": "1"}),
                mock.patch.object(
                    workspace, "invoke", lambda *call: ran(perform, root, *call[:2])
                ),
            ):
                found = await work_save.turn_files(
                    execution, workspace, FakeTools(), []
                )
        self.assertEqual([name for _, name, _ in found.new], ["new.py"])
        self.assertEqual(
            [(name, content) for _, name, content in found.changed],
            [("old.py", b"x = 2\n")],
        )


async def ran(call: Any, *given: Any) -> Any:
    return call(*given)


class FakeApprovalBroker:
    """Broker with call() for approvals and public() for files/session/versions."""

    def __init__(self, decisions: list[str], post_status: int = 201) -> None:
        self.org, self.project = "org", "project"
        self.decisions = list(decisions)
        self.post_status = post_status
        self.approval_calls: list[dict[str, object]] = []
        self.posts: list[tuple[str, bytes, dict[str, str]]] = []
        self.file = {
            "id": "f1",
            "folder_id": "folder-a",
            "relative_path": "old.py",
            "version_id": "v1",
            "revision": 9,
        }

    async def call(self, operation: str, data: dict[str, object]) -> dict[str, object]:
        assert operation == "approvals"
        self.approval_calls.append(data)
        return {
            "id": "ap-" + str(max(1, len(self.approval_calls))),
            "action_digest": "d",
        }

    async def public(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object]]:
        if path == "files/f1":
            return 200, dict(self.file)
        if path == "files?limit=100":
            return 200, {"items": [dict(self.file)], "next_cursor": None}
        if path == "folders":
            return 200, {
                "items": [{"id": "folder-a", "parent_id": None, "revision": 1}]
            }
        if path == "":
            return 200, {"deliverables_folder_id": "folder-a"}
        if path.startswith("work-sessions/"):
            decision = self.decisions.pop(0) if self.decisions else "pending"
            return 200, {
                "pending_approvals": [
                    {
                        "id": "ap-" + str(len(self.approval_calls)),
                        "decision": decision,
                    }
                ]
            }
        if path.startswith("approvals/"):
            return 200, {"accepted": True}
        if method == "POST" and path == "files/f1/versions":
            self.posts.append((path, body, dict(headers or {})))
            if self.post_status == 201:
                return 201, {"id": "v2", "file_id": "f1"}
            return self.post_status, {"error": "revision_conflict"}
        raise AssertionError(path)


class FakeApprovalExecution:
    def __init__(self, broker: FakeApprovalBroker) -> None:
        self.broker = broker
        self.session = {
            "id": "s1",
            "base_file_versions": [{"file_id": "f1", "version_id": "v1"}],
            "lease": {"holder_member_id": "member-1", "generation": 1},
        }

    def fence(self) -> dict[str, object]:
        return {"session_id": "s1", "request_id": "r1", "generation": 1}

    async def check(self) -> None:
        return None


class FakeEmitTools:
    # Behind the chat: the approval is given on the person's behalf, and the
    # save posts the version itself.
    approvals_unattended = True

    def __init__(self) -> None:
        self.deliverables: list[dict[str, object]] = []
        self.events: list[tuple[str, dict[str, object]]] = []

    async def emit(self, kind: str, **data: object) -> None:
        self.events.append((kind, data))


class SaveModifiedFilesTests(unittest.IsolatedAsyncioTestCase):
    def report(self) -> dict[str, Any]:
        return {
            "saved": [],
            "skipped": [],
            "not_saved": [],
            "modified": ["folder-a/old.py"],
        }

    async def test_approved_posts_version_with_if_match_and_approval_id(self) -> None:
        broker = FakeApprovalBroker(["allowed"])
        tools = FakeEmitTools()
        report = self.report()
        with mock.patch(
            "services.orchestrator.code_tools.asyncio.sleep", new=mock.AsyncMock()
        ):
            await save_modified_files(
                FakeApprovalExecution(broker),
                tools,
                report,
                {"folder-a/old.py": b"new\n"},
            )
        self.assertEqual(len(broker.approval_calls), 1)
        call = broker.approval_calls[0]
        self.assertEqual(call["action_kind"], "overwrite")
        self.assertEqual(call["maximum_bytes"], 4)
        self.assertEqual(call["approver_member_id"], "member-1")
        self.assertEqual(call["destination"], {"kind": "server", "ref": "project"})
        self.assertEqual(
            call["effects"],
            {
                "file_id": "f1",
                "folder_id": "folder-a",
                "path": "old.py",
                "base_version": "v1",
                "revision": 9,
                "sha256": __import__("hashlib").sha256(b"new\n").hexdigest(),
                "size_bytes": 4,
            },
        )
        self.assertEqual(len(broker.posts), 1)
        _, body, headers = broker.posts[0]
        self.assertEqual(headers["If-Match"], '"9"')
        self.assertEqual(headers["Idempotency-Key"], "work-save-ap-1")
        self.assertIn(b'name="base_version"', body)
        self.assertIn(b"v1", body)
        self.assertIn(b'name="approval_id"', body)
        self.assertIn(b"ap-1", body)
        self.assertIn(b"new\n", body)
        self.assertEqual(report["saved_modified"][0]["file_version_id"], "v2")
        # A new version is reported on its own, not as a publication receipt.
        self.assertEqual(len(tools.deliverables), 0)
        kinds = [kind for kind, _ in tools.events]
        self.assertEqual(kinds, ["approval", "approval"])
        self.assertEqual(tools.events[0][1]["status"], "running")
        self.assertEqual(tools.events[1][1]["status"], "completed")

    async def test_same_bytes_already_in_the_project_keep_their_link(self) -> None:
        from services.orchestrator.work_save import project_file_lines

        broker = FakeApprovalBroker(["allowed"])
        broker.file["sha256"] = __import__("hashlib").sha256(b"same\n").hexdigest()
        tools = FakeEmitTools()
        report = self.report()
        await save_modified_files(
            FakeApprovalExecution(broker), tools, report, {"folder-a/old.py": b"same\n"}
        )
        # Nothing to overwrite: no approval and no new version, but a link.
        self.assertEqual(broker.approval_calls, [])
        self.assertEqual(broker.posts, [])
        self.assertNotIn("saved_modified", report)
        self.assertEqual(
            report["unchanged"],
            [{"path": "old.py", "file_id": "f1", "file_version_id": "v1"}],
        )
        lines = project_file_lines(report, "org", "project", "fr")
        self.assertIn("Fichier du projet (déjà à jour) : [old.py]", lines)
        self.assertIn(
            "(/api/atlas/orgs/org/projects/project/files/f1/content?version=v1)", lines
        )
        report["saved_modified"] = [
            {"path": "b.py", "file_id": "f2", "file_version_id": "v7"}
        ]
        english = project_file_lines(report, "org", "project", "en")
        self.assertLess(
            english.index("Project file updated: [b.py]"),
            english.index("Project file (already up to date): [old.py]"),
        )

    async def test_denied_and_expired_do_not_post(self) -> None:
        for decision in ("denied", "expired"):
            with self.subTest(decision=decision):
                broker = FakeApprovalBroker([decision])
                tools = FakeEmitTools()
                report = self.report()
                with mock.patch(
                    "services.orchestrator.code_tools.asyncio.sleep",
                    new=mock.AsyncMock(),
                ):
                    await save_modified_files(
                        FakeApprovalExecution(broker),
                        tools,
                        report,
                        {"folder-a/old.py": b"new\n"},
                    )
                self.assertEqual(broker.posts, [])
                self.assertNotIn("saved_modified", report)
                self.assertEqual(report["not_saved"][0]["reason"], decision)

    async def test_post_error_is_reported_not_raised(self) -> None:
        broker = FakeApprovalBroker(["allowed"], post_status=409)
        tools = FakeEmitTools()
        report = self.report()
        with mock.patch(
            "services.orchestrator.code_tools.asyncio.sleep", new=mock.AsyncMock()
        ):
            await save_modified_files(
                FakeApprovalExecution(broker),
                tools,
                report,
                {"folder-a/old.py": b"new\n"},
            )
        self.assertEqual(len(broker.posts), 1)
        self.assertNotIn("saved_modified", report)
        self.assertTrue(report["not_saved"][0]["reason"].startswith("post_failed"))

    async def test_non_allowed_type_is_skipped_without_approval(self) -> None:
        broker = FakeApprovalBroker(["allowed"])
        tools = FakeEmitTools()
        report = self.report()
        execution = FakeApprovalExecution(broker)
        base_versions = execution.session["base_file_versions"]
        assert isinstance(base_versions, list)
        base_entry = base_versions[0]
        assert isinstance(base_entry, dict)
        base_entry["relative_path"] = "old.png"
        broker.file["relative_path"] = "old.png"
        report["modified"] = ["folder-a/old.png"]
        await save_modified_files(
            execution, tools, report, {"folder-a/old.png": b"\x89PNG"}
        )
        self.assertEqual(broker.approval_calls, [])
        self.assertEqual(report["not_saved"][0]["reason"], "type")

    async def test_a_picture_of_the_project_drawn_again_is_its_next_version(
        self,
    ) -> None:
        broker = FakeApprovalBroker(["allowed"])
        execution = FakeApprovalExecution(broker)
        entry: Any = execution.session["base_file_versions"]
        entry[0]["relative_path"] = broker.file["relative_path"] = "old.png"
        report = self.report()
        report["modified"] = ["folder-a/old.png"]
        content = image_bytes("PNG", (10, 40, 90))
        await save_modified_files(
            execution, FakeEmitTools(), report, {"folder-a/old.png": content}
        )
        self.assertEqual(len(broker.approval_calls), 1)
        self.assertEqual(
            [entry["path"] for entry in report["saved_modified"]], ["old.png"]
        )

    async def test_wait_helper_serves_request_approval(self) -> None:
        broker = FakeApprovalBroker(["allowed"])
        broker.approval_calls.append({})
        tools = FakeEmitTools()
        decision = await wait_for_approval(
            FakeApprovalExecution(broker), tools, {"id": "ap-1"}, 120
        )
        self.assertEqual(decision, "allowed")
        self.assertEqual([kind for kind, _ in tools.events], ["approval", "approval"])


class ArchiveTests(unittest.TestCase):
    def test_archive_files_reads_exact_bytes(self) -> None:
        raw = base64.b64decode(make_archive({"a/b.py": b"print(1)\n"}))
        self.assertEqual(archive_files(raw), {"a/b.py": b"print(1)\n"})


if __name__ == "__main__":
    unittest.main()


class FreshRevisionAndRefusalTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_file_uses_the_current_folder_revision_and_refusals_are_skipped(
        self,
    ) -> None:
        import base64 as b64
        import io as bio
        import tarfile as btar
        from unittest import mock as m

        from services.orchestrator import work_save
        from services.retrieval.project_identity import ProjectError

        folder = "f" * 8 + "-0000-0000-0000-" + "0" * 12
        patch = "".join(
            f"diff --git a/{folder}/{name} b/{folder}/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{folder}/{name}\n@@ -0,0 +1 @@\n+x\n"
            for name in ("a.py", "b.py", "c.py")
        )
        raw = bio.BytesIO()
        with btar.open(fileobj=raw, mode="w:gz") as archive:
            for name in ("a.py", "b.py", "c.py"):
                data = b"print(1)\n"
                info = btar.TarInfo(f"{folder}/{name}")
                info.size = len(data)
                archive.addfile(info, bio.BytesIO(data))
        revision = {"value": 3}

        class Broker:
            async def public(self, method: str, path: str) -> Any:
                return 200, {"items": [{"id": folder, "revision": revision["value"]}]}

        class Execution:
            broker = Broker()
            session: dict[str, Any] = {"base_file_versions": []}

        class Workspace:
            def metadata(self) -> dict[str, Any]:
                return {"baseline": "a" * 40}

            async def invoke(
                self, action: str, args: Any, timeout: float
            ) -> dict[str, Any]:
                return {
                    "changes": listed(patch),
                    "archive": b64.b64encode(raw.getvalue()).decode(),
                }

        class Tools:
            deliverables: list[Any] = []

        seen: list[int] = []

        async def publish(
            self: Any,
            document: Any,
            name: str,
            strategy: str,
            sources: Any,
            parent: int,
            key: str,
            timeout: float,
        ) -> dict[str, Any]:
            seen.append(parent)
            if name == "b.py":
                raise ProjectError(422, "invalid_request")
            revision["value"] += 1
            return {"file_version_id": name}

        with (
            m.patch.dict(os.environ, {"ATLAS_WORK_SAVE": "1"}),
            m.patch(
                "services.orchestrator.terminal_client.ProjectPublisher.publish",
                publish,
            ),
        ):
            report = await work_save.save_new_files(
                Execution(), Workspace(), Tools(), []
            )
        self.assertEqual(seen, [3, 4, 4])
        self.assertEqual([s["path"] for s in report["saved"]], ["a.py", "c.py"])
        self.assertTrue(report["skipped"][0]["reason"].startswith("refused"))


class ExistingPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_file_already_in_project_is_a_modification(self) -> None:
        files = {"folder-a/new.py": b"x = 2\n"}
        workspace = FakeWorkspace(PATCH, files)
        execution = FakeExecution()
        execution.broker.files = [
            {"id": "f9", "folder_id": "folder-a", "relative_path": "new.py"}
        ]
        tools = FakeTools()
        with (
            mock.patch.dict(os.environ, {"ATLAS_WORK_SAVE": "1"}),
            mock.patch.object(terminal_client, "ProjectPublisher", FakePublisher),
        ):
            report = await work_save.save_new_files(
                execution, workspace, tools, execution.session["base_file_versions"]
            )
        self.assertNotIn("new.py", [s["path"] for s in report["saved"]])
        self.assertIn("folder-a/new.py", report["modified"])


class PlaceTests(unittest.TestCase):
    def test_root_files_go_to_the_top_folder(self) -> None:
        from services.orchestrator.work_save import place, root_folder

        folders: list[dict[str, Any]] = [
            {"id": "sub", "parent_id": "top"},
            {"id": "top", "parent_id": None},
        ]
        self.assertEqual(root_folder(folders), "top")
        self.assertEqual(place("stats.py", {"top", "sub"}, "top"), ("top", "stats.py"))
        self.assertEqual(
            place("pkg/mod.py", {"top", "sub"}, "top"), ("top", "pkg/mod.py")
        )
        self.assertEqual(place("sub/a.py", {"top", "sub"}, "top"), ("sub", "a.py"))
        self.assertIsNone(place("stats.py", set(), None))
