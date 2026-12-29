"""A picture of the project opens in the side view as a picture."""

from __future__ import annotations

import io
from pathlib import Path
import unittest
from typing import Any

from browser_lifecycle import SharedPlaywright
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://atlas.test"
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<link rel="stylesheet" href="/chat-ui.css"><script src="/chat-ui.js"></script></head>
<body><div style="display: contents"><div id="chat-container"></div></div></body></html>"""
DRAWING = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="30" height="20">'
    b"<script>window.top.ran = true; window.ran = true</script>"
    b'<rect width="30" height="20" fill="green"/></svg>'
)


def png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (30, 20), "green").save(out, "PNG")
    return out.getvalue()


class PictureViewTests(unittest.TestCase):
    browser: Any

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.browser, _ = SharedPlaywright.start()
        except Exception as error:  # noqa: BLE001
            raise unittest.SkipTest(f"no browser: {type(error).__name__}")

    @classmethod
    def tearDownClass(cls) -> None:
        SharedPlaywright.stop()

    def test_a_picture_and_a_drawing_are_shown_and_run_nothing(self) -> None:
        source = ROOT / "services/orchestrator"
        files = {
            "/": ("text/html", PAGE.encode()),
            "/chat-ui.css": ("text/css", (source / "chat-ui.css").read_bytes()),
            "/chat-ui.js": ("text/javascript", (source / "chat-ui.js").read_bytes()),
            "/map/preview": ("image/png", png()),
            "/sail/preview": ("image/svg+xml", DRAWING),
        }

        def serve(route: Any) -> None:
            path = route.request.url.removeprefix(ORIGIN)
            kind, body = files.get(path, ("text/plain", b""))
            route.fulfill(
                status=200 if path in files else 404, content_type=kind, body=body
            )

        page = self.browser.new_page(locale="en-US")
        self.addCleanup(page.close)
        page.route("**/*", serve)
        page.goto(ORIGIN + "/")
        page.wait_for_function("() => window.atlasSideView")
        for name in ("map", "sail"):
            with self.subTest(name=name):
                page.evaluate(
                    "src => window.atlasSideView.open({kind:'image', src, title:'Map'})",
                    f"/{name}/preview",
                )
                page.wait_for_function(
                    "() => document.querySelector('.atlas-side-picture')?.naturalWidth === 30"
                )
                self.assertIsNone(page.evaluate("() => window.ran ?? null"))
                self.assertEqual(page.locator(".atlas-side-content iframe").count(), 0)
        with self.assertRaisesRegex(Exception, "Unsupported source URL"):
            page.evaluate(
                "src => window.atlasSideView.open({kind:'image', src})",
                "https://elsewhere.test/map",
            )


if __name__ == "__main__":
    unittest.main()
