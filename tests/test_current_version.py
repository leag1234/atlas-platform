"""A file name in a conversation leads to its current version: what a turn saves
is a deliverable whatever the path that saved it, each deliverable says its place
among the versions of its file, a file a turn did not save has one state, and
files the project holds are given byte for byte. Real store and routes, on
invented files."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock
from uuid import uuid4
import zipfile

from packages import file_archive
from services.orchestrator import (
    exact_files,
    file_results,
    file_states,
    kept_work,
    refused_files,
    waiting_changes,
    work_save,
)
from services.orchestrator.work_progress import PLAN_LABELS
from services.retrieval.project_files import ProjectFiles
from services.retrieval.project_scoped_api import store
from services.retrieval.project_work_contract import validate

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_examiner_changes import workbook
from test_file_versions import FileVersionsTests
import own_tests

TIDES = "port,height\nCalder,4.1\n"
LATER = "port,height\nCalder,4.3\nWren,3.9\n"


class CurrentVersionTests(FileVersionsTests):
    def changed(self, files: dict[str, bytes]) -> dict[str, Any]:
        """A turn changes project files in its workspace (a command does) and
        ends: what the save reports. answer: what the approval ends on when
        nobody clicks it."""
        report: dict[str, Any] = dict(skipped=[], not_saved=[], modified=[])

        def call(tools: Any) -> Any:
            execute = tools.execute

            async def save(*_: Any) -> dict[str, Any]:
                tools.execute = execute
                held = await work_save.project_file_paths(tools.execution)
                contents = {
                    key: files[entry["relative_path"]]
                    for key, entry in held.items()
                    if entry["relative_path"] in files
                }
                report["modified"] = list(contents)
                await work_save.save_modified_files(
                    tools.execution, tools, report, contents
                )
                await waiting_changes.look(tools, report, 0)
                self.said = file_states.lines(
                    report, tools, self.org, self.project, "en"
                )
                return {}

            tools.execute = save
            return "run_command", {}

        self.turn_of(self.first, call)
        return report

    def listed(self, name: str) -> list[dict[str, Any]]:
        """The deliverables of a file, as the page reads them."""
        reply = self.request("GET", self.project_path() + "/deliverables", "editor")
        self.assertEqual(reply.status_code, 200, reply.text)
        for item in reply.json()["items"]:
            validate("Deliverable", item)
        return [i for i in reply.json()["items"] if i["relative_path"] == name]

    def read(self, route: str) -> Any:
        reply = self.request("GET", self.project_path() + route, "editor")
        self.assertEqual(reply.status_code, 200, route + reply.text[:200])
        return reply

    def test_a_file_changed_by_a_command_is_delivered_like_any_other(self) -> None:
        self.written("tides.csv", TIDES)
        self.written("fees.md", "# Fees\n\nTwelve a night.\n")
        book = {"grant.xlsx": workbook(600)}
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            files = ProjectFiles(scope)
            # A file of the person's own folders, outside the deliverables.
            root = next(f for f in files.listing("folder") if f["name"] == "files")
            files.create_file(
                root["id"], "grant.xlsx", book["grant.xlsx"], root["revision"]
            )
        report = self.changed(
            {
                "tides.csv": LATER.encode(),
                "fees.md": b"# Fees\n\nFifteen a night.\n",
                "grant.xlsx": workbook(650),
            }
        )
        self.assertEqual(len(report["saved_modified"]), 3)
        self.assertEqual(len(report["receipts"]), 3)
        # Its links are those of a delivery, and no second line names it.
        self.assertEqual(self.said, "")
        for receipt in report["receipts"]:
            links = file_results.append_deliverable_links(
                "Done.", receipt, self.org, self.project
            )
            self.assertIn(f"[Download {receipt['relative_path']}](", links)
        first, second = self.listed("tides.csv")
        self.assertEqual(second["turn_id"], self.turn_id)
        self.assertEqual(second["strategy"], "edited_in_place")
        self.assertEqual(
            [(i["version"]["number"], i["version"]["count"]) for i in (first, second)],
            [(1, 2), (2, 2)],
        )
        for item in (first, second):
            self.assertEqual(
                item["version"]["current_version_id"], second["file_version_id"]
            )
        # Each version keeps its own bytes; the generic link gives the current ones.
        own = self.read(f"/deliverables/{first['id']}/download")
        self.assertEqual(own.content, TIDES.encode())
        for route in (
            f"/deliverables/{second['id']}/download",
            f"/files/{first['file_id']}/content",
        ):
            reply = self.read(route)
            self.assertEqual(reply.content, LATER.encode())
            self.assertIn(
                "attachment; filename*=UTF-8''tides.csv",
                reply.headers["content-disposition"],
            )
            self.assertEqual(reply.headers["x-content-type-options"], "nosniff")
        self.assertEqual(
            self.read(f"/deliverables/{first['id']}").json()["version"],
            first["version"],
        )
        preview = self.read(f"/deliverables/{second['id']}/preview")
        self.assertEqual(preview.content, LATER.encode())
        (grant,) = self.listed("grant.xlsx")
        self.assertEqual(grant["version"]["number"], 2)
        self.assertEqual(
            self.read(f"/deliverables/{grant['id']}/download").content, workbook(650)
        )

    def test_a_version_the_store_cannot_read_is_saved_and_named_by_a_line(self) -> None:
        self.written("tides.csv", TIDES)
        report = self.changed({"tides.csv": "port,height\nCôte,4\n".encode("latin-1")})
        self.assertNotIn("receipts", report)
        self.assertIn("Project file updated: [tides.csv](", self.said)
        # The delivered version says that it is no longer the current one.
        (only,) = self.listed("tides.csv")
        self.assertEqual((only["version"]["number"], only["version"]["count"]), (1, 2))

    def test_one_state_then_the_version_saved(self) -> None:
        self.written("tides.csv", TIDES)
        new = {"tides.csv": LATER.encode()}
        with mock.patch.object(self, "decide", lambda approval: None):
            self.changed(new)
        self.assertEqual(self.said.strip().count("\n"), 0)
        self.assertIn("waits for your approval", self.said)
        self.assertIn("/content#atlas-file=waiting)", self.said)
        self.allow = False
        # Another change: the one that waits is asked about by its own card.
        self.changed({"tides.csv": (LATER + "Eider,2\n").encode()})
        self.assertEqual(self.said.strip().count("\n"), 0)
        self.assertIn("This change was declined", self.said)
        self.assertEqual(len(self.listed("tides.csv")), 1)
        self.allow = True
        self.changed(new)
        self.assertEqual(self.said, "")
        self.assertEqual(len(self.listed("tides.csv")), 2)

    # ---- exact copies --------------------------------------------------------------

    FOUR = {
        "tides.csv": TIDES,
        "docs/plan.md": "# Plan\n\nLeave at six — côté est.\n",
        "docs/annex/crew.txt": "Ada\r\nBo\r\n",
        "page.html": "<p>Harbour</p>\n",
    }

    def four(self) -> None:
        for path, content in self.FOUR.items():
            self.written(path, content)

    @staticmethod
    def given(path: str, *files: str) -> tuple[str, dict[str, Any]]:
        return "publish_document", dict(path=path, files=list(files), sources=[])

    def test_four_files_in_one_archive_byte_for_byte(self) -> None:
        self.four()
        self.changed({"tides.csv": LATER.encode()})
        tools, (made, again) = self.turn_of(
            self.first,
            self.given("harbour.zip", *self.FOUR),
            self.given("harbour.zip", *self.FOUR),
        )
        self.assertIn("deliverable", made, made)
        raw = self.read(f"/deliverables/{made['deliverable']['id']}/download")
        self.assertIn("harbour.zip", raw.headers["content-disposition"])
        self.assertEqual(raw.headers["content-type"], "application/zip")
        with zipfile.ZipFile(io.BytesIO(raw.content)) as archive:
            held = {name: archive.read(name) for name in archive.namelist()}
        wanted = {name: text.encode() for name, text in self.FOUR.items()}
        # The current version of each, under its relative path.
        self.assertEqual(held, {**wanted, "tides.csv": LATER.encode()})
        preview = self.read(f"/deliverables/{made['deliverable']['id']}/preview").text
        self.assertIn("docs/annex/crew.txt (9 bytes)", preview)
        # The same files asked again are the archive already there.
        self.assertEqual(again["given"], ["harbour.zip"])
        self.assertEqual(len(self.listed("harbour.zip")), 1)
        self.assertEqual(len(tools.deliverables), 1)

    def test_a_file_alone_is_linked_and_nothing_is_published(self) -> None:
        self.four()
        before = len(self.read("/deliverables").json()["items"])
        tools, (one,) = self.turn_of(
            self.first, self.given("crew.txt", "docs/annex/crew.txt")
        )
        self.assertEqual(one["given"], ["docs/annex/crew.txt"])
        said = file_states.lines({}, tools, self.org, self.project, "fr")
        self.assertIn("Fichier du projet : [docs/annex/crew.txt](", said)
        route = said.partition(self.project)[2].rstrip(")")
        self.assertEqual(self.read(route).content, b"Ada\r\nBo\r\n")
        self.assertEqual(len(self.read("/deliverables").json()["items"]), before)

    def test_a_file_of_another_project_or_an_unknown_one_is_refused(self) -> None:
        self.four()
        with store(self.app_dsn).scope(
            self.identity("admin"), self.org, self.second_project
        ) as scope:
            files = ProjectFiles(scope)
            foreign = files.create_file(
                scope.project_data["deliverables_folder_id"], "far.md", b"Far", 0
            )
        _, replies = self.turn_of(
            self.first,
            self.given("a.zip", "tides.csv", foreign["id"]),
            self.given("a.zip", "far.md"),
            self.given("a.zip", "../tides.csv"),
            self.given("a.zip"),
        )
        for reply in replies:
            self.assertIn("error", reply, reply)
        self.assertIn("unknown_project_file", replies[0]["error"])
        self.assertEqual(self.listed("a.zip"), [])

    def test_a_folder_work_may_not_read_is_left_out(self) -> None:
        self.four()
        with store(self.app_dsn).scope(
            self.identity("owner"), self.org, self.project
        ) as scope:
            files = ProjectFiles(scope)
            folder = files.folder(
                dict(name="closed", locality="server", model_use="deny")
            )
            files.create_file(folder["id"], "sealed.md", b"Sealed", folder["revision"])
        _, (reply,) = self.turn_of(self.first, self.given("a.zip", "sealed.md"))
        self.assertIn("unknown_project_file", reply["error"])

    def test_behind_the_chat_only_this_conversations_files(self) -> None:
        def write(talk: Any, path: str) -> None:
            _, (reply,) = self.turn_of(
                talk, self.file(path, "# Text\n\nOne.\n", strategy="created"), chat=True
            )
            self.assertIn("deliverable", reply, reply)

        other = self.talk()
        write(self.first, "mine.md")
        write(other, "theirs.md")
        _, (mine, theirs) = self.turn_of(
            self.first,
            self.given("all.zip", "mine.md"),
            self.given("all.zip", "mine.md", "theirs.md"),
            chat=True,
        )
        self.assertIn("deliverable", mine, mine)
        self.assertIn("unknown_project_file", theirs["error"])

    def test_a_file_given_as_it_is_reaches_who_examines_the_turn(self) -> None:
        from services.orchestrator import examiner_turn

        self.four()
        collector = examiner_turn.Collector()
        token = examiner_turn.current.set(collector)
        try:
            _, (reply,) = self.turn_of(self.first, self.given("x.md", "tides.csv"))
        finally:
            examiner_turn.current.reset(token)
        self.assertEqual(reply["given"], ["tides.csv"])
        self.assertIn("the work is done", reply["note"])
        self.assertEqual(collector.held, {"tides.csv": TIDES.encode()})
        (held,) = examiner_turn.held_files(collector, set(), 2)
        self.assertEqual((held.name, held.state), ("tides.csv", "as_it_is"))
        # Changed since in the same turn: its new version is the one read.
        self.assertEqual(examiner_turn.held_files(collector, {"tides.csv"}, 2), [])

    def test_the_same_bytes_written_again_are_the_file_as_it_is(self) -> None:
        """Told once that its new version changes nothing, the writer sends it
        again: the file had nothing to change. Nothing waits for an approval,
        and nobody reads that it was not saved."""

        def again(_: Any) -> Any:
            return "publish_document", dict(
                path="tides.csv", content=TIDES, strategy="regenerated", sources=[]
            )

        self.four()
        tools, (told, reply) = self.turn_of(self.first, again, again)
        self.assertIn("identical to its current version", told["error"])
        self.assertEqual(reply.get("given"), ["tides.csv"], reply)
        self.assertEqual(tools.not_published, [])
        self.assertEqual(waiting_changes.of(tools), {})
        said = file_states.lines({}, tools, self.org, self.project, "en")
        self.assertIn("Project file: [tides.csv](", said)
        self.assertNotIn("not saved", said)

    def test_a_file_the_turn_wrote_is_given_by_its_path(self) -> None:
        """No archive is asked for: the person gets the file itself."""
        page = "<!DOCTYPE html><html lang='en'><body><p>Moorings</p></body></html>\n"
        (self.space / "moorings.html").write_text(page)
        (self.space / "notes.md").write_text("# Notes\n\nTwo buoys.\n")
        _, (one, both) = self.turn_of(
            self.first,
            self.given("moorings.html", "/workspace/moorings.html"),
            self.given("x.md", "/workspace/notes.md", "moorings.html"),
        )
        self.assertIn("deliverable", one, one)
        self.assertEqual(self.stored("moorings.html"), [page.encode()])
        self.assertEqual(self.listed("moorings.zip"), [])
        self.assertEqual(len(self.listed("notes.md")), 1, both)
        self.assertEqual(both["given"], ["moorings.html"])

    def test_files_of_the_project_and_of_the_turn_go_in_one_archive(self) -> None:
        self.four()
        (self.space / "crew").mkdir()
        (self.space / "crew" / "rota.txt").write_bytes(b"Ada\r\n")
        _, (made,) = self.turn_of(
            self.first,
            self.given("all.zip", "tides.csv", "/workspace/crew/rota.txt"),
        )
        self.assertIn("deliverable", made, made)
        raw = self.read(f"/deliverables/{made['deliverable']['id']}/download").content
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            held = {name: archive.read(name) for name in archive.namelist()}
        self.assertEqual(
            held, {"tides.csv": TIDES.encode(), "crew/rota.txt": b"Ada\r\n"}
        )
        self.assertIn("crew/rota.txt", made["note"])

    def test_an_archive_the_turn_built_is_not_put_in_another(self) -> None:
        raw = file_archive.build([("src/a.py", b"A = 1\n")])
        (self.space / "kit.zip").write_bytes(raw)
        _, (made,) = self.turn_of(
            self.first, self.given("kit.zip", "/workspace/kit.zip")
        )
        self.assertIn("deliverable", made, made)
        self.assertEqual(self.stored("kit.zip"), [raw])

    def test_an_archive_a_command_built_is_published_as_it_is(self) -> None:
        raw = file_archive.build([("src/a.py", b"A = 1\n"), ("b.bin", b"\x00\x01")])
        (self.space / "out.zip").write_bytes(raw)
        (self.space / "bad.zip").write_bytes(b"PK no archive")
        _, (made, bad) = self.turn_of(
            self.first,
            ("publish_document", dict(path="/workspace/out.zip", sources=[])),
            ("publish_document", dict(path="bad.zip", sources=[])),
        )
        self.assertIn("deliverable", made, made)
        self.assertEqual(self.stored("out.zip"), [raw])
        self.assertIn("error", bad)

    def test_an_archive_under_its_folder_s_identifier_is_the_project_s(self) -> None:
        """Where the workspace holds the project's files."""
        with store(self.app_dsn).scope(
            self.identity("editor"), self.org, self.project
        ) as scope:
            folder = str(scope.project_data["deliverables_folder_id"])
        raw = file_archive.build([("a.py", b"A = 1\n")])
        (self.space / folder).mkdir()
        (self.space / folder / "out.zip").write_bytes(raw)
        _, (made,) = self.turn_of(
            self.first,
            ("publish_document", dict(path=folder + "/out.zip", sources=[])),
        )
        self.assertIn("deliverable", made, made)
        self.assertEqual(self.stored("out.zip"), [raw])
        self.assertEqual(self.listed(folder + "/out.zip"), [])


