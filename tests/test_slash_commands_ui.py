"""The list of commands above a composer, in a real browser: the chat's editor
and a project's field. Synthetic pages."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from typing import Any

from browser_lifecycle import SharedPlaywright

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "services/orchestrator/chat-ui.js").read_text()
STYLE = (ROOT / "services/orchestrator/chat-ui.css").read_text()
ORIGIN = "http://atlas.test"
SHOTS = os.environ.get("ATLAS_UI_SHOTS", "")
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><link rel="stylesheet" href="/chat-ui.css">
<script src="/chat-ui.js"></script><style>body{margin:0;height:100vh;display:flex;flex-direction:column;justify-content:end}
#message-input-container{margin:0 auto 24px;width:min(700px,94vw);border:1px solid #bbb;border-radius:20px;padding:14px;box-sizing:border-box}
html.dark body{background:#111;color:#eee}#chat-input{outline:0;min-height:24px}textarea{width:100%}</style></head><body>
<div id="message-input-container"><div id="chat-input" contenteditable="true"></div></div>
<form class="atlas-project-composer"><textarea aria-label="Message"></textarea></form></body></html>"""


class CommandListTests(unittest.TestCase):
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

    def setUp(self) -> None:
        self.opened("en")

    def opened(self, locale: str, **options: Any) -> None:
        self.page = self.browser.new_page(**options)
        self.addCleanup(self.page.close)
        self.errors: list[str] = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        files = {
            "/": ("text/html", PAGE),
            "/chat-ui.js": ("text/javascript", SCRIPT),
            "/chat-ui.css": ("text/css", STYLE),
        }

        def respond(route: Any) -> None:
            path = route.request.url.removeprefix(ORIGIN)
            kind, body = files.get(path, ("", ""))
            if kind:
                route.fulfill(content_type=kind + "; charset=utf-8", body=body)
            else:
                route.fulfill(status=404, body="")

        self.page.route("**/*", respond)
        self.page.add_init_script(f"localStorage.setItem('locale','{locale}')")
        self.page.goto(ORIGIN + "/")
        self.sent = "window.sent=[];addEventListener('keydown',e=>{if(e.key==='Enter')sent.push(document.activeElement.innerText??document.activeElement.value)})"
        self.page.evaluate(self.sent)

    def tearDown(self) -> None:
        self.assertEqual(self.errors, [])

    def names(self) -> list[str]:
        self.page.wait_for_timeout(60)
        found = self.page.locator("#atlas-commands:not([hidden]) .atlas-command-name")
        return [str(text) for text in found.all_text_contents()]

    def test_the_list_opens_filters_and_closes(self) -> None:
        self.page.locator("#chat-input").click()
        self.page.keyboard.type("/")
        self.assertEqual(
            self.names(), ["/status", "/connections", "/schedule", "/plan", "/verify"]
        )
        self.page.keyboard.type("s")
        self.assertEqual(self.names(), ["/status", "/schedule"])
        self.page.keyboard.type("x")
        self.assertEqual(self.names(), [])
        self.page.keyboard.press("Backspace")
        self.assertEqual(self.names(), ["/status", "/schedule"])
        self.page.keyboard.press("Escape")
        self.assertEqual(self.names(), [])

    def test_a_slash_elsewhere_is_text(self) -> None:
        self.page.locator("#chat-input").click()
        for text in ("see /", "/status now", "1/2"):
            self.page.keyboard.type(text)
            self.assertEqual(self.names(), [], text)
            self.page.keyboard.press("ControlOrMeta+a")
            self.page.keyboard.press("Backspace")

    def test_choosing_writes_and_does_not_send(self) -> None:
        for selector in ("#chat-input", "textarea"):
            field = self.page.locator(selector)
            field.click()
            self.page.keyboard.type("/s")
            self.names()
            self.page.keyboard.press("ArrowDown")
            self.page.keyboard.press("Enter")
            self.assertEqual(self.names(), [])
            read = "n => (n.value ?? n.innerText).replaceAll('\\u00a0',' ')"
            self.assertEqual(field.evaluate(read).rstrip("\n"), "/schedule ")
            self.page.keyboard.type("a note")
            self.assertEqual(field.evaluate(read), "/schedule a note")
        self.assertEqual(self.page.evaluate("sent"), [])

    def test_a_whole_name_is_sent_by_enter(self) -> None:
        self.page.locator("textarea").click()
        self.page.keyboard.type("/status")
        self.assertEqual(self.names(), ["/status"])
        self.page.evaluate("addEventListener('submit', e => e.preventDefault())")
        self.page.keyboard.press("Enter")
        self.assertEqual(len(self.page.evaluate("sent")), 1)
        self.assertEqual(self.names(), [])

    def test_the_click_and_the_native_list(self) -> None:
        self.page.locator("#chat-input").click()
        self.page.evaluate(
            "const n=document.createElement('div');n.id='commands-container';n.style='position:fixed;bottom:90px;height:60px;left:0;right:0';document.body.append(n)"
        )
        self.page.keyboard.type("/p")
        self.assertEqual(self.names(), ["/plan"])
        mine = self.page.locator("#atlas-commands").bounding_box()
        native = self.page.locator("#commands-container").bounding_box()
        assert mine and native
        self.assertLessEqual(mine["y"] + mine["height"], native["y"])
        # The keyboard belongs to the interface's own list.
        self.page.keyboard.press("ArrowDown")
        self.assertEqual(self.names(), ["/plan"])
        self.page.locator("#atlas-command-plan").click()
        self.assertEqual(
            self.page.locator("#chat-input").inner_text().replace("\u00a0", " "),
            "/plan ",
        )

    def test_the_words_follow_the_interface(self) -> None:
        for locale, words in (("fr-FR", "Ce qui tourne"), ("de-DE", "Was läuft")):
            self.opened(locale)
            self.page.locator("#chat-input").click()
            self.page.keyboard.type("/st")
            self.names()
            text = self.page.locator("#atlas-commands").inner_text()
            self.assertIn(words, text)
            self.assertIn("/status", text)

    def test_it_stays_on_the_screen(self) -> None:
        for width, height in ((1280, 800), (375, 667)):
            for scheme in ("light", "dark"):
                self.opened("fr-FR", viewport=dict(width=width, height=height))
                if scheme == "dark":
                    self.page.evaluate("document.documentElement.classList.add('dark')")
                self.page.locator("#chat-input").click()
                self.page.keyboard.type("/")
                self.assertEqual(len(self.names()), 5)
                box = self.page.locator("#atlas-commands").bounding_box()
                field = self.page.locator("#message-input-container").bounding_box()
                assert box and field
                self.assertGreaterEqual(box["x"], 0)
                self.assertGreaterEqual(box["y"], 0)
                self.assertLessEqual(box["x"] + box["width"], width)
                self.assertLessEqual(box["y"] + box["height"], field["y"])
                if SHOTS:
                    self.page.screenshot(path=f"{SHOTS}/list-{width}-{scheme}.png")


if __name__ == "__main__":
    unittest.main()
