"""Layout requirements of a document or deck are checked by code on the built
file: titles in order, bullets rather than cards, a running footer, a part on
the slide rather than in its notes, counts on each slide (docs/33)."""

from __future__ import annotations

import asyncio
import json
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest

from packages.doc_render import render
from packages.doc_render.schema import Content, PresentationOutline
from services.orchestrator import expectations
from services.orchestrator.constraints.views import file_view

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "constraints_measure", ROOT / "tools" / "constraints_measure.py"
)
assert SPEC is not None and SPEC.loader is not None
measure = importlib.util.module_from_spec(SPEC)
sys.modules["constraints_measure"] = measure
SPEC.loader.exec_module(measure)

POINTS = [
    "Pack the lanterns in the blue crate before the evening walk",
    "Count the candles twice and write the number on the lid",
    "Leave the matches with the group leader, never in the crate",
]


def deck(bulleted: bool, notes: bool) -> Content:
    sections = []
    for heading in ("Before", "During", "After"):
        case = f"Case: the river group walks at dusk ({heading.lower()})."
        sections.append(
            {
                "heading": heading,
                "bullets": POINTS,
                "bulleted": bulleted,
                "notes": [case] if notes else [],
                "paragraphs": [] if notes else [case],
            }
        )
    return Content.model_validate({"title": "Lantern walk", "sections": sections})


def subpart_deck(missing: bool = False) -> Content:
    sections = []
    for index, heading in enumerate(("Before", "During", "After")):
        sections.append(
            {
                "heading": heading,
                "bullets": POINTS,
                "bulleted": True,
                "paragraphs": [],
            }
        )
        if not (missing and index == 1):
            sections.append(
                {
                    "heading": "Field note",
                    "paragraphs": [
                        f"Field note: the river group walks at {heading.lower()}."
                    ],
                    "continued": True,
                    "level": 2,
                    "subheading": "Field note",
                }
            )
    return Content.model_validate({"title": "Lantern walk", "sections": sections})


def built(content: Content, suffix: str) -> tuple[bytes, Any]:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / ("file" + suffix)
        render(content, path, image_root=Path(directory))
        raw = path.read_bytes()
        return raw, file_view(path)


def requirement(rid: str, check: dict[str, Any]) -> expectations.Requirement:
    method, normal = expectations.normalized_check("deck", check)
    assert method == "code", check
    return expectations.Requirement(
        rid, "statement " + rid, 1, method=method, check=normal
    )


