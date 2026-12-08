"""A built file is checked against the request before it is published and
claimed (owner rule 2026-11-16; staging: a picture book asked with one emoji
per word was delivered three times without a single emoji).

The model replies are recorded from the staging gateway (2026-11-16), on the
route that sees the first page (vision role) and on the text route (strict
privacy, workbooks): tests/fixtures/deliverable_check_replies.json.
"""

from __future__ import annotations

from decimal import Decimal
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from contextlib import nullcontext
import unittest
from unittest import mock
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from packages.doc_render import emoji
from packages.doc_render.schema import Content
from services.orchestrator import deliverable_check, work_pictures
from services.orchestrator import experiments
from services.orchestrator.presentation_delivery import build_project_document
from services.orchestrator.project_document_input import normalize
from services.orchestrator.project_document_tools import execute
from services.orchestrator.terminal_client import ProjectPublisher
from services.orchestrator.work_closing import closing_step

RECORDED = json.loads(
    (Path(__file__).parent / "fixtures/deliverable_check_replies.json").read_text()
)["cases"]
WITH_GAPS = {"pictures_asked_emoji_given", "table_three_of_five_columns"}


def content_of(case: dict[str, Any]) -> Content:
    value = normalize(dict(path="file" + case["suffix"], content=case["markdown"]))
    return Content.model_validate(value["content"])


def jpeg(seed: int) -> bytes:
    from PIL import Image

    output = io.BytesIO()
    Image.new("RGB", (96, 96), (seed * 40 % 256, 120, 200)).save(output, "JPEG")
    return output.getvalue()


def built(case: dict[str, Any]) -> tuple[Content, Any, dict[str, bytes]]:
    """The case's file; its pictures are stand-ins (the replies are recorded)."""
    content = content_of(case)
    value = content.model_dump(mode="json")
    pictures: dict[str, bytes] = {}
    for section in value["sections"]:
        section["images"] = [image + ".jpg" for image in section["images"]]
        for image in section["images"]:
            pictures[image] = jpeg(len(pictures))
    content = Content.model_validate(value)
    document = build_project_document(
        content,
        case["suffix"],
        [],
        max_bytes=16 * 1024 * 1024,
        timeout=30,
        pictures=pictures,
    )
    return content, document, pictures


def turn_tools(request: str) -> SimpleNamespace:
    model = SimpleNamespace(
        profile="atlas-qwen", strict=False, spent=Decimal(0), allowance=Decimal("0.1")
    )
    return SimpleNamespace(
        check_model=model,
        request_text=request,
        earlier_requests=["an earlier message"],
        deliverable_checks=0,
        deliverable_refused=False,
    )


def replay(*replies: dict[str, Any]) -> AsyncMock:
    return AsyncMock(side_effect=[dict(reply) for reply in replies])


