"""Image files are deliverables of their own (owner decision 2026-12-27).

An image a command built in the workspace, or a picture make_pictures drew,
is published with publish_document like any file: read and measured by code,
checked against the request, delivered with its preview. Everything a turn
made is saved at its end, of a stopped turn too; no rule guesses which file
is the deliverable. Every case is invented.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest import mock
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from PIL import Image, ImageDraw

from services.orchestrator import (
    image_deliverables,
    project_document_tools,
    terminal_client,
    work_pictures,
    work_save,
)
from services.orchestrator.image_deliverables import ImageError, inspect

ORG, PROJECT = str(uuid4()), str(uuid4())


def picture(
    size: tuple[int, int] = (400, 600), kind: str = "PNG", flat: bool = False
) -> bytes:
    image = Image.new("RGB", size, (240, 236, 220))
    if not flat:
        draw = ImageDraw.Draw(image)
        draw.ellipse((40, 60, size[0] - 40, size[1] // 2), fill=(30, 90, 160))
        draw.rectangle(
            (10, size[1] - 80, size[0] - 10, size[1] - 20), fill=(200, 60, 40)
        )
    out = io.BytesIO()
    image.save(out, kind)
    return out.getvalue()


SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="300">'
    '<rect width="200" height="300" fill="#fed"/><text x="20" y="40">Lantern fair</text>'
    "</svg>"
)


class Workspace:
    """The worker as publish_document reads and make_pictures writes it."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = dict(files or {})
        self.written: dict[str, bytes] = {}

    async def invoke(
        self, action: str, args: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        assert action == "read_file_bytes", action
        if args["path"] not in self.files:
            return {"error": "file_not_found"}
        return {"content": base64.b64encode(self.files[args["path"]]).decode()}

    async def write_bytes(self, path: str, content: bytes, timeout: float) -> int:
        self.written[path] = content
        return len(content)


class Publisher:
    """The project store's publication, with the receipt it returns."""

    calls: list[dict[str, Any]] = []

    def __init__(self, execution: Any) -> None:
        self.execution = execution

    async def publish(
        self,
        document: Any,
        name: str,
        strategy: str,
        versions: list[str],
        revision: Any,
        key: str,
        timeout: float,
        **_: Any,
    ) -> dict[str, Any]:
        Publisher.calls.append(
            dict(name=name, content=document.content, preview=document.preview)
        )
        identifier = str(uuid4())
        sha = hashlib.sha256(document.content).hexdigest()
        suffix = name.rsplit(".", 1)[-1]
        return dict(
            id=identifier,
            file_version_id=str(uuid4()),
            org_id=ORG,
            project_id=PROJECT,
            sha256=sha,
            mime="image/svg+xml" if suffix == "svg" else f"image/{suffix}",
            download_route=(
                f"/api/atlas/orgs/{ORG}/projects/{PROJECT}/deliverables/"
                f"{identifier}/download"
            ),
            validation=dict(status="passed", verifier_exit=0, artifact_sha256=sha),
        )


def work_tools(workspace: Workspace, **fields: Any) -> SimpleNamespace:
    async def public(method: str, path: str, **_: Any) -> tuple[int, Any]:
        if path == "":
            return 200, {"deliverables_folder_id": "folder-1"}
        return 200, {"items": [{"id": "folder-1", "revision": 3}]}

    execution = SimpleNamespace(
        check=AsyncMock(),
        broker=SimpleNamespace(public=public, org=ORG, project=PROJECT),
    )
    return SimpleNamespace(
        execution=execution,
        workspace=workspace,
        deliverables=[],
        not_published=[],
        requested_suffix=None,
        numbered_copies=False,
        **fields,
    )


class Publication(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        Publisher.calls = []
        for target, value in (
            (patch.object(terminal_client, "ProjectPublisher", Publisher), None),
            (
                patch(
                    "services.orchestrator.work_save.project_file_paths",
                    AsyncMock(return_value={}),
                ),
                None,
            ),
        ):
            target.start()
            self.addCleanup(target.stop)

    async def publish(self, tools: Any, **value: Any) -> dict[str, Any]:
        return await project_document_tools.execute(
            tools, "publish_document", json.dumps(dict(sources=[], **value)), 60
        )

    async def test_a_png_built_in_the_workspace_is_an_image_deliverable(self) -> None:
        raw = picture()
        tools = work_tools(Workspace({"out/harbour-poster.png": raw}))
        result = await self.publish(tools, path="/workspace/out/harbour-poster.png")
        self.assertEqual(Publisher.calls[0]["name"], "out/harbour-poster.png")
        # The bytes built, byte for byte, and the image is its own preview.
        self.assertEqual(Publisher.calls[0]["content"], raw)
        self.assertEqual(Publisher.calls[0]["preview"], raw)
        self.assertEqual(result["image"]["width_pixels"], 400)
        self.assertEqual(result["image"]["aspect_ratio"], "2:3 (width:height)")
        self.assertIn("portrait", result["image"]["orientation"])
        self.assertEqual(tools.deliverables, [result["deliverable"]])
        self.assertIn("/preview", result["text"])
        # Delivered once: the end of the turn does not save it again.
        self.assertTrue(work_save.published_here(tools, "out/harbour-poster.png", raw))

    async def test_an_svg_written_in_the_workspace_is_published_by_its_path(
        self,
    ) -> None:
        tools = work_tools(Workspace({"lantern.svg": SVG.encode()}))
        result = await self.publish(tools, path="lantern.svg")
        self.assertEqual(Publisher.calls[0]["content"], SVG.encode())
        self.assertEqual(result["deliverable"]["mime"], "image/svg+xml")
        self.assertTrue(work_save.published_here(tools, "lantern.svg", SVG.encode()))

    async def test_a_corrupt_png_is_refused_with_what_to_do(self) -> None:
        tools = work_tools(Workspace({"tide-chart.png": picture()[:120]}))
        with self.assertRaises(ValueError) as refused:
            await self.publish(tools, path="tide-chart.png")
        text = str(refused.exception)
        self.assertTrue(text.startswith("invalid_image: tide-chart.png"), text)
        self.assertIn("save it again", text.lower())
        self.assertEqual(Publisher.calls, [])

    async def test_a_jpeg_named_png_names_the_suffix_it_needs(self) -> None:
        tools = work_tools(Workspace({"orchard.png": picture(kind="JPEG")}))
        with self.assertRaises(ValueError) as refused:
            await self.publish(tools, path="orchard.png")
        self.assertIn("image_format_mismatch", str(refused.exception))
        self.assertIn(".jpg", str(refused.exception))

    async def test_a_missing_workspace_file_says_how_to_build_it(self) -> None:
        tools = work_tools(Workspace())
        with self.assertRaises(ValueError) as refused:
            await self.publish(tools, path="glacier.webp")
        self.assertIn("workspace_file_missing", str(refused.exception))

    async def test_a_blank_render_is_refused_once_then_delivered_with_its_gap(
        self,
    ) -> None:
        blank = picture(flat=True)
        tools = work_tools(
            Workspace({"cover.png": blank}),
            deliverable_refused=False,
            pictures_pending=[],
        )
        with self.assertRaises(ValueError) as refused:
            await self.publish(tools, path="cover.png")
        self.assertIn("one flat colour", str(refused.exception))
        with patch.dict(os.environ, {"ATLAS_INVISIBLE_REVIEW": "off"}):
            result = await self.publish(tools, path="cover.png")
        self.assertIn("one flat colour", result["note"])
        self.assertEqual(result["verification"]["status"], "failed")
        self.assertTrue(tools.file_unverified)

    async def test_a_drawn_picture_is_published_as_a_file_by_its_reference(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with patch.dict(os.environ, {"ATLAS_WORK_PICTURE_DIR": folder}):
                tools = work_tools(Workspace(), picture_scope="scope|conversation-7")
                drawn = picture((512, 512))
                conversation = work_pictures.conversation_dir(tools)
                assert conversation is not None
                reference = work_pictures._save(
                    conversation,
                    "key",
                    "Lighthouse at dusk",
                    work_pictures._jpeg(base64.b64encode(drawn).decode()),
                    "matches",
                    drawn,
                )
                result = await self.publish(
                    tools,
                    path="panel-1.webp",
                    content=f"![Lighthouse at dusk]({reference})",
                    title="ignored for an image",
                )
                published = Publisher.calls[0]["content"]
                with Image.open(io.BytesIO(published)) as image:
                    self.assertEqual(image.format, "WEBP")
                    # The size it was drawn at, not the documents' JPEG.
                    self.assertEqual(image.size, (512, 512))
                self.assertEqual(result["image"]["format"], "WEBP image file")
                # Not in the workspace: nothing for the end of the turn.
                self.assertFalse(getattr(tools, "published_workspace_files", {}))

    async def test_content_that_is_no_picture_reference_is_refused_by_name(
        self,
    ) -> None:
        tools = work_tools(Workspace())
        with self.assertRaises(ValueError) as refused:
            await self.publish(tools, path="mascot.png", content="A smiling fox")
        self.assertIn("image_content", str(refused.exception))


class Review(unittest.IsolatedAsyncioTestCase):
    def tools(self, strict: bool = False) -> SimpleNamespace:
        return SimpleNamespace(
            check_model=SimpleNamespace(
                profile="atlas-test", strict=strict, spent=Decimal(0)
            ),
            request_text="A vertical poster for a night market, delivered as PNG",
            earlier_requests=[],
            deliverable_checks=0,
        )

    async def test_the_check_looks_at_the_picture_with_its_measures(self) -> None:
        raw = picture((600, 400))
        facts = inspect(raw, ".png", "market.png")
        seen: list[dict[str, Any]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            seen.append(payload)
            return {
                "text": json.dumps(
                    {"gaps": [{"gap": "the poster is horizontal", "missing": ""}]}
                ),
                "cost_eur": "0.001",
            }

        with patch(
            "services.orchestrator.work_pictures.plan_profiles", return_value=[]
        ):
            outcome = await image_deliverables.review(
                self.tools(), facts, raw, 30, complete=complete
            )
        self.assertTrue(outcome.checked)
        self.assertEqual(outcome.gaps, ["the poster is horizontal"])
        content = seen[0]["messages"][1]["content"]
        self.assertEqual(content[1]["type"], "image_url")
        self.assertIn('"orientation": "landscape (horizontal)"', content[0]["text"])

    async def test_strict_privacy_sends_no_picture_out(self) -> None:
        raw = picture()
        complete = AsyncMock()
        outcome = await image_deliverables.review(
            self.tools(strict=True),
            inspect(raw, ".png", "market.png"),
            raw,
            30,
            complete=complete,
        )
        complete.assert_not_awaited()
        self.assertFalse(outcome.checked)

    def test_aspect_ratio_in_small_terms(self) -> None:
        self.assertEqual(image_deliverables.ratio(1024, 1536), "2:3")
        self.assertEqual(image_deliverables.ratio(1920, 1080), "16:9")
        self.assertEqual(image_deliverables.ratio(700, 700), "1:1")

    def test_an_oversized_file_is_refused_before_decoding(self) -> None:
        with self.assertRaises(ImageError) as refused:
            inspect(b"\x89PNG" + b"0" * (16 * 1024 * 1024 + 1), ".png", "huge.png")
        self.assertIn("image_size_limit", str(refused.exception))


class MakePicturesArguments(unittest.TestCase):
    def test_a_validation_error_states_the_expected_schema(self) -> None:
        arguments = json.dumps(
            {
                "items": [{"label": "Panel one", "description": "A cat", "panel": 1}],
                "layout": "three panels in a row",
                "aspect_ratio": "3:1",
            }
        )
        with self.assertRaises(ValueError) as refused:
            work_pictures.arguments_of(arguments)
        text = str(refused.exception)
        self.assertTrue(text.startswith("invalid_arguments: "))
        self.assertIn("make_pictures takes exactly these fields", text)
        self.assertIn("1 to 16", text)
        self.assertIn("unknown field", text)
        self.assertNotIn("pydantic", text.lower())
        self.assertNotIn("validation error for", text.lower())

    def test_the_description_says_pictures_can_be_image_files(self) -> None:
        self.assertIn("image files of their own", work_pictures.DESCRIPTION)
        self.assertIn("workspace_path", work_pictures.DESCRIPTION)


class PicturesInTheWorkspace(unittest.IsolatedAsyncioTestCase):
    async def test_drawn_pictures_are_saved_in_the_workspace_to_compose(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with patch.dict(os.environ, {"ATLAS_WORK_PICTURE_DIR": folder}):
                workspace = Workspace()
                tools = SimpleNamespace(
                    picture_scope="scope|conversation-9", workspace=workspace
                )
                conversation = work_pictures.conversation_dir(tools)
                assert conversation is not None
                drawn = picture((300, 300))
                reference = work_pictures._save(
                    conversation,
                    "key",
                    "Kite",
                    work_pictures._jpeg(base64.b64encode(drawn).decode()),
                    "matches",
                    drawn,
                )
                pictures = [dict(label="Kite", reference=reference)]
                await work_pictures.workspace_copies(
                    tools, pictures, asyncio.get_running_loop().time() + 60
                )
        path = f"pictures/{reference}.png"
        self.assertEqual(pictures[0]["workspace_path"], path)
        self.assertEqual(workspace.written[path], drawn)


def patch_of(paths: list[str]) -> str:
    return "".join(
        f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
        f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+x\n"
        for path in paths
    )


class EndOfTurn(unittest.IsolatedAsyncioTestCase):
    """work_save: everything the turn made is delivered, never sorted by a guess."""

    def setUp(self) -> None:
        from test_work_save import FakeExecution, FakePublisher

        FakePublisher.instances = []
        self.publisher = FakePublisher
        self.execution = FakeExecution()
        environment = mock.patch.dict(os.environ, {"ATLAS_WORK_SAVE": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        publisher = mock.patch.object(
            terminal_client, "ProjectPublisher", FakePublisher
        )
        publisher.start()
        self.addCleanup(publisher.stop)

    def tools(self, **fields: Any) -> SimpleNamespace:
        values: dict[str, Any] = dict(
            deliverables=[],
            check_model=SimpleNamespace(file_requested=True),
            request_text="Make a vertical poster for the harbour festival",
            requested_suffix=None,
        )
        values.update(fields)
        return SimpleNamespace(**values)

    async def saved(
        self, files: dict[str, bytes], tools: Any, state: str = "done"
    ) -> tuple[list[str], dict[str, str]]:
        from test_work_save import FakeWorkspace

        workspace = FakeWorkspace(patch_of(list(files)), files)
        report = await work_save.save_turn_files(
            self.execution, workspace, tools, [], state
        )
        return (
            [entry["path"] for entry in report["saved"]],
            {entry["path"]: entry["reason"] for entry in report["skipped"]},
        )

    async def test_a_published_poster_is_not_saved_twice_and_nothing_is_held_back(
        self,
    ) -> None:
        poster, render = picture(), picture(flat=True)
        files = {
            "poster.png": poster,
            "test_white.png": render,
            "make_poster.py": b"print('drawn')\n",
        }
        tools = self.tools(
            published_workspace_files={
                "poster.png": hashlib.sha256(poster).hexdigest()
            },
        )
        saved, skipped = await self.saved(files, tools)
        self.assertEqual(sorted(saved), ["make_poster.py", "test_white.png"])
        self.assertEqual(skipped["poster.png"], "published")

    async def test_a_code_project_that_asks_for_a_data_file_keeps_its_sources(
        self,
    ) -> None:
        # Production 385: the request named a data file, the turn stopped, and
        # the sources were held back as working files. Invented project.
        files = {
            "beehive/cli.py": b"print('hives')\n",
            "beehive/ledger.py": b"HIVES = 4\n",
            "beehive/data/hives.csv": b"hive,frames\nnorth,8\n",
            "beehive/tests/test_ledger.py": b"def test_hives():\n    assert True\n",
        }
        for state in ("done", "failed"):
            with self.subTest(state=state):
                self.publisher.instances = []
                tools = self.tools(
                    request_text="Build a small hive ledger with a CSV file of hives",
                    requested_suffix=".csv",
                )
                saved, skipped = await self.saved(dict(files), tools, state=state)
                self.assertEqual(sorted(saved), sorted(files))
                self.assertEqual(skipped, {})

    async def test_a_stopped_turn_delivers_what_it_made(self) -> None:
        files = {"comic-strip.png": picture((900, 300)), "panel-test.png": picture()}
        saved, skipped = await self.saved(files, self.tools(), state="failed")
        self.assertEqual(sorted(saved), ["comic-strip.png", "panel-test.png"])
        self.assertEqual(skipped, {})

    async def test_picture_copies_stay_back_when_the_turn_built_something(self) -> None:
        files = {
            "pictures/picture-0123456789ab.png": picture(),
            "strip.png": picture((900, 300)),
        }
        tools = self.tools(picture_copies={"pictures/picture-0123456789ab.png"})
        saved, skipped = await self.saved(files, tools)
        self.assertEqual(saved, ["strip.png"])
        self.assertEqual(skipped["pictures/picture-0123456789ab.png"], "picture_copy")

    async def test_pictures_drawn_alone_are_the_result(self) -> None:
        # Drawn, never published, nothing else made: the turn does not end
        # with nothing although the picture exists.
        files = {"pictures/picture-0123456789ab.png": picture()}
        for state in ("done", "failed"):
            with self.subTest(state=state):
                self.publisher.instances = []
                tools = self.tools(picture_copies={"pictures/picture-0123456789ab.png"})
                saved, _ = await self.saved(dict(files), tools, state=state)
                self.assertEqual(saved, ["pictures/picture-0123456789ab.png"])

    async def test_a_file_named_like_a_copy_but_made_by_the_turn_is_delivered(
        self,
    ) -> None:
        files = {
            "pictures/lantern.png": picture(),
            "notes.md": b"# Ideas\n\nA lantern.\n",
        }
        saved, _ = await self.saved(files, self.tools())
        self.assertEqual(sorted(saved), ["notes.md", "pictures/lantern.png"])


class Reach(unittest.TestCase):
    """Image delivery and pictures are reachable from every group that makes
    files (owner rule 2026-12-27): a group presents tools, never withholds one."""

    def selection(self, group: str) -> Any:
        from services.orchestrator.work_tool_selection import WorkToolSelection

        with patch("services.orchestrator.work_pictures.enabled", return_value=True):
            return WorkToolSelection(group)

    def test_every_group_that_makes_files_publishes_and_draws(self) -> None:
        for group in ("documents", "spreadsheets", "presentations", "code", "files"):
            selection = self.selection(group)
            for tool in ("publish_document", "make_pictures"):
                self.assertIn(tool, selection.groups[group], group)
        switch = self.selection("files").catalog["switch_tool_group"]["function"]
        self.assertIn("images included", switch["description"])
        self.assertIn("make_pictures", switch["description"])

    def test_a_full_list_keeps_its_extras_and_focus_brings_the_tool(self) -> None:
        selection = self.selection("code")
        selection.reopen_enabled = True
        selection.memory_enabled = True
        selection.skills_enabled = True
        selection.catalog["load_skill"] = selection.catalog["reopen_result"]
        names = selection.names
        self.assertLessEqual(len(names), 16)
        self.assertIn("project_memory", names)
        self.assertNotIn("make_pictures", names)
        refusal = selection.refusal("make_pictures")
        self.assertIn("focus make_pictures", refusal["next_step"])
        self.assertIn("make_pictures", selection.selected("code", "make_pictures"))
        self.assertLessEqual(len(selection.selected("code", "make_pictures")), 16)

    def test_publication_stays_declared_while_the_file_is_pending(self) -> None:
        selection = self.selection("code")
        selection.reopen_enabled = True
        selection.memory_enabled = True
        selection.skills_enabled = True
        selection.catalog["load_skill"] = selection.catalog["reopen_result"]
        selection.deliverable_pending = lambda: True
        self.assertIn("publish_document", selection.names)


if __name__ == "__main__":
    unittest.main()
