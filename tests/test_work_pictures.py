"""Pictures drawn in a Work turn for the document that shows them
(work_pictures.py; owner correction 2026-11-16: emoji are not the pictures a
request asks for). The picture server and the vision check are faked here;
tools/request_workflow_eval.py runs the whole workflow live.
"""

from __future__ import annotations

import base64
from decimal import Decimal
import io
import json
import os
import tempfile
import time
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock
from unittest.mock import AsyncMock

from PIL import Image

from packages.doc_render.schema import Content
from services.orchestrator import work_pictures
from services.orchestrator.pictures.cpu_server import Rendered
from services.orchestrator.presentation_delivery import build_project_document
from services.orchestrator.project_document_input import normalize
from services.orchestrator.project_document_tools import placed_pictures


def png(colour: str) -> str:
    output = io.BytesIO()
    Image.new("RGB", (64, 64), colour).save(output, "PNG")
    return base64.b64encode(output.getvalue()).decode()


class FakeServer:
    """One picture at a time, `per` seconds each, on a fake clock."""

    PICTURE_SECONDS = 22.0

    def __init__(self, clock: list[float], per: float = 20.0) -> None:
        self.clock, self.per = clock, per
        self.prompts: list[str] = []

    async def health(self) -> dict[str, Any]:
        return {"ready": True, "seconds_per_image": self.per, "busy_seconds": 0.0}

    def expected_wait(self, status: dict[str, Any], pictures: int) -> float:
        return self.per * pictures

    async def render_set(
        self, prompt: str, seeds: list[int], wait: float
    ) -> list[Rendered]:
        self.prompts.append(prompt)
        self.clock[0] += self.per
        colour = ("red", "green", "blue", "orange", "purple")[len(self.prompts) % 5]
        return [Rendered(png(colour), 0.01, self.per, 0.0, 0.1)]


class ShapeServer(FakeServer):
    """Draws the shape it is given, unless it is an older, square only server."""

    def __init__(self, clock: list[float], shapes: bool = True) -> None:
        super().__init__(clock)
        self.draws, self.asked = shapes, list[tuple[int, int] | None]()

    async def health(self) -> dict[str, Any]:
        return {**await super().health(), **({"shapes": True} if self.draws else {})}

    async def render_set(
        self,
        prompt: str,
        seeds: list[int],
        wait: float,
        shape: tuple[int, int] | None = None,
    ) -> list[Rendered]:
        self.asked.append(shape)
        (drawn,) = await super().render_set(prompt, seeds, wait)
        width, height = shape or (1, 1)
        output = io.BytesIO()
        Image.new("RGB", (width * 40, height * 40), "teal").save(output, "PNG")
        drawn.image = base64.b64encode(output.getvalue()).decode()
        return [drawn]


class DownServer(FakeServer):
    async def health(self) -> dict[str, Any]:
        raise OSError("down")


def tools_for(scope: str, deadline: float) -> SimpleNamespace:
    model = SimpleNamespace(
        profile="atlas-qwen", strict=False, spent=Decimal(0), progress_deadline=deadline
    )
    return SimpleNamespace(
        check_model=model,
        picture_scope=scope,
        sink=None,
        lang="en",
        pictures_pending=[],
    )


def items(count: int) -> str:
    return json.dumps(
        {
            "items": [
                {"label": f"item {n}", "description": f"a plain object number {n}"}
                for n in range(count)
            ],
            "style": "flat illustration",
        }
    )


class WorkPictureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = mock.patch.dict(os.environ, {"ATLAS_WORK_PICTURE_DIR": folder.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clock = [1000.0]
        clock = mock.patch.object(
            work_pictures,
            "time",
            SimpleNamespace(monotonic=lambda: self.clock[0], time=time.time),
        )
        clock.start()
        self.addCleanup(clock.stop)

    def checker(self, *missed_per_picture: tuple[str, ...]) -> AsyncMock:
        picture = 0

        async def reply(*args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal picture
            payload = args[0] if args else kwargs["payload"]
            if payload["messages"][0]["content"] == work_pictures.SCENE:
                scene = {"description": "a bare hill", "style": "flat colours"}
                return {"text": json.dumps(scene), "cost_eur": "0.0001"}
            picture += 1
            text = payload["messages"][1]["content"][0]["text"]
            statements = json.loads(text.removeprefix("Statements: "))
            missed = (
                missed_per_picture[picture - 1]
                if picture <= len(missed_per_picture)
                else ()
            )
            met = [statement not in missed for statement in statements]
            if work_pictures.WRITING_SHOWN in statements:
                met[statements.index(work_pictures.WRITING_SHOWN)] = (
                    work_pictures.WRITING_SHOWN in missed
                )
            return {
                "text": json.dumps({"met": met, "seen": ["" for _ in statements]}),
                "cost_eur": "0.0004",
            }

        return AsyncMock(side_effect=reply)

    async def test_every_picture_is_drawn_checked_and_kept(self) -> None:
        tools = tools_for("subject|chat-a", deadline=self.clock[0] + 600)
        server = FakeServer(self.clock)
        check = self.checker((), (), ())
        result = await work_pictures.execute(
            tools, items(3), 900, server=server, call=check
        )
        self.assertEqual([p["checked"] for p in result["pictures"]], ["matches"] * 3)
        self.assertNotIn("not_drawn", result)
        self.assertEqual(tools.pictures_pending, [])
        self.assertTrue(all(" flat illustration." in p for p in server.prompts))
        self.assertEqual(tools.check_model.spent, Decimal("0.0012"))
        for picture in result["pictures"]:
            jpeg = work_pictures.resolve(tools, picture["reference"])
            self.assertTrue(jpeg.startswith(b"\xff\xd8"))

    async def test_the_shared_style_is_checked_and_a_lost_style_redraws(self) -> None:
        server = FakeServer(self.clock)
        per_picture = server.per + work_pictures.CHECK_SECONDS
        tools = tools_for(
            "subject|chat-style",
            deadline=self.clock[0]
            + work_pictures.CLOSING_RESERVE_SECONDS
            + 2 * per_picture
            + 87 * work_pictures.CHECK_SECONDS,
        )
        style = "a cool-toned 1960s screen-print travel poster"
        check = self.checker(
            (f"The picture is in the style of {style}",),
            (f"The picture is in the style of {style}",),
        )
        result = await work_pictures.execute(
            tools,
            json.dumps(
                {
                    "items": [
                        {
                            "label": "harbor",
                            "description": "a small harbor with fishing boats",
                        }
                    ],
                    "style": style,
                }
            ),
            900,
            server=server,
            call=check,
        )
        self.assertIn(
            "a cool-toned 1960s screen-print travel poster", server.prompts[0]
        )
        statements = check.await_args_list[0].args[0]["messages"][1]["content"][0][
            "text"
        ]
        self.assertIn(f"The picture is in the style of {style}", statements)
        self.assertEqual(len(server.prompts), 2)
        self.assertEqual(result["pictures"][0]["checked"], "does_not_match")

    async def test_what_does_not_fit_in_the_turn_is_named_with_its_time(self) -> None:
        # 75 s are kept for the document and the answer: 140 s leave room for
        # two pictures of 20 s (+2 s of check) and not for the others.
        tools = tools_for("subject|chat-b", deadline=self.clock[0] + 75 + 50)
        tools.sink = AsyncMock()
        result = await work_pictures.execute(
            tools,
            items(5),
            900,
            server=FakeServer(self.clock),
            call=self.checker((), ()),
        )
        self.assertEqual(len(result["pictures"]), 2)
        self.assertEqual(result["not_drawn"], ["item 2", "item 3", "item 4"])
        self.assertEqual(tools.pictures_pending, ["item 2", "item 3", "item 4"])
        self.assertEqual(result["seconds_needed_for_the_rest"], 66)
        # Said when the drawing starts, not only at the end.
        first = tools.sink.await_args_list[0].args[0]["description"]
        self.assertEqual(
            first,
            "Drawing 2 of 5 pictures in this turn (about 1 min); the rest afterwards",
        )
        self.assertIn("offer to continue", result["note"])
        # Going on in the same conversation draws only the rest.
        self.clock[0] += 10
        later = tools_for("subject|chat-b", deadline=self.clock[0] + 600)
        server = FakeServer(self.clock)
        again = await work_pictures.execute(
            later,
            items(5),
            900,
            server=server,
            call=self.checker((), (), ()),
        )
        self.assertEqual(len(again["pictures"]), 5)
        self.assertEqual(sum(p["reused"] for p in again["pictures"]), 2)
        self.assertEqual(len(server.prompts), 3)

    async def draw_shape(
        self, server: ShapeServer, shape: str | None, scope: str = "subject|shape"
    ) -> dict[str, Any]:
        item = {"label": "windmill", "description": "an old windmill on a hill"}
        return await work_pictures.execute(
            tools_for(scope, deadline=self.clock[0] + 600),
            json.dumps({"items": [item | ({"shape": shape} if shape else {})]}),
            300.0,
            server=server,
            call=self.checker(),
        )

    async def test_a_picture_is_drawn_in_the_shape_it_must_fill(self) -> None:
        server = ShapeServer(self.clock)
        for given in ("2:3", "1000 x 1500", "1 : 1.5"):
            drawn = await self.draw_shape(server, given, f"subject|{given}")
            self.assertEqual(server.asked[-1], (2, 3))
            self.assertEqual(drawn["pictures"][0]["size"], "80x120")
            self.assertNotIn("note", drawn)
        await self.draw_shape(server, None, "subject|none")
        self.assertIsNone(server.asked[-1])

    async def test_another_shape_is_another_picture(self) -> None:
        server = ShapeServer(self.clock)
        first = (await self.draw_shape(server, "2:3"))["pictures"][0]
        again = (await self.draw_shape(server, "4:6"))["pictures"][0]
        self.assertTrue(again["reused"])
        self.assertEqual(again["reference"], first["reference"])
        unsaid = (await self.draw_shape(server, None))["pictures"][0]
        self.assertEqual(unsaid["reference"], first["reference"])
        wide = (await self.draw_shape(server, "16:9"))["pictures"][0]
        self.assertFalse(wide["reused"])
        self.assertEqual(server.asked, [(2, 3), (16, 9)])

    async def test_a_server_that_draws_squares_only_is_said(self) -> None:
        server = ShapeServer(self.clock, shapes=False)
        drawn = await self.draw_shape(server, "2:3")
        self.assertEqual(server.asked, [None])
        self.assertIn("windmill came square", drawn["note"])
        # Asked again, it is not drawn again: it would be the same square.
        again = await self.draw_shape(server, "2:3")
        self.assertTrue(again["pictures"][0]["reused"])

    def test_a_shape_that_is_none_is_refused_with_what_is_expected(self) -> None:
        for shape in ("tall", "2:0", "2:3:4"):
            with self.assertRaisesRegex(ValueError, "width:height"):
                work_pictures.arguments_of(
                    json.dumps(
                        {"items": [{"label": "a", "description": "b", "shape": shape}]}
                    )
                )

    def test_the_plan_carries_the_shape(self) -> None:
        plan = work_pictures.parse_plan(
            '{"pictures": [{"label": "a", "description": "b", "text": "", '
            '"shape": "9:16"}, {"label": "c", "description": "d"}]}'
        )
        assert plan is not None
        self.assertEqual([p.shape for p in plan.pictures], ["9:16", ""])

    async def test_a_picture_that_misses_its_item_is_redrawn_once(self) -> None:
        tools = tools_for("subject|chat-c", deadline=self.clock[0] + 600)
        server = FakeServer(self.clock)
        result = await work_pictures.execute(
            tools,
            items(1),
            900,
            server=server,
            call=self.checker(
                ("The picture shows item 0: a plain object number 0",),
                ("The picture shows item 0: a plain object number 0",),
            ),
        )
        self.assertEqual(len(server.prompts), 2)
        self.assertEqual(result["pictures"][0]["checked"], "does_not_match")
        self.assertIn("do not clearly show", result["note"])

    async def test_a_picture_with_false_letters_is_kept_and_said(self) -> None:
        # A good illustration thrown away for a few letters left the poster to
        # polygons drawn by a script: it is kept, with what is wrong.
        tools = tools_for("subject|chat-h", deadline=self.clock[0] + 600)
        server = FakeServer(self.clock)
        with mock.patch.object(
            work_pictures, "plan_profiles", return_value=[("atlas-fast", 20.0)]
        ):
            result = await work_pictures.execute(
                tools,
                items(1),
                900,
                server=server,
                call=self.checker(*[(work_pictures.WRITING_SHOWN,)] * 3),
            )
        # Writing found: drawn twice more, from the scene said without it.
        self.assertEqual(len(server.prompts), 3)
        self.assertTrue(server.prompts[0].endswith(work_pictures.NO_LETTERING))
        self.assertTrue(server.prompts[1].startswith("a bare hill. flat colours."))
        self.assertTrue(server.prompts[1].endswith(work_pictures.BLANK_SURFACES))
        self.assertEqual(server.prompts[1], server.prompts[2])
        self.assertEqual(len(result["pictures"]), 1)
        self.assertEqual(tools.pictures_pending, [])
        self.assertIn("false letters", result["note"])
        self.assertIn("item 0", result["note"])

    async def test_writing_found_twice_is_drawn_a_third_time(self) -> None:
        # A subject that carries print by nature (a ledger page) came with
        # writing twice in a row and was left out: the file was a picture
        # short. A third draw, blank surfaces asked, keeps it.
        tools = tools_for("subject|chat-j", deadline=self.clock[0] + 600)
        server = FakeServer(self.clock)
        result = await work_pictures.execute(
            tools,
            items(2),
            900,
            server=server,
            call=self.checker(
                (work_pictures.WRITING_SHOWN,),
                (work_pictures.WRITING_SHOWN,),
                (),
            ),
        )
        self.assertEqual(len(server.prompts), 4)
        self.assertEqual(len(result["pictures"]), 2)
        self.assertNotIn("note", result)
        self.assertEqual(tools.pictures_pending, [])

    async def test_no_third_draw_without_the_time_for_it(self) -> None:
        # 75 s kept for the document: room for two draws of 20 s only.
        tools = tools_for("subject|chat-k", deadline=self.clock[0] + 75 + 50)
        server = FakeServer(self.clock)
        result = await work_pictures.execute(
            tools,
            items(1),
            900,
            server=server,
            call=self.checker(
                (work_pictures.WRITING_SHOWN,), (work_pictures.WRITING_SHOWN,)
            ),
        )
        self.assertEqual(len(server.prompts), 2)
        self.assertIn("false letters", result["note"])

    async def test_the_writing_check_states_presence_so_a_doubt_keeps_the_picture(
        self,
    ) -> None:
        # The vision check answers false when it cannot tell: asked whether
        # writing is shown, a doubtful close-up stays; asked whether none is
        # shown, it was left out (two pictures asked, one kept).
        tools = tools_for("subject|chat-l", deadline=self.clock[0] + 600)
        check = self.checker((), ())
        result = await work_pictures.execute(
            tools, items(2), 900, server=FakeServer(self.clock), call=check
        )
        self.assertEqual(len(result["pictures"]), 2)
        self.assertNotIn("note", result)
        statements = check.await_args_list[0].args[0]["messages"][1]["content"][0][
            "text"
        ]
        self.assertIn("clearly contains letters", statements)
        self.assertNotIn("contains no letters", statements)

    async def draw_card(
        self, tools: Any, text: Any, *missed: tuple[str, ...]
    ) -> tuple[ShapeServer, dict[str, Any]]:
        server = ShapeServer(self.clock)
        card = {"label": "card", "description": "a fox in the snow", "shape": "2:3"}
        output = await work_pictures.execute(
            tools,
            json.dumps({"items": [{**card, "text": text}]}),
            900,
            server=server,
            call=self.checker(*missed),
        )
        return server, output

    async def test_the_words_asked_are_set_by_code_from_the_first_draw(self) -> None:
        tools = tools_for("subject|chat-i", deadline=self.clock[0] + 600)
        lines = [{"words": "FÊTE DU LAC"}, {"words": "3 mai", "size": "small"}]
        server, output = await self.draw_card(tools, lines)
        # The image model never hears of the words: it would misspell them.
        self.assertEqual(len(server.prompts), 1)
        self.assertNotIn("LAC", server.prompts[0])
        self.assertTrue(server.prompts[0].endswith(work_pictures.ROOM))
        (picture,) = output["pictures"]
        self.assertEqual(picture["writing"], "set by code")
        folder = work_pictures.conversation_dir(tools)
        assert folder is not None
        scene = folder / (picture["reference"] + work_pictures.SCENE_SUFFIX)
        self.assertNotEqual(
            scene.read_bytes(), work_pictures.original(tools, picture["reference"])
        )

    async def test_other_words_are_set_again_on_the_same_drawing(self) -> None:
        # Asked with another date, the same item came back with the old one.
        tools = tools_for("subject|chat-m", deadline=self.clock[0] + 600)
        _, first = await self.draw_card(tools, "3 MAI")
        server, second = await self.draw_card(tools, "4 MAI")
        self.assertEqual(server.prompts, [])
        old, new = (o["pictures"][0]["reference"] for o in (first, second))
        self.assertNotEqual(old, new)
        folder = work_pictures.conversation_dir(tools)
        assert folder is not None
        scenes = [
            (folder / (name + work_pictures.SCENE_SUFFIX)).read_bytes()
            for name in (old, new)
        ]
        self.assertEqual(scenes[0], scenes[1])
        self.assertNotEqual(
            work_pictures.original(tools, old), work_pictures.original(tools, new)
        )
        # The same words again: the picture as it is.
        _, third = await self.draw_card(tools, "4 MAI")
        self.assertEqual(third["pictures"][0]["reference"], new)

    async def test_words_the_font_cannot_write_are_said(self) -> None:
        tools = tools_for("subject|chat-n", deadline=self.clock[0] + 600)
        _, output = await self.draw_card(tools, "\u6625\u796d\u308a")
        self.assertEqual(output["pictures"][0]["writing"], "not set")
        self.assertIn("could not be set", output["note"])

    async def test_an_unavailable_server_is_said_never_replaced(self) -> None:
        server = DownServer(self.clock)
        with self.assertRaisesRegex(ValueError, "picture_engine_unavailable"):
            await work_pictures.execute(
                tools_for("subject|chat-d", self.clock[0] + 600),
                items(2),
                900,
                server=server,
                call=self.checker(),
            )

    async def test_a_reference_resolves_only_in_its_conversation(self) -> None:
        tools = tools_for("subject|chat-e", deadline=self.clock[0] + 600)
        result = await work_pictures.execute(
            tools, items(1), 900, server=FakeServer(self.clock), call=self.checker(())
        )
        reference = result["pictures"][0]["reference"]
        other = tools_for("other|chat-e", deadline=0)
        for scope, value in (
            (other, reference),
            (tools, "../index.json"),
            (tools, "picture-zz"),
        ):
            with self.assertRaisesRegex(ValueError, "unknown_picture_reference"):
                work_pictures.resolve(scope, value)

    async def test_the_document_embeds_the_pictures_of_its_sections(self) -> None:
        tools = tools_for("subject|chat-f", deadline=self.clock[0] + 600)
        result = await work_pictures.execute(
            tools,
            items(2),
            900,
            server=FakeServer(self.clock),
            call=self.checker((), ()),
        )
        first, second = (p["reference"] for p in result["pictures"])
        text = f"# Things\n\n## One\n\n![item 0]({first})\n\nthe first\n\n## Two\n\n![item 1]({second})\n\nthe second\n"
        slides = [
            {"title": "One", "bullets": ["the first"], "images": [first]},
            {"title": "Two", "bullets": ["the second"], "images": [second]},
        ]
        for suffix in (".pdf", ".docx", ".pptx"):
            with self.subTest(suffix=suffix):
                arguments: dict[str, Any] = (
                    dict(path="things.pptx", title="Things", slides=slides)
                    if suffix == ".pptx"
                    else dict(path="things" + suffix, content=text)
                )
                content = Content.model_validate(normalize(arguments)["content"])
                self.assertEqual(content.sections[0].images, (first,))
                placed, pictures = placed_pictures(tools, content)
                document = build_project_document(
                    placed,
                    suffix,
                    [],
                    max_bytes=16 * 1024 * 1024,
                    timeout=30,
                    pictures=pictures,
                )
                if suffix == ".pdf":
                    from pypdf import PdfReader

                    reader = PdfReader(io.BytesIO(document.content))
                    self.assertEqual(sum(len(p.images) for p in reader.pages), 2)
                else:
                    import zipfile

                    with zipfile.ZipFile(io.BytesIO(document.content)) as archive:
                        media = [n for n in archive.namelist() if "/media/" in n]
                    self.assertEqual(len(media), 2)

    def test_no_other_image_reaches_a_document(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsupported Markdown image"):
            normalize(dict(path="x.pdf", content="# T\n\n![x](/etc/passwd)\n"))
        content = Content.model_validate(
            {"title": "T", "sections": [{"heading": "H", "images": ["photo.png"]}]}
        )
        with self.assertRaisesRegex(ValueError, "unknown_picture_reference"):
            placed_pictures(tools_for("subject|chat-g", 0), content)
        with self.assertRaisesRegex(ValueError, "Scoped image resolution"):
            build_project_document(content, ".pdf", [], max_bytes=1_000_000, timeout=30)


if __name__ == "__main__":
    unittest.main()
