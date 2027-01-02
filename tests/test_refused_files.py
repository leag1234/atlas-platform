"""A file the project would refuse is said while the turn can still correct
it (refused_files.py): by the file tool that wrote it, else before the turn
ends, and in the answer when it stays as it is. The store's own check decides
each time. All names and contents below are invented."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import PurePosixPath
import random
import string
import unittest
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from services.orchestrator import (
    examiner,
    examiner_govern,
    refused_files,
    terminal_client,
    work_save,
)
from services.orchestrator.code_tools import WorkTools
from services.orchestrator.loop import Call, Turn
from services.orchestrator.work_progress import PLAN_LABELS
from services.retrieval import project_files as store
from services.retrieval.project_identity import ProjectError
from patch_changes import listed
from test_examiner_changes import (
    FOLDER,
    OLD,
    RAISED,
    SETTINGS,
    World,
    archive,
    run_turn,
)

TABLE = "subsidies.csv"
EVEN = b"month,amount\nJanuary,600\nJuly,650\n"
UNEVEN = b"month,amount\nJanuary,600\nJuly,650,raised\n"
REMARK = "its rows do not all have the same number of columns (line 3: 3 instead of 2)"
# What the project refuses of a table, and of a drawing a file tool wrote.
BYTES = b"month,amount\nJanuary,600\nJuly \xe9t\xe9,650\n"
REASON = "its text is not UTF-8 (line 3)"
SAIL = "sail.svg"
DRAWN = b"<svg>\n<text>July</text>\n</svg>\n"
OPEN = b"<svg>\n<text>July\n</svg>\n"
MARKUP = "its markup is not well formed (line 3, column 3)"
WRITE_TABLE = Call("t", "write_file", json.dumps({"path": TABLE}))
DRAW = Call("d", "write_file", json.dumps({"path": "map.png"}))


def picture(form: str = "PNG", side: int = 8, noise: bool = False) -> bytes:
    size = (side, side)
    if noise:
        image = Image.frombytes(
            "RGB", size, random.Random(7).randbytes(side * side * 3)
        )
    else:
        image = Image.new("RGB", size, (20, 90, 60))
    out = io.BytesIO()
    image.save(out, form)
    return out.getvalue()


# A picture of about 5 MB, above what a page is given as a preview.
LARGE = picture(side=1300, noise=True)


def blank(side: int) -> bytes:
    """A small file that holds a picture of side x side pixels."""
    out = io.BytesIO()
    Image.new("1", (side, side)).save(out, "PNG")
    return out.getvalue()


# Above the pixels the project opens, and above those Pillow itself opens.
PIXELS, BOMB = blank(7100), blank(13500)

# Files of a turn, with the reason the store gives for refusing each ("": it
# stores the file).
SAMPLES: list[tuple[str, bytes, str]] = [
    ("quota.csv", EVEN, ""),
    ("quoted.csv", b'name,note\n"Orla","two\nlines"\n', ""),
    ("uneven.csv", UNEVEN, ""),
    ("open.csv", b'name,note\nOrla,"never closed\n', ""),
    ("latin.csv", "ville,été\nBrum,3\n".encode("latin-1"), "text_not_utf8"),
    ("notes.md", b"# Notes\n\nThe boathouse opens in May.\n", ""),
    ("notes-latin.md", "# Été\n".encode("latin-1"), "text_not_utf8"),
    ("plain.txt", b"Three oars are missing.\n", ""),
    ("plain-bytes.txt", b"ok\n\xff\xfe", "text_not_utf8"),
    ("page.html", b"<!doctype html><p>Oars</p>", ""),
    ("page-bytes.html", b"<p>\xff</p>", "text_not_utf8"),
    ("sail.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>', ""),
    ("sail-open.svg", b"<svg>\n<g>\n</svg>", "svg_not_well_formed"),
    ("sail-other.svg", b"<html/>", "svg_root_missing"),
    ("sail-type.svg", b"<!DOCTYPE svg><svg/>", "svg_declaration_not_allowed"),
    ("tally.py", b"print(3)\n", ""),
    ("tally-bytes.py", b"# caf\xe9\n", "text_not_utf8"),
    ("data.json", b"{not json}", ""),
    ("map.png", picture(), ""),
    ("map-large.png", LARGE, ""),
    ("map-pixels.png", PIXELS, "image_pixels_limit"),
    ("map-bomb.png", BOMB, "image_pixels_limit"),
    ("map-broken.png", b"not a picture", "invalid_image"),
    ("map-other.png", picture("JPEG"), "format_mismatch"),
    # No known format: kept when they are text by their content.
    ("Makefile", b"all:\n\ttrue\n", ""),
    ("LICENSE", b"Use it as you like.\n", ""),
    (".env.example", b"BOATHOUSE_PORT=8080\n", ""),
    ("chapter.tex", b"\\section{Oars}\n", ""),
    ("run.log", b"\x1b[32mok\x1b[0m\n", ""),
    ("launcher", b"\x7fELF\x00\x01", "unsupported_format"),
    ("launcher-utf8", b"start\x00\x01", "unsupported_format"),
]


def last_said(messages: list[dict[str, Any]]) -> str:
    """What a round of the writer was sent last: the exam may come after it."""
    return "\n".join(str(message["content"]) for message in messages[-2:])


class Accepted(Exception):
    """The store went past every check of the bytes."""


def published(name: str, content: bytes) -> str:
    """The reason the store refuses a new file for when a turn publishes it
    ("" when it accepts it): publish_deliverable itself, its database out."""
    scope = Mock(
        identity=Mock(org="org"),
        project_id="project",
        policy={"quotas": {"upload_bytes": store.UPLOAD_CEILING}},
        project_data={"deliverables_folder_id": "folder"},
    )
    metadata = dict(
        turn_id="r",
        request_id="r",
        expected_parent_revision=1,
        source_version_ids=[],
        path=name,
        strategy="created",
        validation=dict(
            status="passed",
            verifier_exit=0,
            checks=sorted(store.PUBLICATION_CHECKS),
            artifact_sha256=hashlib.sha256(content).hexdigest(),
        ),
    )
    session = dict(id="s", conversation_id="c", base_file_versions=[])
    work = Mock(return_value=Mock(fence=Mock(return_value=(session, None))))
    schedules = Mock(return_value=Mock(binding=Mock(return_value=None)))
    mime = work_save.IMAGE_MIMES.get(PurePosixPath(name).suffix, "text/plain")
    files = store.ProjectFiles(scope)
    with (
        patch("services.retrieval.project_work.Work", work),
        patch("services.retrieval.project_schedules.Schedules", schedules),
        patch.object(files, "upload_folder", return_value={}),
        patch.object(files, "check_sources"),
        patch.object(files, "create_file", side_effect=Accepted),
    ):
        try:
            # A picture comes without a preview: the store makes what it shows.
            text = mime == "text/plain"
            files.publish_deliverable(
                metadata, content, content if text else None, mime if text else None
            )
        except store.ArtifactRefused as refusal:
            return refusal.reason
        except Accepted:
            return ""
    raise AssertionError("neither stored nor refused")


class StoreAgreementTests(unittest.TestCase):
    def test_the_turn_and_the_store_say_the_same_of_every_file(self) -> None:
        for name, content, expected in SAMPLES:
            with self.subTest(name=name):
                found = refused_files.verdict("folder/" + name, name, content)
                refused = found.refused
                self.assertEqual(refused.code if refused else "", expected)
                self.assertEqual(published(name, content), expected)
                # What is refused is never saved, and what is not is.
                self.assertEqual(found.skip is None, not expected)

    def test_the_answer_of_the_store_is_unchanged(self) -> None:
        with self.assertRaises(ProjectError) as caught:
            store.stored_preview(TABLE, BYTES)
        self.assertEqual(caught.exception.status, 422)
        self.assertEqual(caught.exception.body["error"], "invalid_request")
        self.assertEqual(
            caught.exception.body["message"],
            "Artifact verification failed: text_not_utf8",
        )
        with self.assertRaises(ProjectError) as caught:
            store.stored_preview("map.png", LARGE, 1000)
        self.assertEqual(caught.exception.status, 413)
        self.assertEqual(
            caught.exception.body["measurements"],
            [dict(measured=len(LARGE), limit=1000, unit="bytes")],
        )

    def test_what_is_left_out_without_a_word_stays_so(self) -> None:
        for name, content, skip in (
            ("node_modules/a.csv", UNEVEN, "cache"),
            ("a.pyc", b"\x00", "cache"),
            ("empty.csv", b" \n", "empty"),
            ("package/__init__.py", b"", "empty"),
            ("trace.bin", b"\x00\x01", "type"),
            (".coverage", b"SQLite\x00", "type"),
            (".gitkeep", b"", "empty"),
        ):
            with self.subTest(name=name):
                found = refused_files.verdict(name, name, content)
                self.assertEqual((found.skip, found.refused), (skip, None))

    def test_a_text_above_the_limit_of_the_save_says_by_how_much(self) -> None:
        found = refused_files.verdict("log.txt", "log.txt", b"x" * 220001)
        assert found.refused is not None
        self.assertEqual(found.skip, "size")
        self.assertEqual(
            found.refused.reason(),
            "it is too long: 220001 characters, the limit is 220000",
        )

    def test_an_office_file_that_does_not_open_is_said(self) -> None:
        found = refused_files.verdict("book.xlsx", "book.xlsx", b"not a workbook")
        assert found.refused is not None
        self.assertEqual(
            (found.skip, found.refused.code), ("type", "artifact_unreadable")
        )


class ReasonTests(unittest.TestCase):
    def test_a_reason_says_where_the_file_is_wrong(self) -> None:
        def said(name: str, content: bytes) -> str:
            found = refused_files.verdict(name, name, content)
            return found.refused.reason() if found.refused else found.warning

        self.assertEqual(said("a.csv", UNEVEN), REMARK)
        # Blank lines and quoted fields over several lines count as lines.
        self.assertIn(
            "(line 5: 1 instead of 2)", said("a.csv", b'a,b\n\n1,"x\ny"\n9\n')
        )
        many = b"a,b\n" + b"1\n" * 8
        self.assertIn("line 6: 1 instead of 2; 3 more)", said("a.csv", many))
        self.assertIn("from line 2", said("a.csv", b'a,b\n1,"x\n2,y\n'))
        self.assertIn("(line 2)", said("a.md", b"ok\n\xff\n"))
        self.assertIn("(line 3, column 3)", said("a.svg", b"<svg>\n<g>\n</svg>"))
        self.assertEqual(
            said("a.png", b"\0" * (store.UPLOAD_CEILING + 1)),
            "it is too large: 16777217 bytes, the limit is 16777216",
        )
        self.assertEqual(
            said("a.png", PIXELS), "it has too many pixels: the limit is 50000000"
        )

    def test_every_reason_takes_the_same_measures_in_every_language(self) -> None:
        # Every label exists in every language: tests/test_work_plan.py.
        fields = string.Formatter()

        def taken(text: str) -> set[str]:
            return {name for _, name, _, _ in fields.parse(text) if name}

        for code, text in PLAN_LABELS["en"].items():
            if code.startswith("refused_"):
                for words in PLAN_LABELS.values():
                    self.assertEqual(taken(words[code]), taken(text), code)
        said = {code for _, _, code in SAMPLES if code}
        self.assertLessEqual(
            {"refused_" + code for code in said}, set(PLAN_LABELS["en"])
        )

    def test_a_reason_nothing_measured_is_said_by_its_code(self) -> None:
        self.assertEqual(
            refused_files.reason("csv_inconsistent_columns", {}),
            "it could not be stored (csv_inconsistent_columns)",
        )

    def test_a_refusal_only_the_publication_makes_keeps_its_reason(self) -> None:
        refusal = ProjectError(
            413,
            "size_limit",
            "Artifact bytes: measured 90; limit 40",
            measurements=[dict(measured=90, limit=40, unit="bytes")],
        )
        found = refused_files.at_save("w/a.md", "a.md", b"x", refusal)
        self.assertEqual(
            found.reason("de"), "sie ist zu groß: 90 Bytes, die Grenze liegt bei 40"
        )
        named = ProjectError(
            422, "invalid_request", "Artifact verification failed: text_empty"
        )
        self.assertEqual(
            refused_files.at_save("a.md", "a.md", b"", named).code, "text_empty"
        )
        conflict = ProjectError(409, "path_conflict")
        self.assertEqual(
            refused_files.at_save("a.md", "a.md", b"", conflict).code, "path_conflict"
        )


class Desk:
    """The workspace of the turn, as the worker's file tools change it."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.reads = 0

    def metadata(self) -> dict[str, Any]:
        return {"baseline": "b" * 40}

    async def invoke(
        self, action: str, args: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        files = self.world.workspace
        if action == "export":
            return {"changes": listed(self.world.patch()), "archive": archive(files)}
        path = args["path"]
        if action == "read_file_bytes":
            self.reads += 1
            return {"content": base64.b64encode(files[path]).decode()}
        if action == "write_file":
            files[path] = args["content"].encode()
        elif action == "edit_file":
            files[path] = files[path].replace(
                args["old_text"].encode(), args["new_text"].encode(), 1
            )
        else:
            raise AssertionError(action)
        return {"diff": "+", "truncated": False}


@patch.dict(os.environ, {"ATLAS_WORK_SAVE": "1"})
class FileToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.world = World({"old.svg": DRAWN})
        self.desk = Desk(self.world)
        execution = Mock(session=self.world.session, request_id="request")
        execution.check = AsyncMock()
        execution.fence = Mock(return_value={})
        execution.broker = Mock(org="org", project="project")
        execution.broker.public = AsyncMock(side_effect=self.world.public)
        execution.broker.call = AsyncMock(side_effect=self.world.call)
        self.tools = WorkTools(self.desk, execution)  # type: ignore[arg-type]

    async def write(self, name: str, content: bytes) -> dict[str, Any]:
        arguments = {"path": FOLDER + "/" + name, "content": content.decode()}
        return dict(
            await self.tools.execute(Call("w", "write_file", json.dumps(arguments)), 30)
        )

    async def edit(self, name: str, old: str, new: str) -> dict[str, Any]:
        arguments = {"path": FOLDER + "/" + name, "old_text": old, "new_text": new}
        return dict(
            await self.tools.execute(Call("e", "edit_file", json.dumps(arguments)), 30)
        )

    async def left(self) -> work_save.TurnFiles:
        return await work_save.turn_files(
            self.tools.execution, self.desk, self.tools, []
        )

    async def test_a_written_file_is_noted_then_corrected(self) -> None:
        result = await self.write(SAIL, OPEN)
        # Written, and said: no failure.
        self.assertNotIn("error", result)
        self.assertEqual(self.world.workspace[FOLDER + "/" + SAIL], OPEN)
        self.assertIn(MARKUP, result["note"])
        self.assertEqual(self.tools.validation_failures, {})
        self.assertEqual([item.name for item in (await self.left()).refused], [SAIL])
        # Said once: the end of the turn does not say it again.
        self.assertIsNone(
            refused_files.hand_back(self.tools, (await self.left()).refused)
        )
        self.assertNotIn("note", await self.edit(SAIL, "July", "July</text>"))
        found = await self.left()
        self.assertEqual([name for _, name, _ in found.new], [SAIL])
        self.assertEqual(found.refused, [])

    async def test_an_edit_that_breaks_a_file_is_noted(self) -> None:
        self.assertNotIn("note", await self.write(SAIL, DRAWN))
        result = await self.edit(SAIL, "</text>", "")
        self.assertIn(MARKUP, result["note"])

    async def test_a_file_the_project_stores_changes_nothing(self) -> None:
        for name, content in ((SAIL, DRAWN), ("tally.py", b"print(3)\n")):
            self.assertEqual(
                await self.write(name, content), {"diff": "+", "truncated": False}
            )
        self.assertNotIn("note", await self.edit("tally.py", "3", "4"))
        # A source file edited is not read back: nothing there can be refused.
        self.assertEqual(self.desk.reads, 0)

    async def test_a_new_version_of_a_project_file_is_not_noted(self) -> None:
        # The store keeps a new version of a file whatever it holds.
        self.assertNotIn("note", await self.write("old.svg", OPEN))
        self.assertEqual((await self.left()).refused, [])

    async def test_a_check_that_fails_never_fails_the_tool(self) -> None:
        with (
            patch.object(refused_files, "verdict", side_effect=RuntimeError),
            self.assertLogs("services.orchestrator.refused_files", "WARNING"),
        ):
            self.assertNotIn("error", await self.write(SAIL, OPEN))

    async def test_a_turn_without_the_save_says_nothing(self) -> None:
        with patch.dict(os.environ, {"ATLAS_WORK_SAVE": "0"}):
            self.assertNotIn("note", await self.write(SAIL, OPEN))
            self.assertEqual(
                (await refused_files.at_final(self.tools, "", ["x"], 60))[0], None
            )

    async def test_the_log_and_the_report_name_the_reason(self) -> None:
        await self.write(SAIL, OPEN)
        publish = AsyncMock()
        with (
            patch.object(terminal_client.ProjectPublisher, "publish", publish),
            self.assertLogs("services.orchestrator.work_save", "WARNING") as logs,
        ):
            report = await work_save.save_turn_files(
                self.tools.execution, self.desk, self.tools, [], "done"
            )
        publish.assert_not_awaited()
        self.assertIn("refused: svg_not_well_formed", "\n".join(logs.output))
        self.assertEqual(
            refused_files.lines(report, self.tools, "fr"),
            f"\n\nNon enregistré :\n- `{SAIL}`: son balisage est mal formé "
            "(ligne 3, colonne 3)",
        )

    async def test_a_table_that_is_not_regular_is_stored_with_a_remark(self) -> None:
        for name in (TABLE, "old.svg.csv"):
            result = await self.write(name, UNEVEN)
            self.assertIn("will store it as it is; " + REMARK, result["note"])
        found = await self.left()
        self.assertEqual(found.refused, [])
        self.assertIn((FOLDER + "/" + TABLE, TABLE, UNEVEN), found.new)
        self.assertNotIn("note", await self.edit(TABLE, ",raised", ""))

    async def test_a_binary_file_without_a_type_is_said_not_sent_back(self) -> None:
        self.world.workspace[FOLDER + "/launcher"] = b"\x7fELF\x00\x01"
        found = await self.left()
        self.assertEqual([item.code for item in found.refused], ["unsupported_format"])
        # Nothing in it can be corrected.
        self.assertIsNone(refused_files.hand_back(self.tools, found.refused))
        self.assertIn(
            "`launcher`: files of this type are not stored",
            refused_files.lines({"refused": found.refused}, self.tools, "en"),
        )

    async def test_what_a_tool_keeps_for_itself_stays_out(self) -> None:
        files = self.world.workspace
        files[FOLDER + "/target/CACHEDIR.TAG"] = b"Signature: 8a477f597d28d172\n"
        files[FOLDER + "/target/debug/build.txt"] = b"built\n"
        files[FOLDER + "/env/pyvenv.cfg"] = b"home = /usr/bin\n"
        files[FOLDER + "/env/lib/METADATA"] = b"Name: oars\n"
        files[FOLDER + "/LICENSE"] = b"Use it as you like.\n"
        self.assertEqual([name for _, name, _ in (await self.left()).new], ["LICENSE"])


class TurnTests(unittest.IsolatedAsyncioTestCase):
    """A file no file tool noted (the harness writes it as a command would)."""

    async def test_it_is_said_before_the_end_then_corrected_and_saved(self) -> None:
        for setting in ("govern", "shadow", ""):
            with self.subTest(setting=setting):
                outcome = await run_turn(
                    setting,
                    [
                        Turn("", (WRITE_TABLE,)),
                        Turn("Here is the table."),
                        Turn("", (WRITE_TABLE,)),
                        Turn("Corrected."),
                    ],
                    project={SETTINGS: OLD},
                    edits=[BYTES, EVEN],
                )
                handed = last_said(outcome.rounds[2])
                self.assertIn(f"- {FOLDER}/{TABLE}: {REASON}", handed)
                self.assertEqual(len(outcome.rounds), 4)
                self.assertEqual(outcome.world.published, [(TABLE, EVEN, False)])
                self.assertNotIn("Not saved", outcome.item.reponse)
                if setting == "govern":
                    # Nothing was spent on judging the version refused.
                    self.assertEqual(len(outcome.calls(examiner.GRADE_SYS)), 1)
                    self.assertEqual(outcome.stored[0]["state"], "proven")
                    self.assertEqual(outcome.stored[0]["refused"], [])

    async def test_left_as_it_is_the_answer_and_the_evidence_say_why(self) -> None:
        outcome = await run_turn(
            "govern",
            [Turn("", (WRITE_TABLE,)), *[Turn("Here is the table.")] * 4],
            project={SETTINGS: OLD},
            edits=[BYTES],
            lang="fr",
        )
        self.assertEqual(outcome.world.published, [])
        self.assertIn(
            f"- `{TABLE}`: son texte n’est pas en UTF-8 (ligne 3)",
            outcome.item.reponse,
        )
        # Said once as such, then with the checks that fail because of it.
        asked = [last_said(messages) for messages in outcome.rounds[2:]]
        self.assertEqual(sum("The turn is about to end" in text for text in asked), 1)
        self.assertIn(RAISED, asked[1])
        self.assertIn(REASON, asked[1])
        self.assertIn("refuses to store it as it is", asked[1])
        stored = outcome.stored[0]
        self.assertEqual(stored["state"], "failed")
        for verdict in stored["verdicts"]:
            self.assertEqual(verdict["status"], "failed")
            self.assertIn(REASON, verdict["evidence"])
        self.assertEqual(stored["refused"], [{"name": TABLE, "reason": REASON}])
        self.assertEqual(outcome.item.state, "failed")

    async def test_beside_a_delivered_file_it_is_not_counted_as_delivered(self) -> None:
        note = Call("n", "write_file", json.dumps({"path": "note.md"}))
        outcome = await run_turn(
            "govern",
            [Turn("", (WRITE_TABLE, note)), *[Turn("Here it is.")] * 4],
            project={SETTINGS: OLD},
            edits=[BYTES, b"# Note\n\nSee the table: 600.\n"],
        )
        observed = outcome.observed()
        self.assertTrue(observed)
        for observation in observed:
            self.assertIn("DELIVERED: 1 file(s): ['note.md']", observation)
            self.assertIn("WRITTEN BUT NOT DELIVERED", observation)
            self.assertIn(f"- {TABLE}: {REASON}", observation)
            self.assertNotIn("January,600", observation)
        # The save meets the same refusal: the examination made still stands.
        self.assertEqual(len(observed), 1)
        self.assertEqual(outcome.item.state, "done")
        given = outcome.reply()
        self.assertEqual(given["delivered_files"], ["note.md"])
        self.assertEqual(given["written_but_could_not_be_stored"], {TABLE: REASON})
        self.assertIn(f"Not saved:\n- `{TABLE}`: {REASON}", outcome.item.reponse)

    async def test_without_an_examiner_the_answer_says_why(self) -> None:
        outcome = await run_turn(
            "",
            [Turn("", (WRITE_TABLE,)), Turn("Here is the table."), Turn("As asked.")],
            project={SETTINGS: OLD},
            edits=[BYTES],
        )
        self.assertEqual(len(outcome.rounds), 3)
        self.assertIn(f"Not saved:\n- `{TABLE}`: {REASON}", outcome.item.reponse)

    async def test_a_picture_of_too_many_pixels_is_said_with_the_limit(self) -> None:
        outcome = await run_turn(
            "",
            [Turn("", (DRAW,)), Turn("Here is the map."), Turn("It stays so.")],
            project={SETTINGS: OLD},
            edits=[BOMB],
        )
        reason = "it has too many pixels: the limit is 50000000"
        self.assertIn(reason, last_said(outcome.rounds[2]))
        self.assertIn(f"- `map.png`: {reason}", outcome.item.reponse)

    async def test_a_large_picture_is_put_back_after_a_worse_repair(self) -> None:
        def judge(observation: str) -> dict[str, str]:
            large = "1300 x 1300" in observation
            return {"C1": "failed", "C2": "proven" if large else "failed"}

        outcome = await run_turn(
            "govern",
            [
                Turn("", (DRAW,)),
                Turn("Here is the map."),
                Turn("", (DRAW,)),
                *[Turn("Drawn again.")] * 3,
            ],
            project={SETTINGS: OLD},
            edits=[LARGE, picture()],
            judge=judge,
        )
        # The map drawn again is worse: the first one is what the person gets,
        # whatever its size, byte for byte.
        self.assertEqual(outcome.world.published, [("map.png", LARGE, False)])
        self.assertEqual(outcome.stored[0]["restored"], ["map.png"])
        self.assertEqual(outcome.stored[0]["not_restored"], [])
        self.assertNotIn("Not saved", outcome.item.reponse)

    async def test_the_examiner_is_told_what_looks_wrong_in_a_table(self) -> None:
        outcome = await run_turn(
            "govern",
            [Turn("", (WRITE_TABLE,)), Turn("Here is the table.")],
            project={SETTINGS: OLD},
            edits=[UNEVEN],
        )
        (observation,) = outcome.observed()
        self.assertIn("DELIVERED: 1 file(s): ['subsidies.csv']", observation)
        self.assertIn("DELIVERED AS IT IS, WITH A REMARK", observation)
        self.assertIn(f"- {TABLE}: {REMARK}", observation)
        # A remark sends nothing back: the examiner found nothing wrong.
        self.assertEqual(len(outcome.rounds), 2)
        self.assertEqual(outcome.world.published, [(TABLE, UNEVEN, False)])

    async def test_a_turn_that_cannot_pay_a_correction_still_says_why(self) -> None:
        for setting in ("govern", ""):
            with (
                self.subTest(setting=setting),
                patch(
                    "services.orchestrator.tool_failures.round_affordable",
                    return_value=False,
                ),
            ):
                outcome = await run_turn(
                    setting,
                    [Turn("", (WRITE_TABLE,)), Turn("Here is the table.")],
                    project={SETTINGS: OLD},
                    edits=[BYTES],
                )
                self.assertEqual(len(outcome.rounds), 2)
                self.assertIn(f"- `{TABLE}`: {REASON}", outcome.item.reponse)

    async def test_a_stopped_turn_says_why_too(self) -> None:
        outcome = await run_turn(
            "",
            [Turn("", (WRITE_TABLE,))],
            project={SETTINGS: OLD},
            edits=[BYTES],
            stop="wall_clock_limit",
        )
        self.assertIn(f"- `{TABLE}`: {REASON}", outcome.item.reponse)

    async def test_a_repair_the_project_refuses_gives_way_to_the_version_before(
        self,
    ) -> None:
        # The first version misses a check; its repair is refused, and stays.
        first = EVEN.replace(b"650", b"605")
        outcome = await run_turn(
            "govern",
            [
                Turn("", (WRITE_TABLE,)),
                Turn("Here is the table."),
                Turn("", (WRITE_TABLE,)),
                *[Turn("Corrected.")] * 4,
            ],
            project={SETTINGS: OLD},
            edits=[first, BYTES],
        )
        self.assertEqual(outcome.world.published, [(TABLE, first, False)])
        self.assertEqual(outcome.stored[0]["restored"], [TABLE])
        self.assertNotIn("Not saved", outcome.item.reponse)


class ExaminedTests(unittest.TestCase):
    def test_a_refused_version_is_never_put_back(self) -> None:
        def examined(*files: examiner.Delivered) -> examiner_govern.Examined:
            return examiner_govern.Examined(
                examiner.Result("failed"),
                list(files),
                examiner_govern.key_of(files),
                0,
            )

        refused = examiner.Delivered(TABLE, BYTES, 1, examiner.REFUSED, REASON)
        stored = examiner.Delivered(TABLE, EVEN, 1)
        put_back = examiner_govern.Governed._to_put_back
        self.assertEqual(put_back(examined(refused), examined(stored)), [])
        self.assertEqual(put_back(examined(stored), examined(refused)), [stored])
        self.assertFalse(examiner_govern.usable(examined(refused)))
        # The same bytes, once refused, are not the version delivered.
        self.assertNotEqual(
            examiner_govern.key_of([refused]),
            examiner_govern.key_of([examiner.Delivered(TABLE, BYTES, 1)]),
        )

    def test_only_a_failed_check_about_the_file_gets_the_reason(self) -> None:
        checks = [
            examiner.Check("C1", f"{TABLE} lists July"),
            examiner.Check("C2", "The note is dated"),
            examiner.Check("C3", f"{TABLE} is named in the note"),
        ]
        verdicts = [
            examiner.Verdict("C1", "failed", "No such file."),
            examiner.Verdict("C2", "failed", "No date."),
            examiner.Verdict("C3", "proven", "Named."),
        ]
        examiner.with_refusals(examiner.Exam(checks), verdicts, {TABLE: REASON})
        self.assertIn(REASON, verdicts[0].evidence)
        self.assertEqual(verdicts[1].evidence, "No date.")
        self.assertEqual(verdicts[2].evidence, "Named.")


if __name__ == "__main__":
    unittest.main()