class ArchiveTests(unittest.TestCase):
    def test_the_same_files_give_the_same_archive(self) -> None:
        files = [("a/b.txt", b"one"), ("c.txt", b"")]
        raw = file_archive.build(files)
        self.assertEqual(raw, file_archive.build(files))
        self.assertEqual(file_archive.listed(raw), "a/b.txt (3 bytes)\nc.txt (0 bytes)")

    def test_an_entry_that_leaves_its_folder_a_link_or_a_bomb_is_refused(self) -> None:
        def made(name: str, content: bytes = b"x", attributes: int = 0) -> bytes:
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                entry = zipfile.ZipInfo(name)
                entry.external_attr = attributes << 16
                archive.writestr(entry, content)
            return buffer.getvalue()

        cases = {
            "outside": made("../a.txt"),
            "absolute": made("/etc/a.txt"),
            "link": made("a.txt", b"/etc/passwd", 0o120777),
            "large": made("a.txt", b"\0" * (file_archive.EXPANDED_BYTES + 1)),
            "damaged": made("a.txt", b"some text of the file").replace(
                b"some", b"same"
            ),
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                with self.assertRaises((file_archive.ArchiveError, zipfile.BadZipFile)):
                    file_archive.listed(raw)
        with self.assertRaises(file_archive.ArchiveError):
            file_archive.build([])

    def test_one_left_in_the_workspace_is_saved_when_the_turn_ends(self) -> None:
        raw = file_archive.build([("a/b.txt", b"one")])
        found = refused_files.verdict("out.zip", "out.zip", raw)
        self.assertEqual((found.skip, found.preview), (None, b"a/b.txt (3 bytes)"))
        broken = refused_files.verdict("out.zip", "out.zip", b"PK no archive")
        assert broken.refused is not None
        self.assertEqual(broken.refused.code, "artifact_unreadable")


class FileStateTests(unittest.TestCase):
    """One state per file, whatever recorded it."""

    @staticmethod
    def kept(name: str, reason: str, aside: str = "") -> kept_work.Kept:
        digest = hashlib.sha256(name.encode()).hexdigest()
        return kept_work.Kept(
            name, name, digest, "b" * 64, reason, "id-" + name, b"", aside
        )

    def states(self, report: dict[str, Any], **tools: Any) -> dict[str, Any]:
        found = file_states.of(report, SimpleNamespace(**tools))
        self.assertEqual(len({item.name for item in found}), len(found))
        return {item.name: (item.state, item.kept) for item in found}

    def test_each_record_gives_one_state(self) -> None:
        folder = str(uuid4())

        def change(name: str, state: str, reason: str = "") -> dict[str, Any]:
            return dict(
                path=name,
                file_id="id-" + name,
                state=state,
                reason=reason,
                workspace_path=f"{folder}/{name}",
            )

        report = dict(
            changes=[
                change("a.py", "awaiting_approval", "expired"),
                change("b.py", "not_applied", "denied"),
                change("c.py", "not_applied", "turn_time"),
                change("d.py", "applied"),
                change("e.py", "not_applied", "post_failed"),
            ],
            not_saved=[
                dict(path=f"{folder}/a.py", reason="expired"),
                dict(path=f"{folder}/b.py", reason="denied"),
                dict(path=f"{folder}/docs/gone.py", reason="no_base_file"),
            ],
            kept=[
                self.kept("a.py", "expired"),
                self.kept("b.py", "denied"),
                self.kept("old.py", "expired", "changed_since"),
                self.kept("said.py", "denied"),
            ],
        )
        self.assertEqual(
            self.states(
                report,
                not_published=["b.py", "deck.pptx"],
                not_published_why={"deck.pptx": "expired"},
            ),
            {
                "a.py": ("expired", True),
                "b.py": ("declined", True),
                "c.py": ("unasked", False),
                "e.py": ("failed", False),
                "deck.pptx": ("expired", False),
                "docs/gone.py": ("failed", False),
                "old.py": ("changed", True),
            },
        )

    def test_every_state_is_said_with_what_to_do(self) -> None:
        states = {*file_states.STATES.values(), file_states.FAILED}
        for language, words in PLAN_LABELS.items():
            for state in states:
                self.assertIn("{file}", words["unsaved_" + state], language)
            for key, text in words.items():
                if key.startswith(("unsaved_kept", "unsaved_lost")):
                    self.assertIn("Atlas", text, language)

    def test_behind_the_chat_only_kept_work_is_said(self) -> None:
        report = dict(
            not_saved=[dict(path="x.py", reason="no_base_file")],
            kept=[self.kept("a.py", "unattended")],
        )
        tools = SimpleNamespace(approvals_unattended=True)
        said = file_states.lines(report, tools, "o", "p", "en")
        self.assertIn("[a.py](/api/atlas/orgs/o/projects/p/files/id-a.py/content", said)
        self.assertNotIn("x.py", said)

    def test_files_are_named_in_each_form_a_provider_sends(self) -> None:
        self.assertEqual(exact_files.asked('["a", "b"]'), ["a", "b"])
        self.assertEqual(exact_files.asked("a.md"), ["a.md"])
        for wrong in ([], [""], 3, ["a"] * (exact_files.MAX_FILES + 1)):
            with self.assertRaises(ValueError):
                exact_files.asked(wrong)


load_tests = own_tests.only_own(__name__)
