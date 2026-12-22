"""A drawing written as SVG code is shown as a picture (production 2026-12-22)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from services.orchestrator import svg_blocks

DRAWING = (
    '<svg viewBox="0 0 120 40" xmlns="http://www.w3.org/2000/svg">'
    "<title>Lantern circuit</title>"
    '<rect x="2" y="2" width="40" height="20"/>'
    '<text x="5" y="15">Cell</text></svg>'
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
        text = "Voici le circuit :\n\n```svg\n" + DRAWING + "\n```\n\nLe courant passe."
        out = svg_blocks.as_pictures(text, images, "fr")
        self.assertNotIn("<svg", out)
        self.assertIn("![Lantern circuit](https://example.org/images/svg/", out)
        self.assertIn("Télécharger diagram.svg", out)
        self.assertIn("?download=1", out)
        self.assertEqual(images[0]["kind"], "drawing_svg")
        self.assertIn("Le courant passe.", out)

    def test_any_fence_holding_an_svg_document_is_converted(self) -> None:
        for tag in ("", "xml", "html", "svg"):
            with self.subTest(tag=tag):
                out = svg_blocks.as_pictures(f"```{tag}\n{DRAWING}\n```", [], "en")
                self.assertIn("![Lantern circuit]", out)
                self.assertIn("Download diagram.svg", out)

    def test_other_code_and_broken_svg_are_left_as_written(self) -> None:
        for block in (
            "```python\nprint('<svg>')\n```",
            "```mermaid\ngraph LR\nA-->B\n```",
            "```svg\n<svg><rect></svg>\n```",
            "```\n<div>not a drawing</div>\n```",
        ):
            with self.subTest(block=block):
                self.assertEqual(svg_blocks.as_pictures(block, [], "en"), block)
        self.store.assert_not_called()


class Streamed(unittest.TestCase):
    def test_a_block_streamed_in_pieces_becomes_one_picture(self) -> None:
        from services.orchestrator.image_truth import ImageVerifier

        answer = "Le schéma :\n\n```svg\n" + DRAWING + "\n```\n\nVoilà."
        images: list[dict[str, str]] = []
        verifier = ImageVerifier()
        shown = ""
        with patch(
            "services.orchestrator.image_store.store_svg",
            return_value="https://example.org/images/svg/" + "c" * 32,
        ) as store:
            for start in range(0, len(answer), 7):
                chunk = verifier.feed(answer[start : start + 7], set())
                shown += svg_blocks.as_pictures(chunk, images, "fr")
            shown += svg_blocks.as_pictures(
                verifier.feed("", set(), final=True), images, "fr"
            )
            # The recorded answer converts the same block to the same file.
            recorded = svg_blocks.as_pictures(answer, images, "fr")
        self.assertNotIn("<svg", shown)
        self.assertIn("![Lantern circuit](https://example.org/images/svg/", shown)
        self.assertIn("Voilà.", shown)
        self.assertEqual(store.call_count, 1)
        self.assertEqual(len(images), 1)
        self.assertIn(images[0]["reference"], recorded)


class ServedInert(unittest.TestCase):
    def test_stored_svg_is_served_with_a_sandboxing_policy(self) -> None:
        import tempfile
        from pathlib import Path

        from services.orchestrator import image_store

        with tempfile.TemporaryDirectory() as root:
            key = "b" * 32
            Path(root, key + ".svg").write_text(
                '<svg xmlns="http://www.w3.org/2000/svg"><script>x()</script></svg>'
            )
            with patch.object(image_store, "directory", return_value=Path(root)):
                response = image_store.generated_svg(key)
        policy = response.headers["Content-Security-Policy"]
        self.assertIn("sandbox", policy)
        self.assertIn("default-src 'none'", policy)


if __name__ == "__main__":
    unittest.main()
