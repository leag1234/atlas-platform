"""Words asked inside a picture: a model copies the letters, code compares."""

from __future__ import annotations

import base64
import io
from typing import Any
import unittest

from PIL import Image

from services.orchestrator.pictures import spelling


class SpellingTests(unittest.TestCase):
    def test_the_copy_is_put_together_again(self) -> None:
        self.assertEqual(
            spelling.lines(
                "L-A-N-T-E-R-N W-A-L-K\n\n 1-2 M-A-Y\nWell-known\nL'-I-S-L-E T-shirt"
            ),
            ["LANTERN WALK", "12 MAY", "Well-known", "L'ISLE T-shirt"],
        )

    def test_the_right_words_are_found_however_they_are_set(self) -> None:
        for wanted, copied in (
            ("Lantern Walk", ["LANTERN WALK"]),
            ("Lantern Walk, 12 May", ["LANTERN", "WALK", "12 MAY"]),
            ("Fête d’été", ["FETE D'ETE"]),
            ("Workshop", ["WORK", "SHOP"]),
            ("12 May – Lantern Walk", ["LANTERN WALK", "12 MAY"]),
            ("ランタン祭り", ["ランタン祭り"]),
        ):
            with self.subTest(wanted=wanted):
                self.assertTrue(spelling.compare(wanted, copied).written)

    def test_a_faulty_letter_is_seen_and_named(self) -> None:
        found = spelling.compare("Lantern Walk", ["LANTREN WALK"])
        self.assertFalse(found.written)
        self.assertEqual(found.missing, (("lantern", "lantren"),))
        self.assertIn(
            'reads "lantren"', spelling.said("Lantern Walk", ["LANTREN WALK"])
        )

    def test_a_word_inside_another_is_not_that_word(self) -> None:
        self.assertFalse(spelling.compare("art", ["PARTY"]).written)

    def test_absent_words_and_words_nobody_asked(self) -> None:
        self.assertEqual(
            spelling.compare("Lantern Walk", []).missing,
            (("lantern", ""), ("walk", "")),
        )
        self.assertEqual(
            spelling.compare("Lantern Walk", ["LANTERN WALK", "BLORP"]).others,
            ("blorp",),
        )

    def test_a_small_picture_is_read_enlarged(self) -> None:
        output = io.BytesIO()
        Image.new("RGB", (512, 768), "teal").save(output, "PNG")
        request: Any = spelling.messages(output.getvalue())
        url = request[1]["content"][1]["image_url"]["url"]
        with Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))) as picture:
            self.assertEqual(picture.size, (1536, 2304))


if __name__ == "__main__":
    unittest.main()
