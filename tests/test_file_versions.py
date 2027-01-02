"""The earlier versions of the files a conversation delivered (file_versions.py,
project_versions.py): listed for the turn, read and compared with the existing
tools, put back exactly, and read by the examiner. Real store, real routes and
the real worker, on invented files."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from services.orchestrator import (
    examiner,
    examiner_govern,
    examiner_turn,
    file_results,
    file_versions,
    kept_work,
    waiting_changes,
)
from services.orchestrator import project_document_tools as documents
from services.orchestrator.examiner import Check, Delivered, Exam
from services.orchestrator.work_tool_selection import WorkToolSelection
from services.retrieval.project_files import ProjectFiles
from services.retrieval.project_scoped_api import store

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_examiner import FakeInstruments, FakeModel, verdicts
from test_project_deliverables import ProjectDeliverableTests
from test_workspace_copies import FIVE, FOUR, SIX, TABLE
import test_workspace_copies as sessions
import own_tests
from test_project_files import indexing_outcome


def budget(fuel: int) -> str:
    return (
        "# Boat budget\n\n## Costs\n\n| Item | Amount |\n| --- | --- |\n"
        f"| Mooring | 900 |\n| Fuel | {fuel} |\n| Total | =SUM(B2:B3) |\n"
    )


class FileVersionsTests(ProjectDeliverableTests):
    def setUp(self) -> None:
        super().setUp()
        # A lease reserves its workspace: room for one beside the files.
        self.policy["quotas"]["per_turn"]["expanded_bytes"] = 1 << 20
        self.policy["quotas"]["temporary_bytes"] = 1 << 22
        self.publication_setup()
        made = tempfile.TemporaryDirectory()
        self.addCleanup(made.cleanup)
        self.space = Path(made.name)
        env = patch.dict(
            os.environ,
            {
                "ATLAS_RETRIEVAL_URL": self.retrieval_url,
                "ATLAS_PROJECT_IDENTITY_SECRET": os.urandom(32).hex(),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.cards: list[dict[str, Any]] = []
        self.allow = True
        self.first = self.talk()

    # ---- the conversations and their turns ---------------------------------------

    def talk(self) -> dict[str, str]:
        """A conversation with its Work session."""
        made = self.request(
            "POST",
            self.project_path() + "/conversations",
            "editor",
            {"title": "Invented boat budget"},
        )
        self.assertEqual(made.status_code, 201, made.text)
        session = self.request(
            "POST",
            self.project_path() + "/work-sessions",
            "editor",
            dict(conversation_id=made.json()["id"], folder_ids=[], base_versions=[]),
        )
        self.assertEqual(session.status_code, 201, session.text)
        return dict(conversation=made.json()["id"], session=session.json()["id"])

    def lease(self, talk: dict[str, str]) -> dict[str, Any]:
        """The next turn of a conversation takes its lease."""
        self.session = self.request(
            "GET",
            self.project_path() + "/work-sessions/" + talk["session"],
            "editor",
        ).json()
        self.turn_id = str(uuid4())
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            files = ProjectFiles(scope)
            files.put("turn", files.new(self.turn_id), talk["conversation"])
        acquired = self.acquire()
        self.assertEqual(acquired.status_code, 200, acquired.text)
        return dict(acquired.json())

    def turn_of(
        self, talk: dict[str, str], *calls: Any, chat: bool = False
    ) -> tuple[Any, list[dict[str, Any]]]:
        """One turn: its tools as process_work sets them, and what each call
        (tool, arguments; or a function of the turn's list) answered."""
        from services.orchestrator.code_api import ExecutionBroker
        from services.orchestrator.code_mode import WorkExecution
        from services.orchestrator.code_tools import WorkTools
        from services.orchestrator.code_worker import perform
        from services.orchestrator.loop import Call

        acquired = self.lease(talk)
        broker = ExecutionBroker("editor", self.org, self.project)
        execution = WorkExecution(broker, acquired["session"], self.turn_id)
        workspace = MagicMock()
        workspace.invoke = AsyncMock(
            side_effect=lambda name, data, timeout: perform(self.space, name, data)
        )
        tools = WorkTools(workspace, execution)
        tools.numbered_copies = tools.approvals_unattended = chat
        tools.file_versions = file_versions.given(
            acquired.get("file_versions"), broker, copies=chat
        )
        tools.selection = selection = WorkToolSelection("files")
        self.context = file_versions.offer(tools)
        emit = tools.emit

        async def answered(kind: str, **event: Any) -> Any:
            if kind == "approval" and event.get("status") == "running" and not chat:
                self.cards.append(event["output"]["approval"])
                await asyncio.to_thread(self.decide, event["output"]["approval"])
            return await emit(kind, **event)

        tools.emit = answered  # type: ignore[method-assign]

        async def run() -> list[dict[str, Any]]:
            replies: list[dict[str, Any]] = []
            for call in calls:
                name, arguments = call(tools) if callable(call) else call
                # Every tool of the test is reachable: the selection has its
                # own tests.
                selection.focus = None
                selection.shown = (name,)
                replies.append(
                    dict(
                        await tools.execute(
                            Call(str(uuid4()), name, json.dumps(arguments)), 60
                        )
                    )
                )
            # The end of the turn: what the person answered to what waited.
            self.report: dict[str, Any] = {}
            await waiting_changes.look(tools, self.report, 0)
            if replies and "proposed" in replies[-1]:
                if self.report.get("receipts"):
                    replies[-1]["deliverable"] = self.report["receipts"][-1]
                elif tools.not_published_why:
                    replies[-1]["not_published"] = dict(tools.not_published_why)
            return replies

        replies = asyncio.run(run())
        usage = dict(
            tool_calls=len(calls),
            model_calls=0,
            elapsed_seconds=1,
            cost_eur=0,
            reserved_eur=0,
            unknown_eur=0,
            stored_bytes=0,
            input_tokens=0,
            output_tokens=0,
            tokens_estimated=False,
        )
        released = self.turn(
            "release",
            usage=usage,
            terminal_state="completed",
            cleanup_confirmed=True,
            generation=acquired["session"]["lease"]["generation"],
        )
        self.assertEqual(released.status_code, 200, released.text)
        return tools, replies

    def decide(self, approval: dict[str, Any]) -> None:
        waiting = self.request(
            "GET", self.project_path() + "/approvals/" + approval["id"], "editor"
        ).json()
        digest = waiting["approval"]["action_digest"]
        reply = self.request(
            "POST",
            self.project_path() + "/approvals/" + approval["id"] + "/decision",
            "editor",
            dict(allow=self.allow, action_digest=digest),
        )
        self.assertEqual(reply.status_code, 200, reply.text)

    @staticmethod
    def file(path: str, content: str, **more: Any) -> tuple[str, dict[str, Any]]:
        return "publish_document", dict(
            dict(path=path, content=content, sources=[], strategy="regenerated"), **more
        )

    def written(
        self, path: str, *contents: str, talk: Any = None, change: bool = False
    ) -> None:
        """Published by one turn each: a new file, then its next versions."""
        for number, content in enumerate(contents):
            strategy = "regenerated" if number or change else "created"
            _, (reply,) = self.turn_of(
                talk or self.first, self.file(path, content, strategy=strategy)
            )
            self.assertIn("deliverable", reply, reply)

    def stored(self, name: str) -> list[bytes]:
        """Every version of a project file, oldest first."""
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            files = ProjectFiles(scope)
            (file,) = (f for f in files.listing("file") if f["relative_path"] == name)
            rows = files.listing("version", file["id"])
            return [files.blob_path(file["id"], row["id"]).read_bytes() for row in rows]

    @staticmethod
    def reference(tools: Any, number: int) -> dict[str, str]:
        """What the list gives the model for one version of its first file."""
        version = tools.file_versions.files[0].versions[number - 1]
        return dict(file_id=version.file_id, version=version.version_id)

    # ---- the list, reading and comparing -------------------------------------------

    def test_three_versions_of_a_workbook_are_listed_read_and_compared(self) -> None:
        self.written("boat.xlsx", budget(620), budget(410), budget(455))
        tools, (read, compared, by_number) = self.turn_of(
            self.first,
            lambda tools: ("read_document", self.reference(tools, 1)),
            lambda tools: (
                "compare_documents",
                dict(left=self.reference(tools, 1), right=self.reference(tools, 3)),
            ),
            lambda tools: (
                "read_document",
                dict(
                    self.reference(tools, 1),
                    version="2",
                    selector={"range": "B4", "sheet": "Costs"},
                ),
            ),
        )
        (listed,) = self.context["file_versions"]["files"]
        self.assertEqual(listed["file"], "boat.xlsx")
        lines = listed["versions"]
        self.assertEqual(len(lines), 3)
        for number, line in enumerate(lines, 1):
            self.assertTrue(line.startswith(f"{number}: message {number}, 20"), line)
            self.assertIn(self.reference(tools, number)["version"], line)
            self.assertEqual("current" in line, number == 3, line)
        self.assertEqual(listed["file_id"], self.reference(tools, 1)["file_id"])
        self.assertLess(len(json.dumps(self.context["file_versions"])), 1200)

        def total(segments: list[dict[str, Any]]) -> float:
            (cell,) = (s for s in segments if s["locator"].get("cell") == "B4")
            return float(cell["cached_value"])

        self.assertEqual(total(read["segments"]), 1520)
        self.assertEqual(total(by_number["segments"]), 1310)
        left = [s for change in compared["changes"] for s in change["left"]]
        right = [s for change in compared["changes"] for s in change["right"]]
        self.assertEqual(total(right) - total(left), 1355 - 1520)

    def test_a_document_a_text_file_and_a_deck_are_read_in_their_first_version(
        self,
    ) -> None:
        letter = "# Harbour letter\n\n## Dates\n\nThe quay closes on {} May.\n"
        self.written("letter.docx", letter.format("four"), letter.format("nine"))
        self.written("crew.csv", "name,role\nAda,helm\n", "name,role\nAda,cook\n")
        self.written("plan.html", "<p>Leave at six</p>\n", "<p>Leave at ten</p>\n")
        for day in ("Monday", "Friday"):
            _, (reply,) = self.turn_of(
                self.first,
                (
                    "publish_document",
                    dict(
                        path="tour.pptx",
                        title="Harbour tour",
                        slides=[
                            dict(title="Harbour tour", bullets=["A short visit"]),
                            dict(
                                title="Departure",
                                bullets=[f"We leave on {day}", "Bring a coat"],
                            ),
                        ],
                        sources=[],
                        strategy="created" if day == "Monday" else "regenerated",
                    ),
                ),
            )
            self.assertIn("deliverable", reply, reply)

        def first(name: str) -> Any:
            def call(tools: Any) -> Any:
                (file,) = (
                    f for f in tools.file_versions.files if f.latest.name == name
                )
                version = file.versions[0]
                return "read_document", dict(
                    file_id=version.file_id, version=version.version_id
                )

            return call

        names = ("letter.docx", "crew.csv", "plan.html", "tour.pptx")
        _, replies = self.turn_of(self.first, *(first(name) for name in names))
        for reply, then, now in zip(
            replies,
            ("four May", "Ada,helm", "Leave at six", "We leave on Monday"),
            ("nine", "cook", "ten", "Friday"),
        ):
            self.assertNotIn("error", reply, reply)
            text = " ".join(segment["text"] for segment in reply["segments"])
            self.assertIn(then, text)
            self.assertNotIn(now, text)

    def test_a_version_of_another_conversation_or_of_the_person_is_said(self) -> None:
        self.written("boat.xlsx", budget(620))
        self.written("boat.xlsx", budget(500), talk=self.talk(), change=True)
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            files = ProjectFiles(scope)
            (file,) = (
                f for f in files.listing("file") if f["relative_path"] == "boat.xlsx"
            )
            version = files.add_version(file, b"as uploaded")
            file.update(
                {key: version[key] for key in ("size_bytes", "sha256")},
                version_id=version["id"],
            )
            files.save(file)
        self.written("boat.xlsx", budget(410), change=True)
        self.turn_of(self.first)
        lines = self.context["file_versions"]["files"][0]["versions"]
        self.assertEqual(len(lines), 4)
        self.assertIn("message 1", lines[0])
        self.assertIn("made in another conversation", lines[1])
        self.assertNotIn("message", lines[1])
        self.assertIn("the person's own", lines[2])
        self.assertIn("message 2", lines[3])

    def test_a_declined_version_is_listed_as_never_applied(self) -> None:
        self.written("boat.xlsx", budget(620))
        self.allow = False
        _, (declined,) = self.turn_of(self.first, self.file("boat.xlsx", budget(410)))
        self.assertIn("not_published", declined, declined)
        self.turn_of(self.first)
        first, never = self.context["file_versions"]["files"][0]["versions"]
        self.assertIn("current", first)
        self.assertTrue(never.startswith("never applied: message 2, "), never)
        self.assertIn("made from version 1, declined by the person", never)
        self.assertEqual(len(self.stored("boat.xlsx")), 1)
        # The same content proposed again is one line, as it was left last.
        self.allow = True
        self.written("crew.md", "# Crew\n\nAda.\n")
        self.allow = False
        for _ in range(2):
            self.turn_of(self.first, self.file("crew.md", "# Crew\n\nBo.\n"))
        self.turn_of(self.first)
        lines = self.context["file_versions"]["files"][0]["versions"]
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].startswith("never applied: message 6, "), lines[1])

    def test_a_turn_without_a_delivered_file_is_given_nothing(self) -> None:
        acquired = self.lease(self.first)
        self.assertNotIn("file_versions", acquired)
        self.assertIsNone(file_versions.given(acquired.get("file_versions"), None))
        before = WorkToolSelection("files")
        tools = SimpleNamespace(
            file_versions=None, selection=WorkToolSelection("files")
        )
        self.assertEqual(file_versions.offer(tools), {})
        self.assertEqual(tools.selection.declarations(), before.declarations())

    def test_only_the_listed_versions_are_read(self) -> None:
        self.written("boat.xlsx", budget(620), budget(410))
        # Another conversation's file: in the project, not in this list.
        self.written("secret.md", "# Not yours\n\nHidden.\n")
        other = self.talk()
        self.written("other.md", "# Other\n\nText.\n", talk=other)
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            (unlisted,) = (
                f
                for f in ProjectFiles(scope).listing("file")
                if f["relative_path"] == "other.md"
            )
        with store(self.app_dsn).scope(
            self.identity("admin"), self.org, self.second_project
        ) as scope:
            files = ProjectFiles(scope)
            foreign = files.create_file(
                scope.project_data["deliverables_folder_id"], "far.md", b"Far", 0
            )

        def given(file_id: str, version: str) -> Any:
            return "read_document", dict(file_id=file_id, version=version)

        tools, replies = self.turn_of(
            self.first,
            given(unlisted["id"], unlisted["version_id"]),
            given(foreign["id"], foreign["version_id"]),
            lambda tools: given(self.reference(tools, 1)["file_id"], str(uuid4())),
            lambda tools: given(self.reference(tools, 1)["file_id"], "9"),
            lambda tools: (
                "publish_document",
                dict(path="x.md", restore=dict(file_id=str(uuid4()), version="1")),
            ),
        )
        for reply in replies:
            self.assertIn("error", reply, reply)
            self.assertNotIn("segments", reply)
        # A version deleted, or whose folder no longer allows it, is refused by
        # the store although the list still names it.
        reference = {}

        def closed(tools: Any) -> Any:
            reference.update(self.reference(tools, 1))
            with store(self.app_dsn).scope(
                self.identity("owner"), self.org, self.project
            ) as scope:
                files = ProjectFiles(scope)
                folder = files.get(
                    "folder", scope.project_data["deliverables_folder_id"]
                )
                folder["model_use"] = "deny"
                files.save(folder)
            return "read_document", dict(reference)

        _, (reply,) = self.turn_of(self.first, closed)
        self.assertIn("error", reply, reply)
        self.assertNotIn("segments", reply)
        # The next turn is not even told of it.
        self.assertNotIn("file_versions", self.lease(self.first))

    # ---- going back ------------------------------------------------------------------

    def test_restored_version_finishes_ingestion_after_commit(self) -> None:
        self.written("stock.csv", "part,count\nbolt,12\n", "part,count\nbolt,19\n")
        originals = self.stored("stock.csv")
        for number, unavailable in ((1, False), (2, True)):
            # The person answers after the turn releases its single job slot.
            with patch.object(self, "decide") as decision:
                _, (reply,) = self.turn_of(
                    self.first,
                    lambda tools: (
                        "publish_document",
                        dict(path="stock.csv", restore=self.reference(tools, number)),
                    ),
                )
            self.assertNotIn("error", reply, reply)
            decision.assert_called_once()
            with (
                self.subTest(unavailable=unavailable),
                indexing_outcome(self, "stock.csv", unavailable),
            ):
                self.decide(decision.call_args.args[0])
            self.assertEqual(self.stored("stock.csv")[-1], originals[number - 1])

    def test_going_back_publishes_the_exact_bytes_with_one_approval(self) -> None:
        self.written("boat.xlsx", budget(620), budget(410))
        before = self.stored("boat.xlsx")
        self.cards.clear()

        def back(tools: Any) -> Any:
            self.assertIn(
                "restore",
                tools.selection.catalog["publish_document"]["function"]["parameters"][
                    "properties"
                ],
            )
            return "publish_document", dict(
                path="boat.xlsx", restore=self.reference(tools, 1)
            )

        tools, (reply,) = self.turn_of(self.first, back)
        self.assertNotIn("error", reply, reply)
        self.assertEqual(len(self.cards), 1)
        after = self.stored("boat.xlsx")
        self.assertEqual(after[:2], before)
        self.assertEqual(len(after), 3)
        self.assertEqual(after[2], before[0])
        self.assertEqual(
            reply["deliverable"]["sha256"], hashlib.sha256(before[0]).hexdigest()
        )
        self.assertEqual(reply["deliverable"]["relative_path"], "boat.xlsx")
        self.assertEqual(reply["proposed"], {"path": "boat.xlsx"})
        # Again: it is already the current content, nothing is asked.
        _, (same,) = self.turn_of(self.first, back)
        self.assertEqual(same["unchanged"], "boat.xlsx")
        self.assertIn("nothing is published", same["note"])
        self.assertEqual(len(self.cards), 1)
        self.assertEqual(len(self.stored("boat.xlsx")), 3)

    def test_going_back_can_be_declined_or_saved_under_another_name(self) -> None:
        self.written("boat.xlsx", budget(620), budget(410))
        first = self.stored("boat.xlsx")[0]
        self.allow = False

        def to(path: str) -> Any:
            return lambda tools: (
                "publish_document",
                dict(path=path, restore=self.reference(tools, 1)),
            )

        _, (declined, renamed, other) = self.turn_of(
            self.first, to("boat.xlsx"), to("first_boat.xlsx"), to("boat.pdf")
        )
        self.assertIn("proposed", declined, declined)
        self.assertEqual(self.report.get("receipts"), None)
        self.assertEqual(len(self.stored("boat.xlsx")), 2)
        self.assertEqual(renamed["deliverable"]["relative_path"], "first_boat.xlsx")
        self.assertEqual(self.stored("first_boat.xlsx"), [first])
        self.assertIn("restore_keeps_the_format", other["error"])

    def test_a_listed_version_declared_as_a_source_does_not_refuse_the_file(
        self,
    ) -> None:
        self.written("boat.xlsx", budget(620), budget(410))
        _, (reply,) = self.turn_of(
            self.first,
            lambda tools: self.file(
                "gap.md",
                "# Gap\n\nThe total went down by 210.\n",
                sources=[self.reference(tools, 1), self.reference(tools, 2)],
                strategy="created",
            ),
        )
        self.assertNotIn("error", reply, reply)
        self.assertEqual(reply["deliverable"]["source_version_ids"], [])
        self.assertIn("2 of the declared sources are versions", reply["note"])

    def test_a_long_history_never_costs_the_turn_its_lease(self) -> None:
        """The lease is read within a bounded answer: past it, the turn failed."""
        self.written("boat.xlsx", budget(620))
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            files = ProjectFiles(scope)
            (file,) = (
                f for f in files.listing("file") if f["relative_path"] == "boat.xlsx"
            )
            row = files.row("version", file["version_id"])["data"]
            for _ in range(450):
                version = dict(
                    files.new(),
                    **{
                        key: row[key]
                        for key in (
                            "file_id",
                            "mime",
                            "size_bytes",
                            "sha256",
                            "origin",
                            "availability",
                        )
                    },
                    parent_version_id=file["version_id"],
                )
                files.put("version", version, file["id"])
                file["version_id"] = version["id"]
            files.save(file)
        acquired = self.lease(self.first)
        self.assertLess(len(json.dumps(acquired)), 100_000)
        (listed,) = acquired["file_versions"]
        numbers = [version["number"] for version in listed["versions"]]
        self.assertEqual(numbers, [1, *range(412, 452)])

    # ---- behind the chat ---------------------------------------------------------------

    def test_numbered_copies_of_a_chat_file_are_its_versions(self) -> None:
        for fuel in (620, 410):
            _, (reply,) = self.turn_of(
                self.first,
                self.file("boat.xlsx", budget(fuel), strategy="created"),
                chat=True,
            )
        self.assertEqual(reply["deliverable"]["relative_path"], "boat (2).xlsx")
        # Another chat took the next number: not this conversation's file.
        self.turn_of(
            self.talk(),
            self.file("boat.xlsx", budget(1), strategy="created"),
            chat=True,
        )
        tools, (read, back) = self.turn_of(
            self.first,
            lambda tools: ("read_document", self.reference(tools, 1)),
            lambda tools: (
                "publish_document",
                dict(path="boat.xlsx", restore=self.reference(tools, 1)),
            ),
            chat=True,
        )
        (listed,) = self.context["file_versions"]["files"]
        self.assertEqual(len(listed["versions"]), 2)
        self.assertTrue(listed["versions"][0].startswith("1: boat.xlsx, message 1,"))
        self.assertTrue(listed["versions"][1].startswith("2: boat (2).xlsx, "))
        self.assertNotIn("current", listed["versions"][0])
        self.assertIn("current", listed["versions"][1])
        (total,) = (s for s in read["segments"] if s["locator"].get("cell") == "B4")
        self.assertEqual(float(total["cached_value"]), 1520)
        # Put back as the next version of the copy the person has now.
        self.assertEqual(back["deliverable"]["relative_path"], "boat (2).xlsx")
        self.assertEqual(self.stored("boat (2).xlsx")[1], self.stored("boat.xlsx")[0])
        self.assertEqual(self.cards, [])

    # ---- the whole turn -----------------------------------------------------------------

    def test_a_work_turn_gives_the_list_to_the_writer_with_no_request_added(
        self,
    ) -> None:
        from decimal import Decimal

        from services.orchestrator.chat_schema import ChatRequest
        from services.orchestrator.code_api import ExecutionBroker
        from services.orchestrator.code_mode import (
            CodeModel,
            WorkExecution,
            process_work,
        )
        from services.orchestrator.interactions import Interaction
        from services.orchestrator.loop import CodeResult

        self.written("boat.xlsx", budget(620), budget(410))
        given = file_versions.given
        seen: list[tuple[dict[str, Any], int]] = []
        asked: list[str] = []
        public, call = ExecutionBroker.public, ExecutionBroker.call

        async def counted_public(broker: Any, method: str, tail: str, **kw: Any) -> Any:
            asked.append(tail)
            return await public(broker, method, tail, **kw)

        async def counted_call(
            broker: Any, operation: str, data: Any, **kw: Any
        ) -> Any:
            asked.append(operation)
            return await call(broker, operation, data, **kw)

        async def turn(*args: Any) -> CodeResult:
            seen.append((args[4], len(asked)))
            return CodeResult(text="The total went down by 210.", state="done")

        workspace = MagicMock(key="space")
        workspace.prepare = workspace.cleanup = AsyncMock()
        workspace.invoke = AsyncMock(return_value={"entries": []})
        workspace.metadata.return_value = {}
        model = MagicMock(
            spec=CodeModel,
            spent=Decimal(0),
            input_tokens=0,
            output_tokens=0,
            work_unknown=False,
            work_unknown_eur=Decimal(0),
        )
        request = ChatRequest.model_validate(
            dict(
                messages=[dict(role="user", content="How much less than at first?")],
                project_id=self.project,
                conversation_id=self.first["conversation"],
            )
        )
        with (
            patch.dict(os.environ, {"ATLAS_PROJECT_MODE": "1", "ATLAS_EXAMINER": ""}),
            patch.object(ExecutionBroker, "public", counted_public),
            patch.object(ExecutionBroker, "call", counted_call),
            patch.object(WorkExecution, "workspace", return_value=workspace),
            patch.object(WorkExecution, "snapshot", AsyncMock()),
            patch.object(CodeModel, "connect", AsyncMock(return_value=model)),
            patch("services.orchestrator.code_mode.execute_turn", side_effect=turn),
        ):
            for listed in (given, lambda *args, **more: None):
                asked.clear()
                with patch.object(file_versions, "given", listed):
                    asyncio.run(
                        process_work(
                            request,
                            Interaction(),
                            subject="editor",
                            org_id=self.org,
                            project_id=self.project,
                            session_id=self.first["session"],
                        )
                    )
        (with_list, asked_with), (without, asked_without) = seen
        (file,) = with_list["file_versions"]["files"]
        self.assertEqual(file["file"], "boat.xlsx")
        self.assertEqual(len(file["versions"]), 2)
        self.assertNotIn("file_versions", without)
        self.assertEqual(asked_with, asked_without)

    # ---- the examiner --------------------------------------------------------------------

    def test_the_examiner_judges_a_comparison_on_the_version_it_names(self) -> None:
        self.written("boat.xlsx", budget(620), budget(410), budget(455))
        note = "# Change\n\nAgainst the first budget, the total rose by 45.\n"
        tools, (reply,) = self.turn_of(
            self.first, self.file("change.md", note, strategy="created")
        )
        exam = Exam(
            [
                Check(
                    "C1",
                    "The note gives the change of the total against the first budget",
                    expected="the difference between the two totals",
                    critical=True,
                )
            ]
        )
        model = FakeModel(
            judge=[
                {"read": {"file": "boat.xlsx", "version": 1}},
                {"read": {"file": "boat.xlsx", "version": 3}},
                {"read": {"file": "boat.xlsx", "version": 8}},
                verdicts(C1="failed"),
            ],
        )
        result = asyncio.run(
            examiner.examine(
                ["Tell me the change against your first budget, in a note"],
                [Delivered("change.md", note.encode(), 4)],
                model,
                FakeInstruments(),
                exam=exam,
                versions=tools.file_versions,
            )
        )
        self.assertEqual(result.state, "failed")
        first, last, unknown = (item.output for item in result.rounds)
        self.assertIn("VERSION 1 (as the project keeps it) of WORKBOOK", first)
        self.assertIn("=> 1520", first)
        self.assertIn("=> 1355", last)
        self.assertIn("no such version", unknown)
        # The list is a fact of the observation, without identifiers.
        self.assertIn("- 1: message 1, ", result.observation)
        self.assertNotIn(self.reference(tools, 1)["version"], result.observation)
        # The judge concludes on what the version holds.
        self.assertIn("=> 1520", json.dumps(model.seen[-1][1]))