class Normalized(unittest.TestCase):
    def test_layout_checks_kept_or_sent_to_the_judge(self) -> None:
        ok = expectations.normalized_check(
            "deck",
            {"method": "code", "part": "layout", "rule": "titles", "texts": ["A", "B"]},
        )
        self.assertEqual(ok[0], "code")
        # Nested as the model sometimes writes it.
        nested = expectations.normalized_check(
            "document",
            {
                "method": {
                    "code": {
                        "part": "layout",
                        "rule": "list_style",
                        "style": "bullets",
                        "where": "each",
                    }
                }
            },
        )
        self.assertEqual(
            nested,
            (
                "code",
                {
                    "part": "layout",
                    "rule": "list_style",
                    "style": "bullets",
                    "where": "each",
                },
            ),
        )
        for bad in (
            {"part": "layout", "rule": "font", "texts": ["A"]},
            {"part": "layout", "rule": "titles", "texts": ["A"]},
            {"part": "layout", "rule": "list_style", "style": "stars"},
            {"part": "layout", "rule": "items"},
            {"part": "layout", "rule": "contains", "texts": []},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(
                    expectations.normalized_check("deck", {"method": "code", **bad})[0],
                    "judge",
                )

    def test_exact_texts_must_be_the_persons(self) -> None:
        ledger = expectations.Ledger("deck")
        said = ["Three slides titled «Before», «During» and «After», please."]
        ledger.apply(
            {
                "new": [
                    {
                        "statement": "titles",
                        "method": "code",
                        "part": "layout",
                        "rule": "titles",
                        "texts": ["Before", "During", "After"],
                    },
                    {
                        "statement": "invented",
                        "method": "code",
                        "part": "layout",
                        "rule": "titles",
                        "texts": ["Prepare", "Walk", "Tidy"],
                    },
                ]
            },
            1,
            said,
        )
        methods = [item.method for item in ledger.active()]
        self.assertEqual(methods, ["code", "judge"])


class OnTheBuiltFile(unittest.TestCase):
    def test_bullets_asked_cards_drawn_fail_then_bulleted_pass(self) -> None:
        bullets = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "list_style",
                "style": "bullets",
                "where": "each",
            },
        )
        _, cards = built(deck(False, True), ".pptx")
        _, listed = built(deck(True, True), ".pptx")
        failed = expectations.layout_result(bullets, cards)
        self.assertIs(failed.passed, False)
        self.assertIn("no list", failed.how)
        self.assertTrue(expectations.layout_result(bullets, listed).passed)

    def test_a_file_without_readable_text_is_left_to_the_judge(self) -> None:
        # A file whose pages are pictures gives code nothing to measure:
        # neither a pass nor a violation is claimed.
        from services.orchestrator.constraints.views import View

        contains = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "contains",
                "texts": ["Draft"],
                "where": "each",
            },
        )
        result = expectations.layout_result(contains, View("pdf", pages=3))
        self.assertIsNone(result.passed)

    def test_titles_counts_and_notes(self) -> None:
        _, on_slide = built(deck(True, False), ".pptx")
        _, in_notes = built(deck(True, True), ".pptx")
        titles = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "titles",
                "texts": ["Before", "During", "After"],
            },
        )
        three = requirement(
            "R2",
            {
                "method": "code",
                "part": "layout",
                "rule": "items",
                "count": 3,
                "where": "each",
            },
        )
        case = requirement(
            "R3",
            {
                "method": "code",
                "part": "layout",
                "rule": "contains",
                "texts": ["Case:"],
                "where": "each",
            },
        )
        self.assertTrue(expectations.layout_result(titles, on_slide).passed)
        self.assertTrue(expectations.layout_result(three, on_slide).passed)
        self.assertTrue(expectations.layout_result(case, on_slide).passed)
        self.assertIs(expectations.layout_result(case, in_notes).passed, False)

    def test_running_footer_of_reports(self) -> None:
        report = {
            "title": "Boat shed rota",
            "sections": [{"heading": "Monday", "paragraphs": ["Oars out at nine."]}],
        }
        footer = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "contains",
                "texts": ["Shed club"],
                "where": "footer",
            },
        )
        for suffix in (".docx", ".pdf"):
            with self.subTest(suffix=suffix):
                _, without = built(Content.model_validate(report), suffix)
                _, with_footer = built(
                    Content.model_validate({**report, "footer": "Shed club"}), suffix
                )
                self.assertIs(expectations.layout_result(footer, without).passed, False)
                self.assertTrue(expectations.layout_result(footer, with_footer).passed)

    def test_boxes_drawn_in_a_pdf_are_left_to_the_judge(self) -> None:
        content = Content.model_validate(
            {
                "title": "Kit",
                "sections": [{"heading": "Bag", "bullets": ["[ ] Torch", "[ ] Map"]}],
            }
        )
        boxes = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "list_style",
                "style": "checkboxes",
            },
        )
        _, pdf = built(content, ".pdf")
        _, document = built(content, ".docx")
        self.assertIsNone(expectations.layout_result(boxes, pdf).passed)
        self.assertTrue(expectations.layout_result(boxes, document).passed)

    def test_labelled_rendered_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            rows = []
            for name, path, raw, met in measure.rendered_cases(Path(directory)):
                view = file_view(path)
                verdict = (
                    None
                    if view is None
                    else measure.checks.check(measure._constraint(raw), view).passed
                )
                rows.append((name, met, verdict))
        tally = measure._tally(rows)
        self.assertEqual(tally["wrong"], [])


