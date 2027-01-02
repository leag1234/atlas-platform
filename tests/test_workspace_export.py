"""What a turn hands over of its workspace, on real folders and real Git."""

from __future__ import annotations

import base64
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
from typing import Any
import unittest

from services.orchestrator import code_worker
from services.orchestrator.work_remote_tools import snapshot
from services.orchestrator.work_save import INSTALLED, SOURCES, archive_files, changed

SAVE: dict[str, Any] = {"without": INSTALLED}


def git(folder: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
        cwd=folder,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


class ExportTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        git(self.root, "init", "-q")
        self.write("orchard/notes.txt", b"apples\n")
        self.write("orchard/old.txt", b"pears\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "start")
        self.baseline = git(self.root, "rev-parse", "HEAD")

    def write(self, name: str, content: bytes = b"new\n") -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def export(self, asked: dict[str, Any] = SAVE) -> dict[str, Any]:
        return code_worker.perform(
            self.root, "export", {"baseline": self.baseline, **asked}
        )

    def saved(self) -> tuple[list[str], list[str]]:
        """New and modified paths, the same when the work is saved again."""
        first, second = self.export(), self.export()
        self.assertEqual(first["changes"], second["changes"])
        new, modified, _ = changed(second)
        kept = archive_files(base64.b64decode(second["archive"]))
        self.assertEqual([p for p in new if p[-1] != "/" and p not in kept], [])
        return new, modified

    def test_a_name_with_spaces_or_accents_is_a_file_like_another(self) -> None:
        names = ["orchard/my report (v2).txt", "orchard/été à Köln.txt", "リンゴ.csv"]
        for name in names:
            self.write(name)
        self.write("orchard/notes.txt", b"apples, plums\n")
        self.assertEqual(self.saved(), (names, ["orchard/notes.txt"]))

    def test_a_file_in_an_older_encoding_loses_nothing(self) -> None:
        content = "récolte;12\n".encode("latin-1")
        self.write("orchard/harvest.csv", content)
        self.write("orchard/plain.txt")
        new, _ = self.saved()
        self.assertEqual(new, ["orchard/harvest.csv", "orchard/plain.txt"])
        patch = self.export()["patch"].encode("utf-8", "surrogateescape")
        self.assertIn(content, patch)

    def test_a_removed_and_a_renamed_file_are_told_apart(self) -> None:
        os.rename(self.root / "orchard/old.txt", self.root / "orchard/kept.txt")
        self.assertEqual(self.saved(), (["orchard/kept.txt"], ["orchard/old.txt"]))

    def test_a_repository_in_the_folder_never_stops_the_save(self) -> None:
        for commit in (False, True):
            with self.subTest(commit=commit):
                self.write("tool/main.py")
                git(self.root / "tool", "init", "-q")
                if commit:
                    git(self.root / "tool", "add", "-A")
                    git(self.root / "tool", "commit", "-qm", "one")
                self.write("tool/node_modules/part/index.js")
                self.write("plain.txt")
                self.assertEqual(self.saved(), (["plain.txt", "tool/"], []))

    def test_a_folder_of_the_project_made_a_repository_is_still_followed(self) -> None:
        git(self.root / "orchard", "init", "-q")
        self.write("orchard/notes.txt", b"plums\n")
        self.write("orchard/more.txt")
        self.assertEqual(self.saved(), (["orchard/more.txt"], ["orchard/notes.txt"]))

    def test_sources_go_without_installed_packages_and_their_links(self) -> None:
        self.write("orchard/node_modules/tool/cli.js")
        links = self.root / "orchard/node_modules/.bin"
        links.mkdir()
        (links / "tool").symlink_to("../tool/cli.js")
        self.write("orchard/main.js")
        raw = base64.b64decode(self.export(SOURCES)["archive"])
        names = [name for name in archive_files(raw) if not name.startswith(".git/")]
        self.assertEqual(
            sorted(names), ["orchard/main.js", "orchard/notes.txt", "orchard/old.txt"]
        )
        self.assertIn(b"main.js", snapshot(raw, "orchard", 10_000_000))

    def test_sources_keep_a_folder_the_project_holds_itself(self) -> None:
        self.write("orchard/node_modules/own/index.js")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "own")
        self.baseline = git(self.root, "rev-parse", "HEAD")
        raw = base64.b64decode(self.export(SOURCES)["archive"])
        self.assertIn("orchard/node_modules/own/index.js", archive_files(raw))

    def test_a_link_of_the_sources_is_named_not_dropped(self) -> None:
        (self.root / "orchard/latest").symlink_to("notes.txt")
        with self.assertRaisesRegex(ValueError, "links.*: orchard/latest"):
            self.export(SOURCES)
        self.assertEqual(self.export()["changes"][0]["path"], "orchard/latest")

    def test_the_history_of_a_copied_repository_is_not_sent_to_a_machine(self) -> None:
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as archive:
            for name in ("tool/main.py", "tool/.git/config"):
                entry = tarfile.TarInfo(name)
                archive.addfile(entry, io.BytesIO())
        sent = snapshot(raw.getvalue(), None, 1000)
        self.assertIn(b"tool/main.py", sent)
        self.assertNotIn(b".git", sent)


if __name__ == "__main__":
    unittest.main()
