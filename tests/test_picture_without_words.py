"""A picture sent without words is accepted (production 2026-12-22)."""

from __future__ import annotations

import base64
import io
import unittest

from PIL import Image

from packages.images import VisionMessage


def _png() -> str:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), (40, 90, 160)).save(out, "PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


class PictureWithoutWords(unittest.TestCase):
    def test_an_empty_text_part_beside_a_picture_is_dropped(self) -> None:
        for empty in ("", "   ", "\n"):
            with self.subTest(empty=repr(empty)):
                message = VisionMessage.model_validate(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": empty},
                            {"type": "image_url", "image_url": {"url": _png()}},
                        ],
                    }
                )
                self.assertIsInstance(message.content, list)
                self.assertEqual(
                    [getattr(part, "type", None) for part in message.content],
                    ["image_url"],
                )

    def test_a_message_with_only_an_empty_text_is_still_refused(self) -> None:
        with self.assertRaises(ValueError):
            VisionMessage.model_validate(
                {"role": "user", "content": [{"type": "text", "text": ""}]}
            )


if __name__ == "__main__":
    unittest.main()