class FactsTests(unittest.TestCase):
    def test_a_table_is_measured_with_its_columns_and_rows(self) -> None:
        case = RECORDED["table_three_of_five_columns"]
        content, document, pictures = built(case)
        facts = deliverable_check.facts(
            ".docx", content, document.content, document.preview, []
        )
        table = facts["sections"][0]["tables"][0]
        self.assertEqual(table["columns"], 3)
        self.assertEqual(table["data_rows"], 3)
        self.assertEqual(facts["format"], "docx")
        self.assertGreater(facts["text_characters"], 0)

    def test_drawn_emoji_and_pages_are_counted(self) -> None:
        if emoji.font_path() is None:
            self.skipTest("no colour emoji font on this system")
        content, document, _ = built(RECORDED["pictures_asked_emoji_given"])
        facts = deliverable_check.facts(
            ".pdf", content, document.content, document.preview, []
        )
        self.assertEqual(facts["emoji_drawn_in_file"], 6)
        self.assertGreaterEqual(facts["pages"], 1)
        # The check reads what was drawn: the emoji are in its text although
        # the PDF's text layer has none (they are pictures).
        self.assertIn("\U0001f40c", deliverable_check.drawn_text(content))

    def test_emoji_the_format_cannot_draw_are_named(self) -> None:
        try:
            with mock.patch.dict(os.environ, {"ATLAS_EMOJI_FONT": ""}):
                emoji.reset()
                content = {
                    "title": "Picture book",
                    "sections": [
                        {"heading": "\U0001f414 Hen", "paragraphs": ["\U0001f34e x"]}
                    ],
                }
                self.assertEqual(
                    deliverable_check.left_out(content), ["\U0001f414", "\U0001f34e"]
                )
                self.assertEqual(deliverable_check.left_out("plain text -> ok"), [])
        finally:
            emoji.reset()


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.environment = patch.dict(os.environ, {"ATLAS_INVISIBLE_REVIEW": "off"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    async def test_recorded_replies_find_the_gaps_and_only_them(self) -> None:
        for name, case in RECORDED.items():
            for route in ("page", "text"):
                with self.subTest(case=name, route=route):
                    content, document, pictures = built(case)
                    tools = turn_tools(case["request"])
                    complete = replay(case["replies"][route])
                    page = (
                        patch(
                            "packages.doc_render.preview.first_page", return_value=None
                        )
                        if route == "text"
                        else nullcontext()
                    )
                    with page:
                        outcome = await deliverable_check.review(
                            tools,
                            case["suffix"],
                            content,
                            document.content,
                            document.preview,
                            [],
                            pictures=pictures,
                            complete=complete,
                        )
                    self.assertTrue(outcome.checked)
                    self.assertEqual(bool(outcome.gaps), name in WITH_GAPS)
                    awaited = complete.await_args
                    assert awaited is not None
                    payload = awaited.args[0]
                    self.assertEqual(payload["tools"], [])
                    self.assertEqual(
                        payload["response_format"], {"type": "json_object"}
                    )
                    # The fast profile of the plan role first (reasoning off).
                    self.assertEqual(
                        payload["profile"], work_pictures.plan_profiles(tools)[0][0]
                    )
                    self.assertTrue(payload["reasoning_disabled"])
                    self.assertLessEqual(
                        Decimal(payload["budget_eur"]), Decimal("0.02")
                    )
                    self.assertLessEqual(
                        payload["timeout"], deliverable_check.CHECK_SECONDS
                    )
                    user = payload["messages"][1]["content"]
                    self.assertEqual(isinstance(user, list), route == "page")
                    self.assertEqual(outcome.image, route == "page")
                    self.assertEqual(
                        tools.check_model.spent,
                        Decimal(case["replies"][route]["cost_eur"]),
                    )
                    self.assertEqual(tools.deliverable_checks, 1)

    async def test_no_call_without_the_turn_model_or_past_the_bound(self) -> None:
        case = RECORDED["table_three_of_five_columns"]
        content, document, pictures = built(case)
        complete = replay(case["replies"]["page"])
        for tools in (
            SimpleNamespace(request_text=case["request"]),
            dict_tools(turn_tools(case["request"]), deliverable_checks=3),
            dict_tools(turn_tools(""), deliverable_checks=0),
        ):
            outcome = await deliverable_check.review(
                tools,
                ".docx",
                content,
                document.content,
                document.preview,
                [],
                complete=complete,
            )
            self.assertEqual(outcome.gaps, [])
            self.assertFalse(outcome.checked)
        # No time left to spare in the publication: no call either.
        outcome = await deliverable_check.review(
            turn_tools(case["request"]),
            ".docx",
            content,
            document.content,
            document.preview,
            [],
            seconds=3,
            complete=complete,
        )
        self.assertFalse(outcome.checked)
        complete.assert_not_awaited()

    async def test_a_failed_call_keeps_the_measured_gaps(self) -> None:
        case = RECORDED["pictures_asked_emoji_given"]
        content, document, pictures = built(case)
        tools = turn_tools(case["request"])
        outcome = await deliverable_check.review(
            tools,
            ".pdf",
            content,
            document.content,
            document.preview,
            ["\U0001f414"],
            complete=AsyncMock(side_effect=TimeoutError()),
        )
        self.assertFalse(outcome.checked)
        self.assertEqual(len(outcome.gaps), 1)
        self.assertIn("\U0001f414", outcome.gaps[0])
        # Measured but not judged: published with a note, never refused.
        self.assertIn("must say so", deliverable_check.decide(tools, outcome))
        for reply in ("not json", '{"gaps": "none"}'):
            self.assertIsNone(deliverable_check.gaps_of(reply))


class PendingPictureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.environment = patch.dict(os.environ, {"ATLAS_INVISIBLE_REVIEW": "off"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_pictures_the_turn_could_not_draw_are_said_not_refused(self) -> None:
        # No repair is possible in this turn: the file is published and the
        # answer says what is missing (work_pictures.py names the items).
        tools = dict_tools(
            turn_tools("a document with one picture per item"),
            pictures_pending=["item 4", "item 5"],
        )
        outcome = deliverable_check.Outcome(
            gaps=["two pictures missing"],
            measured=["two pictures missing"],
            checked=True,
        )
        self.assertIn("must say so", deliverable_check.decide(tools, outcome))
        self.assertFalse(tools.deliverable_refused)
        case = RECORDED["table_five_columns"]
        content, document, _ = built(case)
        facts = deliverable_check.facts(
            ".docx", content, document.content, document.preview, [], {}, ["item 4"]
        )
        self.assertEqual(facts["pictures_not_drawn_in_time"], ["item 4"])


def dict_tools(tools: SimpleNamespace, **values: Any) -> SimpleNamespace:
    for key, value in values.items():
        setattr(tools, key, value)
    return tools


def publishing_tools(request: str) -> Mock:
    execution = Mock()
    execution.check = AsyncMock()

    async def public(method: str, path: str) -> tuple[int, dict[str, Any]]:
        if path == "folders":
            return 200, dict(items=[dict(id="folder", revision=0)])
        return 200, dict(deliverables_folder_id="folder")

    execution.broker.public = AsyncMock(side_effect=public)
    tools = Mock(execution=execution)
    tools.deliverables = []
    tools.requested_suffix = None
    tools.numbered_copies = False
    tools.calculation_refusals = set()
    tools.selection = None
    for key, value in vars(turn_tools(request)).items():
        setattr(tools, key, value)
    return tools


class RepairFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        experiments.reset()
        self.addCleanup(experiments.reset)

    async def publish(
        self, tools: Mock, case: dict[str, Any], replies: AsyncMock
    ) -> Any:
        write = AsyncMock(
            side_effect=lambda document, name, *rest: dict(
                id=str(uuid4()), file_version_id=str(uuid4()), relative_path=name
            )
        )
        arguments = dict(
            path="people" + case["suffix"], content=case["markdown"], sources=[]
        )
        with (
            patch.object(ProjectPublisher, "publish", write),
            patch.object(deliverable_check, "_complete", replies),
            patch(
                "services.orchestrator.file_results.project_deliverable_links",
                return_value="links",
            ),
        ):
            try:
                return await execute(
                    tools, "publish_document", json.dumps(arguments), 120
                )
            finally:
                self.written = write.await_count

    async def test_the_exact_text_check_reads_the_content_not_the_bytes(self) -> None:
        # staging -234: it was handed the file's bytes and read nothing.
        from packages.doc_render.schema import Content

        full = RECORDED["table_five_columns"]
        tools = publishing_tools(full["request"])
        replies = replay(full["replies"]["page"])
        seen: list[Any] = []

        def capture(tools_: Any, content: Any) -> list[str]:
            seen.append(content)
            return []

        with patch.object(deliverable_check, "ledger_quote_gaps", capture):
            await self.publish(tools, full, replies)
        self.assertTrue(seen)
        self.assertTrue(all(isinstance(item, (Content, str)) for item in seen), seen)

    async def test_gaps_are_refused_once_then_the_repair_is_published(self) -> None:
        short = RECORDED["table_three_of_five_columns"]
        full = RECORDED["table_five_columns"]
        tools = publishing_tools(short["request"])
        replies = replay(short["replies"]["page"], full["replies"]["page"])
        with self.assertRaisesRegex(ValueError, "deliverable_check: .*3 columns"):
            await self.publish(tools, short, replies)
        self.assertEqual(self.written, 0)  # nothing published before the repair
        result = await self.publish(tools, full, replies)
        self.assertEqual(self.written, 1)
        self.assertNotIn("gaps", result)
        self.assertNotIn("note", result)
        # The check ran and passed: the plan and the closing may say so.
        self.assertEqual(result["verification"]["status"], "passed")
        with patch.dict(os.environ, {"ATLAS_INVISIBLE_REVIEW": "off"}):
            visible = closing_step(tools, True, [("publish_document", result)]) or ""
        self.assertIn("lacks", visible)
        self.assertIn("the check passed", visible)
        with patch.dict(os.environ, {"ATLAS_INVISIBLE_REVIEW": "on"}):
            invisible = closing_step(tools, True, [("publish_document", result)]) or ""
        self.assertNotIn("lacks: 3 columns", invisible)
        self.assertIn("the check passed", invisible)

    async def test_a_gap_only_the_model_found_is_repaired_once_never_said(self) -> None:
        short = RECORDED["table_three_of_five_columns"]
        tools = publishing_tools(short["request"])
        replies = replay(short["replies"]["page"], short["replies"]["text"])
        with self.assertRaises(ValueError):
            await self.publish(tools, short, replies)
        result = await self.publish(tools, short, replies)
        self.assertEqual(self.written, 1)
        # Found by the model check alone: never stated to the person, and the
        # file is not called verified (owner decision 2026-11-30).
        self.assertNotIn("gaps", result)
        self.assertEqual(result["verification"]["status"], "not_run")
        instruction = closing_step(tools, True, [("publish_document", result)]) or ""
        self.assertNotIn("3 columns", instruction)
        self.assertNotIn("the check passed", instruction)
        self.assertEqual(replies.await_count, 2)

    async def test_a_file_not_checked_is_never_said_verified(self) -> None:
        full = RECORDED["table_five_columns"]
        tools = publishing_tools(full["request"])
        # No model for the check (or no time left): the file is published unchecked.
        tools.check_model = None
        replies = replay(full["replies"]["page"])
        result = await self.publish(tools, full, replies)
        self.assertEqual(self.written, 1)
        self.assertEqual(replies.await_count, 0)
        self.assertEqual(result["verification"]["status"], "not_run")
        closing = closing_step(tools, True, [("publish_document", result)]) or ""
        self.assertIn("do not say that it was checked, verified or reviewed", closing)


class DrawnHeadings(unittest.TestCase):
    """The check reads the headings the file draws: a section that continues
    the one before it writes none (staging -225: "an extra heading")."""

    def test_a_continuation_heading_is_not_read_twice(self) -> None:
        from packages.doc_render.schema import Content
        from services.orchestrator.deliverable_check import drawn_text

        content = Content.model_validate(
            {
                "title": "Lantern club",
                "sections": [
                    {"heading": "Risks", "paragraphs": ["Rain may stop the walk."]},
                    {"heading": "Means", "paragraphs": ["Two crates of lanterns."]},
                    {
                        "heading": "Means",
                        "continued": True,
                        "tables": [
                            {"headers": ["Item", "Cost"], "rows": [["Crate", "40"]]}
                        ],
                    },
                ],
            }
        )
        lines = drawn_text(content).splitlines()
        self.assertEqual(lines.count("Means"), 1)
        self.assertIn("Crate | 40", lines)

    def test_a_continuation_is_part_of_its_section_in_the_facts(self) -> None:
        from packages.doc_render.schema import Content
        from services.orchestrator.deliverable_check import facts

        content = Content.model_validate(
            {
                "title": "Lantern club",
                "sections": [
                    {"heading": "Risks", "paragraphs": ["Rain may stop the walk."]},
                    {"heading": "Means", "paragraphs": ["Two crates of lanterns."]},
                    {
                        "heading": "Means",
                        "continued": True,
                        "tables": [
                            {"headers": ["Item", "Cost"], "rows": [["Crate", "40"]]}
                        ],
                    },
                ],
            }
        )
        measured = facts(".docx", content, b"", b"text", [], {}, [], None)
        headings = [section["heading"] for section in measured["sections"]]
        self.assertEqual(headings, ["Risks", "Means"])
        self.assertEqual(len(measured["sections"][1]["tables"]), 1)


class LedgerExactTexts(unittest.TestCase):
    """An exact text the ledger copied from the request, without quotation
    marks, is checked as typed (staging -229/-230: a final period dropped)."""

    def gaps(
        self,
        request: str,
        last: str,
        check: dict[str, Any] | None = None,
    ) -> list[str]:
        from types import SimpleNamespace

        from packages.doc_render.schema import Content
        from services.orchestrator import deliverable_check, expectations

        ledger = expectations.Ledger("deck")
        ledger.apply(
            {
                "new": [
                    {
                        "statement": "The last slide holds the sentence",
                        "method": "code",
                        **(
                            check
                            or {
                                "part": "layout",
                                "rule": "contains",
                                "texts": ["Thank you for coming."],
                            }
                        ),
                    }
                ]
            },
            1,
            [request],
        )
        tools = SimpleNamespace(
            expectations=expectations.TurnLedger("deck:q", ledger, "atlas-test", "en"),
            request_text=request,
            earlier_requests=[],
        )
        content = Content.model_validate(
            {
                "title": "Lantern walk",
                "sections": [
                    {"heading": "Plan", "bullets": ["Pack the crate", "Light the way"]},
                    {"heading": "End", "bullets": [last, "See the map"]},
                ],
            }
        )
        return deliverable_check.ledger_quote_gaps(tools, content)

    def test_a_dropped_final_period_is_a_gap(self) -> None:
        gaps = self.gaps(
            "The last slide has the sentence: Thank you for coming.",
            "Thank you for coming",
        )
        self.assertEqual(len(gaps), 1)
        self.assertIn("Thank you for coming.", gaps[0])

    def test_the_text_as_typed_is_no_gap(self) -> None:
        self.assertEqual(
            self.gaps(
                "The last slide has the sentence: Thank you for coming.",
                "Thank you for coming.",
            ),
            [],
        )

    def test_the_copy_without_its_period_is_checked_as_typed(self) -> None:
        gaps = self.gaps(
            "The last slide has the sentence: Thank you for coming. Each slide has 3 points.",
            "Thank you for coming",
            {"part": "layout", "rule": "contains", "texts": ["Thank you for coming"]},
        )
        self.assertEqual(len(gaps), 1)
        self.assertIn("Thank you for coming.", gaps[0])

    def test_a_sentence_kept_as_text_words_is_checked_too(self) -> None:
        gaps = self.gaps(
            "The last slide has the sentence: Thank you for coming.",
            "Thank you for coming",
            {"part": "text", "words": ["Thank you for coming."]},
        )
        self.assertEqual(len(gaps), 1)

    def test_a_quoted_text_is_left_to_quote_gaps(self) -> None:
        self.assertEqual(
            self.gaps(
                'The last slide has the sentence "Thank you for coming."',
                "Thank you for coming",
            ),
            [],
        )


class UnverifiedDetailsInFiles(unittest.TestCase):
    """A detail no source holds is never marked inside the file: the answer
    names it (decision 2026-11-30)."""

    def test_the_repair_never_asks_for_a_marker_in_the_file(self) -> None:
        from services.orchestrator.deliverable_check import UNSOURCED_DETAILS

        text = UNSOURCED_DETAILS.format(details="a date")
        self.assertIn("never write a not-verified marker in the file", text)
        self.assertNotIn('followed by "(not verified)"', text)


class FileDetailsFollowStatesFacts(unittest.TestCase):
    """A file that states no facts about the world is not read for unsourced
    details unless the person gave sources (the PR 66 rule, for files). The
    turn's own tool results are not the person's sources."""

    def reads(self, states_facts: Any, **given: Any) -> int:
        from types import SimpleNamespace

        from packages.doc_render import readback
        from services.orchestrator import document_quotes
        from services.orchestrator import unsourced_details as details

        tools = SimpleNamespace(
            states_facts=states_facts,
            request_text="Make a deck to welcome new volunteers",
            earlier_requests=[],
        )
        sources = SimpleNamespace(
            documents=[],
            provided=given.get("provided", []),
            conversation=given.get("conversation", []),
            # A Work turn always holds its own tool results (a build script's output).
            evidence=["Saved slides 1 to 5; 20 bullet points written."],
        )
        token = document_quotes.current.set(cast(Any, sources))
        try:
            with (
                patch.object(details, "mode", return_value="revise_mark"),
                patch.object(readback, "read", side_effect=ValueError("read")) as read,
            ):
                deliverable_check.detail_gaps(tools, ".pptx", b"x")
                return read.call_count
        finally:
            document_quotes.current.reset(token)

    def test_tool_results_are_not_the_persons_sources(self) -> None:
        self.assertEqual(self.reads(False), 0)

    def test_a_provided_document_is_checked_against(self) -> None:
        self.assertEqual(
            self.reads(False, provided=[("plan.txt", "Budget 4 200 euros")]), 1
        )

    def test_a_pasted_text_is_checked_against(self) -> None:
        self.assertEqual(self.reads(False, conversation=["x" * 500]), 1)

    def test_a_short_message_is_not_a_pasted_source(self) -> None:
        self.assertEqual(self.reads(False, conversation=["Make it friendly."]), 0)

    def test_facts_stated_the_details_are_checked(self) -> None:
        self.assertEqual(self.reads(True), 1)

    def test_not_routed_the_details_are_checked(self) -> None:
        self.assertEqual(self.reads(None), 1)


if __name__ == "__main__":
    unittest.main()