class PerUnitCounts(unittest.TestCase):
    def test_word_lengths_are_measured_per_sheet_and_totals_whole(self) -> None:
        def sheets(counts: tuple[int, ...]) -> object:
            sections = [
                {
                    "heading": heading,
                    "paragraphs": [
                        "A short sentence of ordinary words. " * (count // 7)
                    ],
                    "page_break": True,
                }
                for heading, count in zip(("Lantern", "Kettle", "Ferry"), counts)
            ]
            content = Content.model_validate({"title": "Sheets", "sections": sections})
            return built(content, ".pdf")[1]

        _, per_sheet_check = expectations.normalized_check(
            "document",
            {
                "method": "code",
                "part": "size",
                "unit": "words",
                "count": 200,
                "relation": "about",
                "statement": "180 to 220 words per sheet",
            },
        )
        per_sheet = expectations.Requirement(
            "R1",
            "180 to 220 words per sheet",
            1,
            method="code",
            check=per_sheet_check,
        )
        _, total_check = expectations.normalized_check(
            "document",
            {
                "method": "code",
                "part": "size",
                "unit": "words",
                "count": 600,
                "relation": "about",
                "statement": "600 words in total",
            },
        )
        total = expectations.Requirement(
            "R2",
            "600 words in total",
            1,
            method="code",
            check=total_check,
        )
        met = sheets((200, 200, 200))
        self.assertTrue(
            expectations.size_result(
                per_sheet, None, "", {"words_per_unit": [200, 200, 200]}
            ).passed
        )
        self.assertTrue(
            expectations.size_result(total, None, "", {"words": 600}).passed
        )
        short = expectations.size_result(
            per_sheet, None, "", {"words_per_unit": [200, 120, 200]}
        )
        self.assertIs(short.passed, False)
        self.assertIn("unit 2 has 120 words", short.how)
        self.assertEqual(expectations.words_per_unit(met), [168, 168, 168])

    def test_built_file_measures_words_on_each_unit(self) -> None:
        content = Content.model_validate(
            {
                "title": "Sheets",
                "sections": [
                    {
                        "heading": heading,
                        "paragraphs": ["A short sentence of ordinary words. " * 24],
                        "page_break": True,
                    }
                    for heading in ("Lantern", "Kettle", "Ferry")
                ],
            }
        )
        raw, _ = built(content, ".pdf")
        ledger = expectations.Ledger("document")
        ledger.apply(
            {
                "new": [
                    {
                        "statement": "180 to 220 words per sheet",
                        "quote": "180 to 220 words per sheet",
                        "method": "code",
                        "part": "size",
                        "unit": "words",
                        "count": 200,
                        "relation": "about",
                        "where": "each",
                    }
                ]
            },
            1,
            ["180 to 220 words per sheet"],
        )
        measures = asyncio.run(
            expectations.file_measures(
                content,
                "A short sentence of ordinary words. " * 72,
                ".pdf",
                raw,
                {"words"},
                30,
                ledger,
            )
        )
        self.assertEqual(measures["words_per_unit"], [144, 144, 144])

    def test_per_unit_word_extraction_keeps_its_scope(self) -> None:
        for statement in (
            "180 to 220 words per sheet",
            "180 à 220 mots par fiche",
            "180 bis 220 Wörter pro Seite",
            "180 a 220 palabras por página",
        ):
            method, check = expectations.normalized_check(
                "document",
                {
                    "method": "code",
                    "part": "size",
                    "unit": "words",
                    "count": 200,
                    "relation": "about",
                    "statement": statement,
                },
            )
            self.assertEqual(method, "code")
            self.assertEqual(check.get("where"), "each")

    def test_page_counts_are_checked_per_page_and_totals_whole(self) -> None:
        pages = []
        for heading in ("North", "East", "West"):
            pages.append(
                {
                    "heading": heading,
                    "bullets": [
                        "[ ] Check the tide",
                        "[ ] Close the gate",
                        "[ ] Log the time",
                        "[ ] Call the harbour",
                    ],
                    "page_break": True,
                }
            )
        content = Content.model_validate({"title": "Harbour checks", "sections": pages})
        _, view = built(content, ".pdf")
        per_page = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "items",
                "count": 4,
                "where": "each",
            },
        )
        total = requirement(
            "R2",
            {
                "method": "code",
                "part": "layout",
                "rule": "items",
                "count": 12,
            },
        )
        self.assertTrue(expectations.layout_result(per_page, view).passed)
        self.assertTrue(expectations.layout_result(total, view).passed)
        self.assertEqual(
            expectations.layout_part_scoped([per_page, total]),
            set(),
        )

    def test_a_count_without_unit_met_on_every_sheet_is_no_gap(self) -> None:
        # The extraction split "a section with exactly 4 checkboxes" on each
        # sheet into "exactly 4 checkboxes" with no unit (staging -214): the
        # 12 boxes of the whole file must not be reported as a gap.
        def sheets(counts: tuple[int, ...]) -> object:
            sections = [
                {
                    "heading": heading,
                    "bullets": [f"[ ] Task {n}" for n in range(count)],
                    "page_break": True,
                }
                for heading, count in zip(("Lantern", "Kettle", "Ferry"), counts)
            ]
            content = Content.model_validate({"title": "Sheets", "sections": sections})
            return built(content, ".pdf")[1]

        unit_less = requirement(
            "R1",
            {"method": "code", "part": "layout", "rule": "items", "count": 4},
        )
        self.assertTrue(expectations.layout_result(unit_less, sheets((4, 4, 4))).passed)
        # One sheet short: still a real gap.
        self.assertIs(
            expectations.layout_result(unit_less, sheets((4, 3, 4))).passed, False
        )

    def test_a_short_page_names_its_own_count(self) -> None:
        content = Content.model_validate(
            {
                "title": "Garden rota",
                "sections": [
                    {
                        "heading": "Morning",
                        "bullets": ["[ ] Water", "[ ] Weed"],
                        "page_break": True,
                    },
                    {
                        "heading": "Evening",
                        "bullets": ["[ ] Water", "[ ] Weed", "[ ] Cover"],
                        "page_break": True,
                    },
                ],
            }
        )
        _, view = built(content, ".pdf")
        four = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "items",
                "count": 4,
                "where": "each",
            },
        )
        result = expectations.layout_result(four, view)
        self.assertIs(result.passed, False)
        self.assertIn("page 1: 2 item(s)", result.how)

    def test_slide_counts_use_their_units(self) -> None:
        deck_content = deck(True, False)
        _, deck_view = built(deck_content, ".pptx")
        bullets = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "items",
                "count": 3,
                "where": "each",
            },
        )
        self.assertTrue(expectations.layout_result(bullets, deck_view).passed)

    def test_a_named_subpart_is_not_counted_as_a_bullet(self) -> None:
        _, view = built(subpart_deck(), ".pptx")
        three = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "items",
                "count": 3,
                "where": "each",
            },
        )
        subheading = requirement(
            "R2",
            {
                "method": "code",
                "part": "layout",
                "rule": "contains",
                "texts": ["Field note"],
                "where": "each",
            },
        )
        self.assertTrue(expectations.layout_result(three, view).passed)
        self.assertTrue(expectations.layout_result(subheading, view).passed)

    def test_a_missing_named_subpart_names_its_slide(self) -> None:
        _, view = built(subpart_deck(missing=True), ".pptx")
        subheading = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "contains",
                "texts": ["Field note"],
                "where": "each",
            },
        )
        result = expectations.layout_result(subheading, view)
        self.assertIs(result.passed, False)
        self.assertIn("page 2", result.how)


