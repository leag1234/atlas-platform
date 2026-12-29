"""The reduced copy that shows a large picture (packages/picture_copy.py)."""

from __future__ import annotations

import io
import random
import unittest
from typing import Any
from unittest.mock import patch

from PIL import Image

from packages import picture_copy
from packages.picture_copy import MAX_PIXELS, reduce_picture, reduced

LIMIT = 1048576


def saved(image: Image.Image, form: str = "PNG", **options: Any) -> bytes:
    out = io.BytesIO()
    image.save(out, form, **options)
    return out.getvalue()


def noise(width: int, height: int, mode: str = "RGB") -> Image.Image:
    size = width * height * len(mode)
    return Image.frombytes(mode, (width, height), random.Random(3).randbytes(size))


def opened(raw: bytes | None) -> Any:
    assert raw is not None
    image = Image.open(io.BytesIO(raw))
    image.load()
    return image


class ReducedTests(unittest.TestCase):
    def test_a_copy_fits_the_limit_and_keeps_the_proportions(self) -> None:
        # The hardest picture to compress: the copy shrinks until it fits.
        raw = saved(noise(1500, 1000))
        copy = reduced(raw, LIMIT)
        assert copy is not None
        self.assertLessEqual(len(copy), LIMIT)
        image = opened(copy)
        self.assertEqual(image.format, "WEBP")
        self.assertAlmostEqual(image.width / image.height, 1.5, delta=0.01)

    def test_a_long_page_stays_readable(self) -> None:
        image = opened(reduced(saved(Image.new("RGB", (1200, 9000))), LIMIT))
        self.assertLessEqual(image.width * image.height, picture_copy.COPY_PIXELS)
        self.assertGreater(image.width, 700)

    def test_transparency_and_orientation_are_kept(self) -> None:
        clear = Image.new("RGBA", (40, 40), (200, 10, 10, 0))
        self.assertEqual(opened(reduced(saved(clear), LIMIT)).getpixel((5, 5))[3], 0)
        palette = Image.new("P", (40, 40))
        shown = opened(reduced(saved(palette, transparency=0), LIMIT))
        self.assertEqual(shown.getpixel((5, 5))[3], 0)
        exif = Image.Exif()
        exif[0x0112] = 6  # turned a quarter by the camera
        photo = saved(Image.new("RGB", (60, 30)), "JPEG", exif=exif)
        self.assertEqual(opened(reduced(photo, LIMIT)).size, (30, 60))

    def test_what_has_no_faithful_copy_has_none(self) -> None:
        frames = [Image.new("RGB", (20, 20), color) for color in ("red", "blue")]
        moving = saved(frames[0], "GIF", save_all=True, append_images=frames[1:])
        self.assertIsNone(reduced(moving, LIMIT))
        self.assertIsNone(reduced(saved(Image.new("I;16", (20, 20))), LIMIT))
        side = int(MAX_PIXELS**0.5) + 10
        self.assertIsNone(reduced(saved(Image.new("1", (side, side))), LIMIT))


class ChildTests(unittest.TestCase):
    def test_the_child_copies_the_largest_picture_within_its_memory(self) -> None:
        side = int(MAX_PIXELS**0.5)
        raw = saved(Image.new("RGBA", (side, side), (9, 90, 9, 120)), compress_level=1)
        image = opened(reduce_picture(raw, LIMIT, 20))
        self.assertLessEqual(image.width * image.height, picture_copy.COPY_PIXELS)
        self.assertEqual(image.width, image.height)

    def test_a_picture_that_does_not_open_gives_no_copy(self) -> None:
        with self.assertLogs("packages.picture_copy", "WARNING"):
            self.assertIsNone(reduce_picture(b"not a picture", LIMIT, 10))

    def test_a_busy_service_gives_no_copy(self) -> None:
        with (
            patch.object(picture_copy._slot, "acquire", return_value=False),
            self.assertLogs("packages.picture_copy", "WARNING") as logs,
        ):
            self.assertIsNone(reduce_picture(saved(noise(20, 20)), LIMIT, 1))
        self.assertIn("busy", logs.output[0])


if __name__ == "__main__":
    unittest.main()
