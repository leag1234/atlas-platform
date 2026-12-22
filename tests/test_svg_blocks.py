"""A drawing written as SVG code is shown as a picture (production 2026-12-22)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from services.orchestrator import svg_blocks

DRAWING = (
    '<svg viewBox="0 0 120 40" xmlns="http://www.w3.org/2000/svg">'
    '<defs><marker id="a"/></defs>'
    '<rect x="2" y="2" width="40" height="20" fill="url(#a)"/>'
    '<text x="5" y="15">Battery</text></svg>'
)


class SvgBlocks(unittest.TestCase):
    def setUp(self) -> None:
        stored = patch(
            "services.orchestrator.image_store.store_svg",
            side_effect=lambda svg: "https://example.org/images/svg/" + "a" * 32,
        )
        self.store = stored.start()
        self.addCleanup(stored.stop)

    def test_a_fenced_drawing_becomes_its_picture_and_a_download(self) -> None:
        images: list[dict[str, str]] = []
        text = (
            "Here is the circuit:\n\n```svg\n" + DRAWING + "\n```\n\nThe current flows."
        )
        out = svg_blocks.as_pictures(text, images, "fr")
        self.assertNotIn("<svg", out)
        self.assertIn("![Dessin](https://example.org/images/svg/", out)
        self.assertIn("?download=1", out)
        self.assertEqual(images[0]["kind"], "answer_svg")
        self.assertIn("The current flows.", out)

    def test_an_untagged_or_xml_fence_holding_svg_is_converted_too(self) -> None:
        for tag in ("", "xml", "html"):
            with self.subTest(tag=tag):
                out = svg_blocks.as_pictures(f"```{tag}\n{DRAWING}\n```", [], "en")
                self.assertIn("![Drawing]", out)

    def test_code_of_other_languages_is_left_as_written(self) -> None:
        for block in (
            "```python\nprint('<svg>')\n```",
            "```mermaid\ngraph LR\nA-->B\n```",
        ):
            with self.subTest(block=block):
                self.assertEqual(svg_blocks.as_pictures(block, [], "en"), block)
        self.store.assert_not_called()

    def test_unsafe_or_broken_svg_is_never_stored(self) -> None:
        for svg in (
            '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><rect onload="x()"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><image href="https://tracker.example/p.png"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><foreignObject/></svg>',
            "<svg><rect></svg>",
        ):
            with self.subTest(svg=svg[:40]):
                block = f"```svg\n{svg}\n```"
                self.assertEqual(svg_blocks.as_pictures(block, [], "en"), block)
        self.store.assert_not_called()


if __name__ == "__main__":
    unittest.main()
