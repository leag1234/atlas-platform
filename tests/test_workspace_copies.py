"""A Work turn writes over a project file only what it changed itself
(workspace_copies.py), over several turns of one session: the real snapshot,
the real workspace worker and carry on a directory, the real delivery and the
real save of the turn's files, on an invented project."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from typing import Any
from unittest import mock
from uuid import uuid4

from services.orchestrator import (
    code_mode,
    code_tools,
    code_worker,
    examiner_govern,
    examiner_turn,
    kept_work,
    waiting_changes,
    work_save,
    workspace_copies,
)
from services.orchestrator import project_document_tools as documents
from services.orchestrator.code_workspace import WRITE_BYTES_SCRIPT, Workspace
from services.orchestrator.terminal_client import ProjectPublisher, VerifiedDocument
import proposals_double

ORG, PROJECT, SESSION, SPACE, FOLDER = (str(uuid4()) for _ in range(5))
TABLE = "boats.csv"
FOUR = b"boat,berth\nHeron,1\nOtter,2\nTern,3\nVole,4\n"
FIVE = FOUR + b"Wren,5\n"
SIX = FIVE + b"Yak,6\n"


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class Project:
    """The project side: files, their versions, and the approvals asked."""

    org, project = ORG, PROJECT

    def __init__(self) -> None:
        self.files: dict[str, list[bytes]] = {}
        self.approvals: list[dict[str, Any]] = []
        self.proposals = proposals_double.Proposals(
            lambda: self.answer, self.accepted, ""
        )
        self.answer = "allowed"
        self.versions_status = 200

    def accepted(self, name: str, content: bytes) -> dict[str, Any]:
        """The store writes what the person accepted, with its deliverable."""
        return {
            "id": "id-" + name,
            "relative_path": name,
            "file_version_id": self.write(name, content),
            "sha256": digest(content),
        }

    def write(self, name: str, content: bytes) -> str:
        """A new version, whoever writes it; returns its identifier."""
        self.files.setdefault(name, []).append(content)
        return f"{name}@{len(self.files[name])}"

    def file(self, name: str) -> dict[str, Any]:
        content = self.files[name][-1]
        return dict(
            id="id-" + name,
            folder_id=FOLDER,
            relative_path=name,
            version_id=f"{name}@{len(self.files[name])}",
            revision=len(self.files[name]),
            sha256=digest(content),
            size_bytes=len(content),
        )

    async def proposed(self, identifier: str, limit: int) -> bytes:
        return self.proposals.content(identifier)

    async def public(
        self, method: str, tail: str, body: bytes = b"", **more: Any
    ) -> tuple[int, dict[str, Any]]:
        if tail == "":
            return 200, {"deliverables_folder_id": FOLDER}
        if tail == "folders":
            return 200, {"items": [{"id": FOLDER, "parent_id": None, "revision": 1}]}
        if tail.startswith("files?"):
            return 200, {"items": [self.file(name) for name in self.files]}
        if tail == "approvals" or tail.startswith("approvals/"):
            if tail.endswith("/decision"):
                return 200, {}
            return self.proposals.public(tail)
        if tail.startswith("files/"):
            name = tail.split("/")[1].removeprefix("id-")
            if not tail.endswith("/versions"):
                return 200, self.file(name)
            if method == "GET":
                held = [{"sha256": digest(content)} for content in self.files[name]]
                return self.versions_status, {"items": held}
            content = body.split(b"application/octet-stream\r\n\r\n", 1)[1]
            return 201, {"id": self.write(name, content.rsplit(b"\r\n--", 1)[0])}
        raise AssertionError(tail)

    async def call(self, operation: str, data: Any) -> dict[str, Any]:
        if operation == "propose":
            known = len(self.proposals.items)
            name = str(data["effects"]["path"])
            given = self.proposals.propose(data, digest(self.files[name][-1]))
            if len(self.proposals.items) > known:
                self.approvals.append(dict(data["effects"]))
            return given
        if operation == "approvals":
            self.approvals.append(dict(data["effects"]))
            return {"id": f"a{len(self.approvals)}", "action_digest": "d"}
        return {"cleanup_required": False}

    async def content(self, file_id: str, version_id: str, limit: int) -> bytes:
        name, _, number = version_id.rpartition("@")
        return self.files[name][int(number) - 1]


class SessionCase(unittest.IsolatedAsyncioTestCase):
    chat = False

    def setUp(self) -> None:
        made = tempfile.TemporaryDirectory()
        self.addCleanup(made.cleanup)
        self.root = Path(made.name) / "volume"
        self.project = Project()
        self.generation = 0
        self.base: list[dict[str, Any]] = []
        self.answers: list[str] = []
        self.read_start = True
        root = self.root

        async def docker(
            workspace: Any, mount: list[str], source: str, payload: bytes, *_: Any
        ) -> bytes:
            """The container: the worker on the session's directory, a script
            of the harness on the whole volume."""
            if any("volume-subpath" in part for part in mount):
                space = root / workspace.key
                if source != WRITE_BYTES_SCRIPT:
                    asked = json.loads(payload)
                    try:
                        done = code_worker.perform(
                            space, asked["action"], asked["args"]
                        )
                    except (ValueError, OSError) as error:
                        done = {"error": str(error)}
                    return json.dumps(done).encode()
                source = source.replace("'/workspace'", repr(str(space)))
            source = source.replace("'/workspace/", f"'{root}/")
            source = source.replace("os.chown(", "(lambda *a, **k: None)(")
            ran = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", source],
                input=payload,
                capture_output=True,
                check=True,
            )
            if not self.read_start and "carry=" in source:
                return b"not read"
            return ran.stdout

        async def publish(
            publisher: Any, document: Any, name: str, *rest: Any, **named: Any
        ) -> dict[str, Any]:
            return {
                "id": "id-" + name,
                "file_version_id": self.project.write(name, document.content),
                "sha256": document.sha256,
            }

        async def answered(*_: Any) -> str:
            return self.project.answer

        state = str(Path(made.name) / "state")
        for patched in (
            mock.patch.dict(
                os.environ,
                {
                    "ATLAS_CODE_STATE_DIR": state,
                    "ATLAS_WORK_SAVE": "1",
                    "ATLAS_WORK_CARRY": "1",
                    "ATLAS_WORK_EGRESS": "0",
                    "ATLAS_USE_GATE": "0",
                },
            ),
            mock.patch.object(Workspace, "_docker", docker),
            mock.patch.object(Workspace, "available", return_value=True),
            mock.patch.object(ProjectPublisher, "publish", publish),
            mock.patch.object(code_tools, "wait_for_approval", answered),
            mock.patch.object(waiting_changes, "LOOK_SECONDS", 0.0),
        ):
            patched.start()
            self.addCleanup(patched.stop)

    @contextlib.asynccontextmanager
    async def turn(self) -> Any:
        """One turn of the session: its workspace starts from the base files
        and what the earlier turns left, and is kept when the turn ends."""
        self.generation += 1
        self.project.proposals.over()
        limits = dict(
            expanded_bytes=10**8,
            archive_entries=1000,
            text_tool_bytes=10**6,
            command_output_bytes=10**4,
        )
        session = dict(
            id=SESSION,
            workspace_id=SPACE,
            lease=dict(generation=self.generation, holder_member_id="member"),
            effective_limits=limits,
            base_file_versions=self.base,
        )
        self.execution = code_mode.WorkExecution(self.project, session, str(uuid4()))
        self.workspace = self.execution.workspace()
        (self.root / self.workspace.key).mkdir(parents=True)
        self.tools = SimpleNamespace(
            workspace=self.workspace,
            execution=self.execution,
            deliverables=[],
            not_published=[],
            not_published_why={},
            emit=mock.AsyncMock(),
            proposed=[],
            approvals_unattended=self.chat,
            numbered_copies=self.chat,
            revises_delivered=self.chat,
            earlier_answers=self.answers,
            request_text="",
        )
        await self.execution.snapshot(self.workspace)
        await kept_work.begin(self.execution, self.workspace, self.tools)
        await workspace_copies.refresh(self.execution, self.workspace, self.tools)
        self.report: dict[str, Any] = {}
        yield
        self.report = await work_save.save_turn_files(
            self.execution, self.workspace, self.tools, self.base, "done"
        )
        await self.workspace._docker([], self.workspace.carry_script(None), b"", 30)
        await self.workspace._docker(
            [],
            f"import shutil; shutil.rmtree('/workspace/{self.workspace.key}')",
            b"",
            30,
        )

    async def write(self, path: str, content: bytes) -> None:
        """What write_file or a command of the turn does."""
        arguments = {"path": path, "content": content.decode()}
        done = await self.workspace.invoke("write_file", arguments, 30)
        self.assertNotIn("error", done)

    def copy(self, path: str) -> bytes:
        return (self.root / self.workspace.key / path).read_bytes()

    async def publish(self, name: str, content: bytes) -> Any:
        """publish_document with the whole new content of a file."""
        document = VerifiedDocument(content, content, digest(content))
        existing = await work_save.project_file_paths(self.execution, FOLDER)
        folder = {"id": FOLDER, "revision": 1}
        path = PurePosixPath(name)
        delivery = await documents.deliver(
            self.tools,
            document,
            path,
            folder,
            existing,
            "regenerated",
            [],
            time.monotonic() + 60,
        )
        if isinstance(delivery, dict):
            return delivery
        receipt, _, revised = delivery
        documents.record_delivery(self.tools, receipt, path, revised)
        return receipt

    async def first_turn(self, content: bytes = FOUR) -> None:
        """A turn writes the file in its workspace; the project receives it."""
        async with self.turn():
            await self.write(TABLE, content)
        self.assertEqual(self.project.files, {TABLE: [content]})
        self.assertEqual(self.project.approvals, [])
        link = f"[{TABLE}](/api/atlas/orgs/{ORG}/projects/{PROJECT}/files/x/content)"
        self.answers.append("Here is the table: " + link)

    def reasons(self) -> dict[str, str]:
        return {item["path"]: item["reason"] for item in self.report["skipped"]}


class ProjectTurnTests(SessionCase):
    @contextlib.contextmanager
    def governed(self) -> Any:
        """The examiner governs the turn: a new version is held, then asked
        for when the work is over (examiner_govern.Governed)."""
        governed = SimpleNamespace(
            rules=True,
            applying=False,
            proposals={},
            documents={},
            open_checks=lambda *_: [],
        )
        governed.propose = lambda *given: examiner_govern.Governed.propose(
            governed,  # type: ignore[arg-type]
            *given,
        )
        token = examiner_turn.governing.set(governed)
        try:
            yield governed
        finally:
            examiner_turn.governing.reset(token)

    async def ask_held(self, governed: Any) -> None:
        for proposal in governed.proposals.values():
            await examiner_govern.Governed._ask_and_publish(
                governed, self.tools, proposal, 60
            )

    async def test_a_version_published_over_an_old_copy_stays(self) -> None:
        await self.first_turn()
        with self.governed() as governed:
            async with self.turn():
                self.assertEqual(self.copy(TABLE), FOUR)
                held = await self.publish(TABLE, FIVE)
                self.assertEqual(held["proposed"], {"path": TABLE})
                self.assertEqual(self.project.files[TABLE], [FOUR])
                await self.ask_held(governed)
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])
        (approval,) = self.project.approvals
        self.assertEqual(approval["sha256"], digest(FIVE))
        # The answer links that version, and no other.
        (receipt,) = self.report["receipts"]
        self.assertEqual(receipt["file_version_id"], TABLE + "@2")
        self.assertEqual(
            work_save.project_file_lines(self.report, ORG, PROJECT, "en"), ""
        )
        # The next turn starts from it, and leaves it.
        async with self.turn():
            self.assertEqual(self.copy(TABLE), FIVE)
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])
        self.assertEqual(len(self.project.approvals), 1)

    async def test_the_same_when_the_approval_is_asked_at_once(self) -> None:
        await self.first_turn()
        async with self.turn():
            await self.publish(TABLE, FIVE)
            self.assertEqual(self.copy(TABLE), FIVE)
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])
        self.assertEqual(len(self.project.approvals), 1)

    async def test_a_publication_makes_no_copy_where_there_was_none(self) -> None:
        self.project.write(TABLE, FOUR)
        async with self.turn():
            await self.publish(TABLE, FIVE)
            self.assertFalse((self.root / self.workspace.key / TABLE).exists())
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])

    async def test_a_file_a_command_changed_is_saved_with_approval(self) -> None:
        for name in ("notes.md", "tool.py"):
            with self.subTest(name=name):
                self.setUp()
                async with self.turn():
                    await self.write(name, b"# one\n")
                async with self.turn():
                    await self.write(name, b"# two\n")
                self.assertEqual(self.project.files[name], [b"# one\n", b"# two\n"])
                (approval,) = self.project.approvals
                self.assertEqual(approval["sha256"], digest(b"# two\n"))
                (saved,) = self.report["saved_modified"]
                self.assertEqual(saved["file_version_id"], name + "@2")

    async def test_a_changed_base_file_is_saved_with_approval(self) -> None:
        self.project.write(TABLE, FOUR)
        self.base = [dict(file_id="id-" + TABLE, version_id=TABLE + "@1")]
        async with self.turn():
            await self.write(FOLDER + "/" + TABLE, FIVE)
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])
        self.assertEqual(len(self.project.approvals), 1)

    async def test_an_old_copy_the_turn_does_not_touch_is_not_written(self) -> None:
        """A copy whose bytes the project never held, because the person
        declined them, gives its place back to the project's version: it is
        kept aside, and not asked for again."""
        await self.first_turn()
        self.project.answer = "denied"
        async with self.turn():
            await self.write(TABLE, SIX)
        self.assertEqual(self.report["not_saved"][0]["reason"], "denied")
        self.project.answer = "allowed"
        self.project.write(TABLE, FIVE)
        async with self.turn():
            self.assertEqual(self.copy(TABLE), FIVE)
            (kept,) = kept_work.context(self.tools)["kept_work"]["files"]
            self.assertEqual(kept["state"], kept_work.ASIDE["denied"])
            self.assertEqual(self.copy(kept["path"]), SIX)
        self.assertNotIn("saved_modified", self.report)
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])
        self.assertEqual(len(self.project.approvals), 1)

    async def test_a_file_someone_else_changed_is_not_put_back(self) -> None:
        await self.first_turn()
        self.project.write(TABLE, FIVE)
        async with self.turn():
            # The turn reads the current file, and changes that one.
            self.assertEqual(self.copy(TABLE), FIVE)
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])
        self.assertEqual(self.project.approvals, [])
        async with self.turn():
            await self.write(TABLE, self.copy(TABLE) + b"Yak,6\n")
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE, SIX])

    async def test_nor_when_it_changed_while_the_turn_ran(self) -> None:
        await self.first_turn()
        async with self.turn():
            self.project.write(TABLE, FIVE)
        self.assertEqual(self.reasons(), {TABLE: "not_changed_by_turn"})
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])

    async def test_a_base_file_under_an_old_copy_is_not_put_back(self) -> None:
        """The carry of the earlier turn is restored over the base file."""
        name = FOLDER + "/" + TABLE
        self.project.write(TABLE, FOUR)
        self.base = [dict(file_id="id-" + TABLE, version_id=TABLE + "@1")]
        async with self.turn():
            pass
        self.project.write(TABLE, FIVE)
        self.base = [dict(file_id="id-" + TABLE, version_id=TABLE + "@2")]
        async with self.turn():
            self.assertEqual(self.copy(name), FIVE)
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])
        self.assertEqual(self.project.approvals, [])

    async def test_the_last_content_written_wins_with_one_approval(self) -> None:
        await self.first_turn()
        with self.governed() as governed:
            async with self.turn():
                await self.publish(TABLE, FIVE)
                # The turn goes on from the version it proposed.
                self.assertEqual(self.copy(TABLE), FIVE)
                await self.write(TABLE, SIX)
                await self.ask_held(governed)
        self.assertEqual(self.project.files[TABLE], [FOUR, SIX])
        (approval,) = self.project.approvals
        self.assertEqual(approval["sha256"], digest(SIX))

    async def test_going_back_to_an_earlier_proposal_is_a_change(self) -> None:
        """Only the bytes placed last are the publication's own."""
        await self.first_turn()
        with self.governed() as governed:
            async with self.turn():
                await self.publish(TABLE, FIVE)
                await self.publish(TABLE, SIX)
                await self.write(TABLE, FIVE)
                await self.ask_held(governed)
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])
        self.assertEqual(len(self.project.approvals), 1)

    async def test_a_publication_after_a_workspace_change_wins(self) -> None:
        await self.first_turn()
        with self.governed() as governed:
            async with self.turn():
                await self.write(TABLE, SIX)
                await self.publish(TABLE, FIVE)
                await self.ask_held(governed)
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])
        self.assertEqual(len(self.project.approvals), 1)

    async def test_a_declined_version_is_asked_once(self) -> None:
        await self.first_turn()
        self.project.answer = "denied"
        with self.governed() as governed:
            async with self.turn():
                await self.publish(TABLE, FIVE)
                await self.ask_held(governed)
        self.assertEqual(self.project.files[TABLE], [FOUR])
        self.assertEqual(len(self.project.approvals), 1)
        self.assertEqual(self.tools.not_published, [TABLE])

    async def test_a_change_after_a_proposed_version_takes_its_place(self) -> None:
        for answer, states, versions in (
            # Accepted while the turn went on: the next change is asked too.
            ("allowed", ["allowed", "allowed"], [FOUR, FIVE, SIX]),
            ("waiting", ["replaced", "waiting"], [FOUR]),
        ):
            with self.subTest(answer=answer):
                self.setUp()
                await self.first_turn()
                self.project.answer = answer
                async with self.turn():
                    await self.publish(TABLE, FIVE)
                    await self.write(TABLE, SIX)
                self.assertEqual(self.project.files[TABLE], versions)
                self.assertEqual(
                    [item["state"] for item in self.project.proposals.items], states
                )

    async def test_without_the_start_no_earlier_version_is_written(self) -> None:
        await self.first_turn()
        self.read_start = False
        self.project.write(TABLE, FIVE)
        async with self.turn():
            self.assertIsNone(workspace_copies.start_state(self.workspace))
        self.assertEqual(self.reasons(), {TABLE: "earlier_version"})
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])
        self.assertEqual(self.project.approvals, [])
        # A real change is still saved; it is said when nothing can tell.
        async with self.turn():
            await self.write(TABLE, SIX)
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE, SIX])
        self.project.write(TABLE, FIVE)
        self.project.versions_status = 503
        async with self.turn():
            pass
        self.assertEqual(
            self.report["not_saved"],
            [{"path": TABLE, "reason": "versions_unavailable"}],
        )
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE, SIX, FIVE])

    async def test_a_copy_that_cannot_be_written_never_replaces_it(self) -> None:
        """Neither the publication nor its receipt is lost to the copy."""
        await self.first_turn()
        async with self.turn():
            await self.write(TABLE, SIX)
            with mock.patch.object(
                Workspace, "invoke", mock.AsyncMock(side_effect=RuntimeError)
            ):
                receipt = await self.publish(TABLE, FIVE)
        self.assertEqual(receipt["proposed"], {"path": TABLE})
        self.assertEqual(self.reasons(), {TABLE: "published_version_stands"})
        self.assertEqual(self.project.files[TABLE], [FOUR, FIVE])

    async def test_the_same_bytes_written_again_keep_their_link(self) -> None:
        await self.first_turn()
        async with self.turn():
            await self.write(TABLE, FOUR)
        self.assertEqual([entry["path"] for entry in self.report["unchanged"]], [TABLE])
        self.assertEqual(self.project.approvals, [])

    async def test_what_the_examiner_reads_is_what_the_turn_changed(self) -> None:
        await self.first_turn()
        async with self.turn():
            self.project.write(TABLE, FIVE)
            await self.write("list.md", b"# Berths\n")
            changed, new = await work_save.workspace_files(
                self.execution, self.workspace, self.tools, self.base
            )
            self.assertEqual((changed, [name for _, name, _ in new]), ([], ["list.md"]))