class WaitingChangeTests(sessions.SessionCase):
    """A change an earlier turn left unapplied (kept_work.py), on the real
    workspace and its carry: listed once, and what going back does to it."""

    def setUp(self) -> None:
        super().setUp()
        self.project.write(TABLE, FOUR)
        self.project.write(TABLE, SIX)
        for patched in (
            patch.object(
                documents,
                "reference",
                lambda value: (value["file_id"], value["version"]),
            ),
            patch.object(file_results, "project_deliverable_links", return_value=""),
        ):
            patched.start()
            self.addCleanup(patched.stop)

    async def left(self, answer: str) -> None:
        """A turn changes the file; the person answers so."""
        self.project.answer = answer
        async with self.turn():
            await self.write(sessions.FOLDER + "/" + TABLE, FIVE)
        self.assertEqual(self.project.files[TABLE], [FOUR, SIX])
        self.project.answer = "allowed"
        self.outcome = "declined" if answer == "denied" else "expired"

    def offered(self) -> list[str]:
        """The list this turn is given, from what the store holds."""
        item = ListTests.stored(TABLE, len(self.project.files[TABLE]))
        item.update(file_id="id-" + TABLE, folder_id=sessions.FOLDER)
        for entry, content in zip(item["versions"], self.project.files[TABLE]):
            entry.update(
                version_id=f"{TABLE}@{entry['number']}",
                size_bytes=len(content),
                sha256=sessions.digest(content),
            )
        item["not_applied"] = [
            dict(
                over=2,
                created_at="2026-03-09T09:05:00Z",
                size_bytes=len(FIVE),
                sha256=sessions.digest(FIVE),
                outcome=self.outcome,
                message=3,
            )
        ]
        self.tools.file_versions = file_versions.given([item], self.project)
        self.tools.selection = WorkToolSelection("files")
        self.tools.turn_files = {}
        value = file_versions.offer(self.tools)["file_versions"]
        lines: list[str] = value["files"][0]["versions"]
        return [line for line in lines if line.startswith("never applied")]

    async def back(self, number: int) -> dict[str, Any]:
        restore = dict(file_id="id-" + TABLE, version=f"{TABLE}@{number}")
        return await file_versions.restore(
            self.tools, dict(path=TABLE, restore=restore), 60
        )

    async def nothing_waits(self) -> None:
        async with self.turn():
            self.assertEqual(kept_work.context(self.tools), {})

    async def test_an_unanswered_change_is_listed_once_and_replaced(self) -> None:
        await self.left("expired")
        async with self.turn():
            (line,) = self.offered()
            place = sessions.FOLDER + "/" + TABLE
            self.assertIn("made from version 2, its approval expired", line)
            self.assertIn(f"in place in the workspace at {place}, asked when", line)
            self.assertEqual(self.copy(place), FIVE)
            fact = self.tools.file_versions.fact()
            self.assertEqual(fact.count("never applied"), 1)
            self.assertNotIn(place, fact)
            reply = await self.back(1)
            self.assertIn(file_versions.REPLACES, reply["note"])
            self.assertEqual(self.copy(place), FOUR)
        self.assertEqual(self.project.files[TABLE], [FOUR, SIX, FOUR])
        # One approval for the change left, one for going back.
        self.assertEqual(
            [asked["sha256"] for asked in self.project.approvals],
            [sessions.digest(FIVE), sessions.digest(FOUR)],
        )
        await self.nothing_waits()

    async def test_the_same_when_the_examiner_governs(self) -> None:
        await self.left("expired")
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
            async with self.turn():
                self.offered()
                held = await self.back(1)
                self.assertEqual(held["proposed"], {"path": TABLE})
                for proposal in governed.proposals.values():
                    await examiner_govern.Governed._ask_and_publish(
                        governed,  # type: ignore[arg-type]
                        self.tools,
                        proposal,
                        60,
                    )
        finally:
            examiner_turn.governing.reset(token)
        self.assertEqual(self.project.files[TABLE], [FOUR, SIX, FOUR])
        self.assertEqual(len(self.project.approvals), 2)
        await self.nothing_waits()

    async def test_going_back_to_what_the_project_holds_undoes_the_change(
        self,
    ) -> None:
        await self.left("expired")
        async with self.turn():
            self.offered()
            reply = await self.back(2)
            self.assertEqual(reply["unchanged"], TABLE)
        self.assertEqual(self.project.files[TABLE], [FOUR, SIX])
        self.assertEqual(len(self.project.approvals), 1)
        await self.nothing_waits()

    async def test_a_declined_change_is_listed_once_where_it_is_kept(self) -> None:
        await self.left("denied")
        async with self.turn():
            (line,) = self.offered()
            self.assertIn("declined by the person; its content is in the", line)
            path = line.rsplit(" at ", 1)[1]
            self.assertEqual(self.copy(path), FIVE)
            reply = await self.back(1)
            self.assertNotIn(file_versions.REPLACES, reply["note"])
        self.assertEqual(self.project.files[TABLE], [FOUR, SIX, FOUR])
        self.assertEqual(len(self.project.approvals), 2)

    async def test_a_change_nobody_was_asked_about_has_its_line(self) -> None:
        await self.left("expired")
        async with self.turn():
            self.offered()
            (file,) = self.tools.file_versions.files
            file.not_applied.clear()
            self.tools.file_versions.with_kept(kept_work.of(self.tools).items)
            (line,) = file.lines(4, ids=True)[2:]
        self.assertIn(
            f"never applied: {len(FIVE)} bytes, made from version 2, never "
            "proposed to the person; in place",
            line,
        )


