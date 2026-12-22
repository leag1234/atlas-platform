"""A picture written with the address it was fetched from shows its stored copy (staging 2026-12-22)."""

from __future__ import annotations

import unittest

from services.orchestrator.image_truth import (
    ImageVerifier,
    image_copies,
    verified_images,
)

STORED = "https://atlas.example/images/" + "d" * 32
WEB = "https://shop.example/media/ridgeline-vest-6l.jpg"
IMAGES: list[dict[str, object]] = [
    {"reference": STORED, "kind": "web_image", "fetched_url": WEB}
]


class PictureCopies(unittest.TestCase):
    def test_the_web_address_becomes_the_stored_copy(self) -> None:
        text = f"The Ridgeline vest:\n\n![Ridgeline 6 L]({WEB})\n\nAbout 140 EUR."
        out = verified_images(text, {STORED}, image_copies(IMAGES))
        self.assertIn(f"![Ridgeline 6 L]({STORED})", out)
        self.assertNotIn(WEB, out)
        self.assertIn("About 140 EUR.", out)

    def test_streamed_in_pieces_the_same(self) -> None:
        text = f"Here:\n\n![Ridgeline 6 L]({WEB})\n\nDone."
        verifier, shown = ImageVerifier(), ""
        for start in range(0, len(text), 5):
            shown += verifier.feed(
                text[start : start + 5], {STORED}, copies=image_copies(IMAGES)
            )
        shown += verifier.feed("", {STORED}, final=True, copies=image_copies(IMAGES))
        self.assertIn(f"![Ridgeline 6 L]({STORED})", shown)

    def test_a_picture_from_an_address_never_fetched_is_still_removed(self) -> None:
        text = "![Other](https://elsewhere.example/x.jpg) end"
        self.assertEqual(verified_images(text, {STORED}, image_copies(IMAGES)), " end")


if __name__ == "__main__":
    unittest.main()