class InTheLedger(unittest.TestCase):
    def test_an_exclusion_beside_a_placed_text_means_nowhere_else(self) -> None:
        # "Reference QX-2047 on slide 2 and nowhere else", extracted as two
        # requirements (staging -237): the exclusion is read on the other slides.
        def placed(*where: str) -> Content:
            return Content.model_validate(
                {
                    "title": "Garden club",
                    "sections": [
                        {
                            "heading": heading,
                            "bullets": POINTS,
                            "paragraphs": ["Reference QX-2047."]
                            if heading in where
                            else [],
                        }
                        for heading in ("Before", "During", "After")
                    ],
                }
            )

        on_two = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "contains",
                "texts": ["QX-2047"],
                "where": "slide:2",
            },
        )
        nowhere_else = requirement(
            "R2",
            {
                "method": "code",
                "part": "layout",
                "rule": "excludes",
                "texts": ["QX-2047"],
            },
        )
        self.assertEqual(
            expectations.layout_elsewhere([on_two, nowhere_else]), {"R2": 2}
        )
        each = requirement(
            "R3",
            {
                "method": "code",
                "part": "layout",
                "rule": "excludes",
                "texts": ["QX-2047"],
                "where": "each",
            },
        )
        # "On every other slide" may be extracted as an exclusion on each slide.
        self.assertEqual(expectations.layout_elsewhere([on_two, each]), {"R3": 2})
        # Without a place for the text, an exclusion keeps its whole-file reading.
        self.assertEqual(expectations.layout_elsewhere([nowhere_else]), {})
        _, only = built(placed("During"), ".pptx")
        _, twice = built(placed("During", "After"), ".pptx")
        self.assertTrue(expectations.layout_result(on_two, only).passed)
        self.assertIs(expectations.layout_result(nowhere_else, only).passed, False)
        self.assertTrue(expectations.layout_result(nowhere_else, only, 2).passed)
        failed = expectations.layout_result(nowhere_else, twice, 2)
        self.assertIs(failed.passed, False)
        self.assertIn("page or slide 3", failed.how)

        ledger = expectations.Ledger("deck")
        ledger.requirements = [on_two, nowhere_else]
        judged: list[Any] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            judged.append(payload)
            return {"text": '{"results": []}'}

        turn = expectations.TurnLedger("k", ledger, "profile", "en", complete=complete)
        raw, _ = built(placed("During"), ".pptx")
        view = expectations.file_view_of(raw, ".pptx")
        results = asyncio.run(
            turn.check_document(None, "text", 30.0, {}, "club.pptx", view)
        )
        self.assertTrue(all(result.passed for result in results))
        self.assertEqual(judged, [])

    def test_words_per_point_and_the_last_slide(self) -> None:
        # "No bullet point longer than N words" is a number of words per point,
        # never a number of points; "the last slide" is the built deck's last
        # (staging -242: both were read wrongly and the misses went unsaid).
        def deck_with(points: list[str], closing: str) -> Content:
            return Content.model_validate(
                {
                    "title": "Garden club",
                    "sections": [
                        {"heading": "Plan", "bullets": points},
                        {"heading": "Budget", "bullets": points},
                        {"heading": "Thanks", "paragraphs": [closing]},
                    ],
                }
            )

        short = ["Pack the crates", "Count the seeds", "Water the beds"]
        long = short[:2] + [
            "Water every bed twice before the evening walk starts today"
        ]
        at_most_six = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "item_words",
                "count": 6,
                "relation": "max",
                "where": "each",
            },
        )
        _, fine = built(deck_with(short, "See you soon."), ".pptx")
        _, wordy = built(deck_with(long, "See you soon."), ".pptx")
        self.assertTrue(expectations.layout_result(at_most_six, fine).passed)
        self.assertIs(expectations.layout_result(at_most_six, wordy).passed, False)
        self.assertIn(
            "words in each list item", expectations.describe_check(at_most_six)
        )
        on_last = requirement(
            "R2",
            {
                "method": "code",
                "part": "layout",
                "rule": "contains",
                "texts": ["See you soon."],
                "where": "last",
            },
        )
        _, other = built(deck_with(short, "Goodbye."), ".pptx")
        self.assertEqual(on_last.check["where"], "last")
        self.assertTrue(expectations.layout_result(on_last, fine).passed)
        self.assertIs(expectations.layout_result(on_last, other).passed, False)

    def test_check_document_reads_the_view_and_judges_the_undecided(self) -> None:
        raw, _ = built(deck(False, True), ".pptx")
        ledger = expectations.Ledger("deck")
        ledger.requirements = [
            requirement(
                "R1",
                {
                    "method": "code",
                    "part": "layout",
                    "rule": "list_style",
                    "style": "bullets",
                    "where": "each",
                },
            ),
            requirement(
                "R2",
                {
                    "method": "code",
                    "part": "layout",
                    "rule": "list_style",
                    "style": "checkboxes",
                },
            ),
        ]
        judged: list[Any] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            judged.append(payload)
            return {
                "text": '{"results": [{"id": "R2", "met": false, "why": "no boxes"}]}'
            }

        turn = expectations.TurnLedger("k", ledger, "profile", "en", complete=complete)
        view = expectations.file_view_of(raw, ".pptx")
        results = asyncio.run(
            turn.check_document(None, "text", 30.0, {}, "walk.pptx", view)
        )
        by_id = {result.id: result for result in results}
        self.assertIs(by_id["R1"].passed, False)
        self.assertIn("no list", by_id["R1"].how)
        # Both failed code readings go to one reviewer call as leads; the
        # reviewer confirms R2, and R1, left without a verdict, keeps the code
        # failure.
        self.assertIs(by_id["R2"].passed, False)
        self.assertEqual(len(judged), 1)
        sent = json.loads(judged[0]["messages"][-1]["content"])["requirements"]
        self.assertEqual([item["id"] for item in sent], ["R1", "R2"])
        self.assertTrue(all("code_reading" in item for item in sent))
        self.assertEqual(turn.code_failed_confirmed, 1)
        self.assertIn("bulleted", expectations.describe_check(ledger.requirements[0]))

    def test_bullets_asked_draw_lists(self) -> None:
        ledger = expectations.Ledger("deck")
        ledger.requirements = [
            requirement(
                "R1",
                {
                    "method": "code",
                    "part": "layout",
                    "rule": "list_style",
                    "style": "bullets",
                    "where": "each",
                },
            )
        ]
        tools = SimpleNamespace(
            expectations=expectations.TurnLedger("k", ledger, "p", "en")
        )
        content = expectations.bulleted_as_asked(tools, "walk.pptx", deck(False, True))
        self.assertTrue(all(section.bulleted for section in content.sections))
        _, view = built(content, ".pptx")
        check = requirement(
            "R1",
            {
                "method": "code",
                "part": "layout",
                "rule": "list_style",
                "style": "bullets",
                "where": "each",
            },
        )
        self.assertTrue(expectations.layout_result(check, view).passed)

    def test_outline_carries_bulleted(self) -> None:
        outline = PresentationOutline.model_validate(
            {
                "title": "Walk",
                "slides": [{"title": "Before", "bullets": POINTS, "bulleted": True}],
            }
        )
        self.assertTrue(outline.content().sections[0].bulleted)