class ListTests(unittest.TestCase):
    """The list alone, on what the store would give."""

    @staticmethod
    def stored(name: str, count: int, **more: Any) -> dict[str, Any]:
        return dict(
            dict(
                file_id=str(uuid4()),
                folder_id=str(uuid4()),
                name=name,
                cut=False,
                not_applied=[],
                versions=[
                    dict(
                        number=number,
                        version_id=str(uuid4()),
                        created_at=f"2026-03-{number:02}T09:05:00.000000Z",
                        size_bytes=6000 + number,
                        sha256="0" * 64,
                        made_by="conversation",
                        message=number,
                        deliverable_id=None,
                        kept=True,
                    )
                    for number in range(1, count + 1)
                ],
            ),
            **more,
        )

    def test_the_first_version_is_kept_whatever_their_number(self) -> None:
        given = file_versions.given([self.stored("tide.xlsx", 20)], None)
        assert given is not None
        value = given.context()
        lines = value["files"][0]["versions"]
        self.assertTrue(lines[0].startswith("1: message 1, 2026-03-01 09:05, "))
        self.assertIn("(15 not shown: versions 2 to 16", lines[1])
        self.assertEqual(
            [line.split(":")[0] for line in lines[2:]], ["17", "18", "19", "20"]
        )
        self.assertLessEqual(len(json.dumps(value)), file_versions.LIST_CHARACTERS)
        # One that is not shown is read by its number.
        file = given.files[0]
        self.assertEqual(given.numbered(file.latest.file_id, "7"), file.versions[6])

    def test_a_very_long_history_says_which_numbers_can_be_read(self) -> None:
        item = self.stored("tide.xlsx", 25)
        item["versions"][1:11] = []
        given = file_versions.given([item], None)
        assert given is not None
        lines = given.context()["files"][0]["versions"]
        self.assertIn(
            "(20 not shown: versions 2 to 21, read with the number as version from 12)",
            lines[1],
        )

    def test_several_files_stay_within_the_bound_the_latest_first(self) -> None:
        names = ("été.xlsx", "crew list.docx", "tour.pptx", "old.md")
        given = file_versions.given([self.stored(name, 9) for name in names], None)
        assert given is not None
        value = given.context()
        self.assertLessEqual(len(json.dumps(value)), file_versions.LIST_CHARACTERS)
        self.assertEqual(value["files"][0]["file"], "été.xlsx")
        self.assertEqual(value["files_not_shown"], len(names) - len(value["files"]))
        for file in value["files"]:
            self.assertTrue(file["versions"][0].startswith("1: "))
            self.assertIn("current", file["versions"][-1])

    def test_versions_no_longer_kept_are_said_and_never_read(self) -> None:
        item = self.stored("tide.xlsx", 3, cut=True)
        item["versions"][0]["kept"] = False
        given = file_versions.given([item], None)
        assert given is not None
        lines = given.context()["files"][0]["versions"]
        self.assertIn("earlier versions are no longer kept", lines[0])
        self.assertIn("no longer kept", lines[1])
        gone = item["versions"][0]["version_id"]
        self.assertNotIn(gone, json.dumps(lines))
        self.assertIsNone(given.find(item["file_id"], gone))
        self.assertIsNone(given.numbered(item["file_id"], "1"))

    def test_a_chat_answer_places_a_version_its_turn_does_not(self) -> None:
        item = self.stored("tide.xlsx", 1)
        item["versions"][0].update(message=None, deliverable_id="d-1")
        answers = ["Hello.", "Here: [Download](/api/x/deliverables/d-1/download)"]
        given = file_versions.given([item], None, copies=True, answers=answers)
        assert given is not None
        self.assertEqual(given.files[0].latest.message, 2)

    def test_the_reading_tools_reach_the_groups_that_deliver(self) -> None:
        given = file_versions.given([self.stored("tide.xlsx", 2)], None)
        tools = SimpleNamespace(
            file_versions=given, selection=WorkToolSelection("files")
        )
        self.assertNotIn("read_document", tools.selection.names)
        context = file_versions.offer(tools)
        self.assertIn("read_document", tools.selection.names)
        self.assertIn("compare_documents", tools.selection.names)
        self.assertIn("publish_document", context["file_versions"]["instruction"])
        # The next turn's declarations are its own.
        fresh = WorkToolSelection("files").catalog["publish_document"]
        self.assertNotIn("restore", json.dumps(fresh))

    def test_a_file_of_the_persons_own_folder_is_put_back_in_the_workspace(
        self,
    ) -> None:
        """Outside the deliverables a file is changed in the workspace, and
        saved with its approval when the turn ends, as any change of it is."""
        from services.orchestrator import project_document_tools, work_save

        given = file_versions.given([self.stored("notes/tide.csv", 2)], None)
        assert given is not None
        first, last = given.files[0].versions
        raw = b"day,height\nMon,4\n"
        workspace = MagicMock()
        workspace.write_bytes = AsyncMock(return_value=len(raw))
        workspace.invoke = AsyncMock(return_value={"updated": []})
        base = dict(file_id=last.file_id, version_id=last.version_id)
        tools = SimpleNamespace(
            file_versions=given,
            workspace=workspace,
            deliverables=[],
            execution=SimpleNamespace(
                check=AsyncMock(), session={"base_file_versions": [base]}
            ),
        )
        asked = dict(
            path="notes/tide.csv",
            restore=dict(file_id=first.file_id, version=first.version_id),
        )

        async def back() -> dict[str, Any]:
            return await file_versions.restore(tools, asked, 60)

        with (
            patch.object(
                project_document_tools,
                "resolve",
                AsyncMock(return_value=dict(content=base64.b64encode(raw).decode())),
            ),
            patch.object(
                project_document_tools,
                "deliverables_folder_of",
                AsyncMock(return_value=dict(id="deliverables")),
            ),
            patch.object(work_save, "project_file_paths", AsyncMock(return_value={})),
        ):
            reply = asyncio.run(back())
            path = f"{last.folder_id}/notes/tide.csv"
            self.assertEqual(reply["restored"], dict(path=path, version=1))
            self.assertEqual(workspace.write_bytes.await_args.args[:2], (path, raw))
            self.assertIn("once the person approves", reply["note"])
            # A file the turn did not receive cannot be changed from here.
            tools.execution.session["base_file_versions"] = []
            with self.assertRaisesRegex(ValueError, "restore_not_possible"):
                asyncio.run(back())

    def test_a_workbook_saved_without_its_results_is_recalculated(self) -> None:
        import openpyxl

        def saved(total: Any) -> bytes:
            book = openpyxl.Workbook()
            sheet = book.worksheets[0]
            for cell, value in (("A1", 900), ("A2", 620), ("A3", total)):
                sheet[cell] = value
            output = io.BytesIO()
            book.save(output)
            return output.getvalue()

        raw, computed = saved("=SUM(A1:A2)"), saved(1520)
        given = file_versions.given([self.stored("tide.xlsx", 2)], None)
        assert given is not None
        version = given.files[0].versions[0]
        workspace = MagicMock()
        workspace.invoke = AsyncMock(
            return_value=dict(
                recalculated=True, content=base64.b64encode(computed).decode()
            )
        )
        tools = SimpleNamespace(file_versions=given, workspace=workspace)
        resolved = dict(
            file_id=version.file_id,
            version=version.version_id,
            extension=".xlsx",
            content=base64.b64encode(raw).decode(),
        )
        result = asyncio.run(file_versions.with_values(tools, resolved, 60))
        self.assertEqual(base64.b64decode(result["content"]), computed)
        # A file the list does not hold is read as it is stored.
        other = dict(resolved, version=str(uuid4()))
        self.assertIs(asyncio.run(file_versions.with_values(tools, other, 60)), other)
        self.assertEqual(workspace.invoke.await_count, 1)


load_tests = own_tests.only_own(__name__)