class ChatTurnTests(SessionCase):
    """Behind the chat, where an overwrite is approved automatically."""

    chat = True

    async def test_a_published_version_is_not_put_back(self) -> None:
        await self.first_turn()
        async with self.turn():
            await self.publish(TABLE, FIVE)
            self.assertEqual(self.copy(TABLE), FIVE)
        async with self.turn():
            pass
        self.assertEqual(self.project.files, {TABLE: [FOUR, FIVE]})

    async def test_a_file_changed_elsewhere_is_not_put_back(self) -> None:
        await self.first_turn()
        self.project.write(TABLE, FIVE)
        async with self.turn():
            self.assertEqual(self.copy(TABLE), FIVE)
            self.project.write(TABLE, SIX)
        self.assertEqual(self.project.files, {TABLE: [FOUR, FIVE, SIX]})
        self.assertEqual(self.reasons(), {TABLE: "not_changed_by_turn"})

    async def test_a_changed_file_is_updated_in_place(self) -> None:
        await self.first_turn()
        async with self.turn():
            await self.write(TABLE, FIVE)
        self.assertEqual(self.project.files, {TABLE: [FOUR, FIVE]})

    async def test_the_turns_name_stands_for_a_numbered_copy(self) -> None:
        """The name is another conversation's: this one's file is its numbered
        copy, and the workspace copy keeps the name the turn uses."""
        self.project.write(TABLE, SIX)
        numbered = "boats (2).csv"
        async with self.turn():
            await self.write(TABLE, FOUR)
        self.assertEqual(self.project.files, {TABLE: [SIX], numbered: [FOUR]})
        link = f"/api/atlas/orgs/{ORG}/projects/{PROJECT}/files/x/content"
        self.answers.append(f"The table: [{numbered}]({link})")
        async with self.turn():
            await self.publish(TABLE, FIVE)
            self.assertEqual(self.copy(TABLE), FIVE)
        self.assertEqual(self.project.files, {TABLE: [SIX], numbered: [FOUR, FIVE]})


class WorkerTests(unittest.TestCase):
    def test_only_files_that_exist_inside_the_workspace_are_updated(self) -> None:
        with tempfile.TemporaryDirectory() as made:
            root = Path(made)
            (root / "a.txt").write_bytes(b"old")
            (root / "a.txt").chmod(0o755)
            (root / "link.txt").symlink_to(root / "a.txt")
            given = {"paths": ["a.txt", "b/a.txt"], "content": "bmV3"}
            done = code_worker.perform(root, "update_copies", given)
            self.assertEqual(done, {"updated": ["a.txt"]})
            self.assertEqual((root / "a.txt").read_bytes(), b"new")
            self.assertEqual((root / "a.txt").stat().st_mode & 0o777, 0o755)
            read = code_worker.perform(root, "read_copies", given)
            self.assertEqual(list(read["copies"]), ["a.txt"])
            for path in ("link.txt", "../a.txt", ".git/config"):
                with self.assertRaises(ValueError):
                    code_worker.perform(
                        root, "update_copies", {"paths": [path], "content": ""}
                    )


if __name__ == "__main__":
    unittest.main()
