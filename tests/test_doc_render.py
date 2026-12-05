"""Offline acceptance tests for the Task H renderer."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import patch
from zipfile import ZipFile

from docx import Document
from openpyxl import load_workbook
from PIL import Image
from pptx import Presentation
from pydantic import ValidationError
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject
from pypdf.errors import PdfReadError

from packages.doc_render import (
    Content,
    Section,
    Table,
    Chart,
    VerificationError,
    render,
    verify,
)
from packages.doc_render.layout import HEIGHT, MARGIN, SLIDE, pages, report_geometry


class DocumentRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.environment = patch.dict(os.environ, {"ATLAS_SEARCH_PROVIDER": "serpapi"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        Image.new("RGB", (100, 50), (20, 90, 160)).save(self.root / "figure.png")
        self.fixture = json.loads(
            (Path(__file__).parent / "fixtures/doc_render.json").read_text()
        )
        self.content = Content.model_validate(self.fixture)

    def test_formats_reopen_preserve_content_and_are_deterministic(self) -> None:
        # A PDF report flows on A4 pages: the three sections of the fixture fit
        # on one page, where the deck has a slide per section.
        report_pages = len(
            pages(self.content, self.root, geometry=report_geometry(self.content))
        )
        for suffix, count in (
            ("pptx", 3),
            ("pdf", report_pages),
            ("docx", 1),
            ("xlsx", 2),
        ):
            with self.subTest(format=suffix):
                first = self.root / f"first.{suffix}"
                result = render(self.content, first, image_root=self.root)
                self.assertEqual(result.count, count)
                self.assertTrue(all(value.strip() for value in result.text))
                self.assertEqual(result.pagination_verified, suffix in {"pdf", "pptx"})
                second = self.root / f"second.{suffix}"
                with patch("time.time", return_value=2_000_000_000):
                    render(self.content, second, image_root=self.root)
                self.assertEqual(first.read_bytes(), second.read_bytes())
                if suffix != "pdf":
                    with ZipFile(first) as archive:
                        self.assertIsNone(archive.testzip())
                verify(first, expected=self.content, expected_count=count)

    def test_content_only_and_literal_spreadsheet_cells(self) -> None:
        content = Content(
            title="Provided title",
            sections=(
                Section(
                    heading="Provided heading",
                    paragraphs=("=1+1", "@SUM(A1)", "+42", "-42"),
                ),
            ),
        )
        for suffix in ("pdf", "pptx", "docx", "xlsx"):
            path = self.root / f"literal.{suffix}"
            result = render(content, path, image_root=self.root)
            if suffix == "pptx":
                # A deck adds its footer (the title again) and slide numbers.
                written = "".join("".join(result.text).split())
                for text in content.texts():
                    self.assertIn("".join(text.split()), written)
                continue
            self.assertEqual(
                "".join("".join(result.text).split()),
                "".join("".join(content.texts()).split()),
            )
        workbook = load_workbook(self.root / "literal.xlsx", data_only=False)
        self.addCleanup(workbook.close)
        self.assertEqual(workbook.worksheets[0]["A3"].value, "=1+1")
        self.assertTrue(
            all(cell.data_type == "s" for row in workbook.worksheets[0] for cell in row)
        )

    def test_workbooks_keep_requested_native_charts(self) -> None:
        cases = (
            ("Ventas por ciudad", "Ventas", ("Norte", "Sur"), (12, 27)),
            ("Städtevergleich", "Einwohner", ("Alt", "Neu"), (3.5, 7.25)),
        )
        for title, heading, labels, values in cases:
            with self.subTest(title=title):
                content = Content(
                    title=title,
                    sections=(
                        Section(
                            heading=heading,
                            chart=Chart(title=heading, labels=labels, values=values),
                        ),
                    ),
                )
                path = self.root / "charts.xlsx"
                render(content, path, image_root=self.root)
                workbook = load_workbook(path, data_only=False)
                self.addCleanup(workbook.close)
                sheet = workbook.worksheets[0]
                self.assertEqual(len(getattr(sheet, "_charts", ())), 1)
                self.assertEqual(workbook.worksheets[0]["A1"].value, title)
                self.assertEqual(workbook.worksheets[0]["B5"].value, values[0])
                self.assertEqual(workbook.worksheets[0]["B6"].value, values[1])
                verify(path, expected=content)

    def test_inline_html_is_read_by_every_non_html_format(self) -> None:
        content = Content(
            title="Instrucciones de la tarjeta",
            sections=(
                Section(
                    heading="Zubereitung",
                    paragraphs=("<b>Warning</b>: check the tyres", "x < y > z"),
                    bullets=("=> see *.txt",),
                    tables=(
                        Table(
                            headers=("Étape", "Anweisung"),
                            rows=(
                                ("Première", "Step one<br>Step two"),
                                ("Deuxième", "<span>Unknown</span> tag"),
                                ("Troisième", "<u>Reifen</u> prüfen"),
                            ),
                        ),
                    ),
                ),
            ),
        )
        for suffix in ("pdf", "pptx", "docx", "xlsx"):
            with self.subTest(format=suffix):
                path = self.root / f"inline-html.{suffix}"
                result = render(content, path, image_root=self.root)
                written = "\n".join(result.text)
                self.assertNotIn("<br>", written)
                self.assertNotIn("<b>", written)
                self.assertNotIn("<span>", written)
                self.assertIn("Step one", written)
                self.assertIn("Step two", written)
                self.assertIn("Warning: check the tyres", written)
                self.assertIn("Unknown tag", written)
                self.assertIn("x < y > z", written)
                self.assertIn("=> see *.txt", written)
                verify(path, expected=content, expected_count=result.count)

        document = Document(str(self.root / "inline-html.docx"))
        warning = next(
            paragraph
            for paragraph in document.paragraphs
            if "Warning" in paragraph.text
        )
        self.assertTrue(all(run.bold for run in warning.runs if run.text == "Warning"))
        cell = document.tables[0].rows[1].cells[1]
        self.assertEqual(cell.text, "Step one\nStep two")

        deck = Presentation(str(self.root / "inline-html.pptx"))
        table = next(
            shape.table
            for slide in deck.slides
            for shape in slide.shapes
            if getattr(shape, "has_table", False)
        )
        cell = table.rows[1].cells[1]
        self.assertEqual(cell.text_frame.text, "Step one\x0bStep two")

        workbook = load_workbook(self.root / "inline-html.xlsx", data_only=False)
        self.addCleanup(workbook.close)
        self.assertEqual(workbook.worksheets[0]["B2"].value, "Step one\nStep two")

    def test_heading_prefixes_preserve_all_sections(self) -> None:
        content = Content(
            title="Provided title",
            sections=tuple(
                Section(heading=f"Section {index}", paragraphs=(f"Body {index}",))
                for index in range(1, 11)
            ),
        )
        for suffix in ("pdf", "pptx"):
            path = self.root / f"prefixes.{suffix}"
            render(content, path, image_root=self.root)
            count = (
                len(pages(content, self.root, geometry=report_geometry(content)))
                if suffix == "pdf"
                else 10
            )
            result = verify(path, expected=content, expected_count=count)
            self.assertIn("Section 10", result.text[-1])
        # A presentation delivered as PDF keeps one page per slide.
        path = self.root / "slides.pdf"
        render(content, path, image_root=self.root, slides=True)
        verify(path, expected=content, expected_count=10)

    def test_schema_rejects_empty_ragged_and_unknown_content(self) -> None:
        for data in (
            {"title": "x", "sections": []},
            {"title": "x", "sections": [{"heading": "x"}]},
            {"title": " ", "sections": [{"heading": "x", "bullets": ["x"]}]},
            {"title": "x", "sections": [{"heading": "x", "bullets": ["\x00"]}]},
            {
                "title": "x",
                "sections": [
                    {
                        "heading": "x",
                        "tables": [{"headers": ["a", "b"], "rows": [["a"]]}],
                    }
                ],
            },
            {**self.fixture, "invented": True},
        ):
            with self.subTest(data=data), self.assertRaises(ValidationError):
                Content.model_validate(data)

    def test_image_boundaries_and_atomic_failure(self) -> None:
        destination = self.root / "existing.pdf"
        destination.write_bytes(b"original")
        (self.root / "escape.png").symlink_to(Path(__file__).resolve())
        for value in ("missing.png", "escape.png", str(self.root / "figure.png")):
            data = json.loads(json.dumps(self.fixture))
            data["sections"][0]["images"] = [value]
            with (
                self.subTest(path=value),
                self.assertRaises((ValueError, FileNotFoundError)),
            ):
                render(Content.model_validate(data), destination, image_root=self.root)
            self.assertEqual(destination.read_bytes(), b"original")

    def test_pagination_and_no_silent_truncation(self) -> None:
        content = Content(
            title="Long content",
            sections=(
                Section(
                    heading="Source heading",
                    paragraphs=tuple(
                        f"Paragraph {i}: " + "longword " * 60 for i in range(18)
                    ),
                ),
            ),
        )
        layout = pages(content, self.root)
        self.assertGreater(len(layout), 2)
        for page in layout:
            self.assertTrue(
                all(item.top + item.block.height <= HEIGHT - MARGIN for item in page)
            )
        report = pages(content, self.root, geometry=report_geometry(content))
        self.assertGreater(len(report), 1)
        path = self.root / "long.pdf"
        render(content, path, image_root=self.root)
        verify(
            path, expected=content, expected_count=len(report), require_pagination=True
        )
        # A deck continues a long text on further slides under the same title
        # (deck.chunked): every paragraph is there, none shrunk out of sight.
        path = self.root / "long.pptx"
        render(content, path, image_root=self.root)
        checked = verify(path, expected=content, require_pagination=True)
        self.assertGreater(checked.count, 2)
        self.assertTrue(all("Source heading" in text for text in checked.text))

    def test_a_pdf_report_flows_on_a4_and_does_not_repeat_headings(self) -> None:
        # Staging 2026-11-12: a short report took 16 slide-size pages, one section
        # per page and a repeated heading on each continuation.
        content = Content(
            title="Short report",
            sections=tuple(
                Section(
                    heading=f"Part {index}",
                    paragraphs=("A paragraph of the report. " * 12,),
                    bullets=("First point", "Second point"),
                )
                for index in range(1, 9)
            ),
        )
        report = pages(content, self.root, geometry=report_geometry(content))
        self.assertLessEqual(len(report), 2)
        self.assertEqual(len(pages(content, self.root, geometry=SLIDE)), 8)
        path = self.root / "short.pdf"
        render(content, path, image_root=self.root)
        result = verify(path, expected=content, expected_count=len(report))
        self.assertEqual(sum(text.count("Part 3") for text in result.text), 1)
        from pypdf import PdfReader

        box = PdfReader(str(path)).pages[0].mediabox
        self.assertLess(float(box.width), float(box.height))

    def test_a_wide_table_puts_the_report_in_landscape(self) -> None:
        months = ["Item", *(f"M{index}" for index in range(1, 13)), "Total"]
        content = Content.model_validate(
            {
                "title": "Budget",
                "sections": [
                    {
                        "heading": "Costs",
                        "tables": [
                            {
                                "headers": months,
                                "rows": [["Rent", *["1 250,00 €"] * 13]],
                            }
                        ],
                    }
                ],
            }
        )
        self.assertGreater(
            report_geometry(content).width, report_geometry(content).height
        )

    def test_verification_rejects_empty_corrupt_missing_and_wrong_count(self) -> None:
        path = self.root / "blank.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=720, height=405)
        writer.write(path)
        with self.assertRaisesRegex(VerificationError, "empty"):
            verify(path)
        path.write_bytes(b"invalid")
        with self.assertRaises(PdfReadError):
            verify(path)
        path = self.root / "blank.pptx"
        deck = Presentation()
        deck.slides.add_slide(deck.slide_layouts[6])
        deck.save(str(path))
        with self.assertRaisesRegex(VerificationError, "empty"):
            verify(path)
        path = self.root / "valid.pdf"
        render(self.content, path, image_root=self.root)
        with self.assertRaisesRegex(VerificationError, "unit_count_mismatch"):
            verify(path, expected_count=99)
        missing = Content(title="Absent source text", sections=self.content.sections)
        with self.assertRaisesRegex(VerificationError, "missing_expected_text"):
            verify(path, expected=missing)
        for suffix in ("docx", "xlsx"):
            path = self.root / f"office.{suffix}"
            render(self.content, path, image_root=self.root)
            with self.assertRaisesRegex(
                VerificationError, "office_layout_engine_required"
            ):
                verify(path, require_pagination=True)

    def test_images_and_pdf_font_are_embedded(self) -> None:
        for suffix in ("pdf", "pptx", "docx", "xlsx"):
            render(self.content, self.root / f"images.{suffix}", image_root=self.root)
        reader = PdfReader(self.root / "images.pdf")
        self.assertEqual(sum(len(page.images) for page in reader.pages), 1)
        embedded = []
        for page in reader.pages:
            resources = cast(DictionaryObject, page["/Resources"])
            fonts = cast(DictionaryObject, resources["/Font"])
            for reference in fonts.values():
                font = cast(DictionaryObject, reference.get_object())
                if "/FontDescriptor" in font:
                    descriptor = cast(DictionaryObject, font["/FontDescriptor"])
                    embedded.append("/FontFile2" in descriptor)
        self.assertTrue(embedded)
        self.assertTrue(all(embedded))
        document = Document(str(self.root / "images.docx"))
        self.assertEqual(len(document.inline_shapes), 1)
        for suffix in ("pptx", "xlsx"):
            with ZipFile(self.root / f"images.{suffix}") as archive:
                self.assertEqual(
                    sum("/media/" in name for name in archive.namelist()), 1
                )

    def test_unsupported_glyph_and_huge_heading_fail(self) -> None:
        # A script the face does not cover is refused when laid out; without
        # an emoji font an emoji is dropped, so a title made of one only is
        # blank and refused.
        for title in ("\u4e2d\u6587", "x" * 4000):
            content = Content(title=title, sections=self.content.sections)
            with self.assertRaises(ValueError):
                render(content, self.root / "reject.pdf", image_root=self.root)
        from unittest import mock

        from packages.doc_render import emoji

        try:
            with mock.patch.dict(os.environ, {"ATLAS_EMOJI_FONT": ""}):
                emoji.reset()
                with self.assertRaises(ValueError):
                    Content(title=chr(0x1F680), sections=self.content.sections)
        finally:
            emoji.reset()

    def test_emoji_are_drawn_as_pictures_in_a_pdf(self) -> None:
        # Staging 2026-11-16: a picture book asked with one emoji per word was
        # delivered without a single emoji.
        from packages.doc_render import emoji
        from pypdf import PdfReader

        if emoji.font_path() is None:
            self.skipTest("no colour emoji font on this system")
        content = Content.model_validate(
            {
                "title": "Picture book",
                "sections": [
                    {"heading": "\U0001f414 Hen", "paragraphs": ["\U0001f414", "hen"]},
                    {
                        "heading": "\U0001f34e Apple",
                        "paragraphs": ["\U0001f34e", "apple"],
                    },
                ],
            }
        )
        path = self.root / "pictures.pdf"
        result = render(content, path, image_root=self.root)
        self.assertEqual(result.unit, "page")
        page = PdfReader(path).pages[0]
        self.assertEqual(len(page.images), 2)  # one picture per distinct emoji
        text = page.extract_text()
        self.assertIn("Hen", text)
        self.assertNotIn("\U0001f414", text)
        for suffix in (".docx", ".pptx"):
            other = render(
                content, self.root / f"pictures{suffix}", image_root=self.root
            )
            self.assertIn("\U0001f414", "".join(other.text))