class UnitFacts(unittest.TestCase):
    """The reviewer of a failed code reading gets the counts code made on each
    slide or section (staging -224: counting on the text, it passed slides
    with 2 or 5 bullets where 4 were asked)."""

    def test_each_slide_is_counted(self) -> None:
        content = Content.model_validate(
            {
                "title": "Lantern walk",
                "sections": [
                    {"heading": "Before", "bullets": ["Pack", "Count", "Light"]},
                    {"heading": "During", "bullets": ["Walk", "Sing"]},
                ],
            }
        )
        _, view = built(content, ".pptx")
        units = expectations.unit_facts(view)
        assert units is not None
        self.assertEqual([unit["points"] for unit in units], [3, 2])
        self.assertIn("Before", units[0]["headings"])
        self.assertIn("During", units[1]["headings"])

    def test_each_section_of_a_document_is_counted(self) -> None:
        content = Content.model_validate(
            {
                "title": "Lantern walk",
                "sections": [
                    {"heading": "Before", "paragraphs": ["Pack the crate.", "Count."]},
                    {"heading": "After", "bullets": ["Tidy", "Thank"]},
                ],
            }
        )
        _, view = built(content, ".docx")
        units = expectations.unit_facts(view)
        assert units is not None
        by_heading = {unit["headings"][0]: unit for unit in units if unit["headings"]}
        self.assertEqual(by_heading["Before"]["points"], 2)
        self.assertEqual(by_heading["After"]["points"], 2)

    def test_the_reviewer_of_a_failed_reading_gets_the_units(self) -> None:
        raw, view = built(deck(True, False), ".pptx")
        ledger = expectations.Ledger("deck")
        ledger.requirements = [
            requirement(
                "R1",
                {
                    "method": "code",
                    "part": "layout",
                    "rule": "list_style",
                    "style": "checkboxes",
                },
            )
        ]
        sent: list[dict[str, Any]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            sent.append(json.loads(payload["messages"][-1]["content"]))
            return {"text": '{"results": [{"id": "R1", "met": false, "why": "no"}]}'}

        turn = expectations.TurnLedger("k", ledger, "profile", "en", complete=complete)
        asyncio.run(turn.check_document(None, "text", 30.0, {}, "walk.pptx", view))
        self.assertEqual(len(sent), 1)
        headings = [h for unit in sent[0]["facts"]["units"] for h in unit["headings"]]
        self.assertIn("During", headings)


class FromUnit(unittest.TestCase):
    """A rule from slide n on: the cover is not one of the slides asked
    (staging -229..-231: every such deck failed on its cover)."""

    def deck_view(self) -> Any:
        content = Content.model_validate(
            {
                "title": "Lantern walk",
                "sections": [
                    {"heading": "Lantern walk", "bullets": ["A walk at dusk"]},
                    {"heading": "Goals", "bullets": ["Meet", "Walk", "Sing"]},
                    {"heading": "Budget", "bullets": ["Crate", "Wax", "Map"]},
                    {"heading": "Risks", "bullets": ["Rain", "Wind", "Dark"]},
                ],
            }
        )
        return built(content, ".pptx")[1]

    def rule(self, check: dict[str, Any]) -> Any:
        method, normal = expectations.normalized_check("deck", check)
        assert method == "code", check
        return expectations.Requirement(
            "R1", "statement", 1, method=method, check=normal
        )

    def test_items_from_the_second_slide(self) -> None:
        view = self.deck_view()
        base = {
            "method": "code",
            "part": "layout",
            "rule": "items",
            "count": 3,
            "where": "each",
        }
        self.assertIs(expectations.layout_result(self.rule(base), view).passed, False)
        self.assertIs(
            expectations.layout_result(self.rule({**base, "from": 2}), view).passed,
            True,
        )

    def test_titles_from_the_second_slide(self) -> None:
        view = self.deck_view()
        check = {
            "method": "code",
            "part": "layout",
            "rule": "titles",
            "texts": ["Goals", "Budget", "Risks"],
        }
        self.assertIs(expectations.layout_result(self.rule(check), view).passed, False)
        self.assertIs(
            expectations.layout_result(self.rule({**check, "from": 2}), view).passed,
            True,
        )
        wrong = {**check, "texts": ["Budget", "Goals", "Risks"], "from": 2}
        self.assertIs(expectations.layout_result(self.rule(wrong), view).passed, False)


if __name__ == "__main__":
    unittest.main()
