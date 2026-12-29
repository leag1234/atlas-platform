"""The live text of a dictation replaces exactly itself in the composer (chat-ui.js).

Each growing piece replaces the one before. The start of what it replaces was found by moving
the cursor back one character at a time: at a line wrap Firefox takes one step without moving
(30 pieces of 35 wrong by one character in Firefox 162), and an emoji counted for one step but
two characters. Letters were left behind or lost. The place is now counted in the text.

Loads the real chat-ui.js with a scripted microphone and socket. Skipped when no browser can
be started (CI installs the playwright package but no browser).
"""

from __future__ import annotations

from pathlib import Path
import unittest
from typing import Any

from browser_lifecycle import SharedPlaywright

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "services/orchestrator/chat-ui.js").read_text()
ORIGIN = "http://127.0.0.1:18799"
PAGE = """<!doctype html><html lang="fr"><head><meta charset="utf-8">
<style>#chat-input{width:300px;font:16px sans-serif;white-space:break-spaces}</style>
<script>
window.WebSocket = class extends EventTarget {
  static OPEN = 1;
  constructor() { super(); this.readyState = 1; window.speech = this;
    setTimeout(() => { this.onopen?.({}); this.say({type: "ready", engine: "test", privacy: "standard", cleanup: false}); }, 20); }
  say(data) { this.onmessage?.({data: JSON.stringify(data)}); }
  send() {}
  close() {}
};
// Playwright does not see the requests of a worklet: it is given here.
const add = AudioWorklet.prototype.addModule;
AudioWorklet.prototype.addModule = function () {
  const code = "registerProcessor('dictation-capture', class extends AudioWorkletProcessor { process() { return true; } });";
  return add.call(this, URL.createObjectURL(new Blob([code], {type: "text/javascript"})));
};
navigator.mediaDevices.getUserMedia = async () => new AudioContext().createMediaStreamDestination().stream;
</script><script src="/chat-ui.js"></script></head>
<body><div id="message-input-container"><div id="chat-input" contenteditable="true"><p>Note :</p></div>
<button id="voice-input-button">mic</button></div></body></html>"""
WORDS = (
    "Alors voilà, je voudrais préparer une fête 🎉 pour samedi prochain, avec une "
    "vingtaine de personnes, un buffet froid et de la musique douce."
).split(" ")


class LiveText(unittest.TestCase):
    browser: Any

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.browser, _ = SharedPlaywright.start()
        except Exception as error:
            raise unittest.SkipTest(f"no browser: {str(error)[:80]}") from error
        cls.addClassCleanup(SharedPlaywright.stop)

    def dictate(self) -> Any:
        """The page with a dictation under way, its text field holding "Note :"."""
        context = self.browser.new_context(locale="fr-FR")
        self.addCleanup(context.close)
        page = context.new_page()

        def serve(route: Any) -> None:
            path = route.request.url.removeprefix(ORIGIN).split("?")[0]
            if path == "/":
                route.fulfill(content_type="text/html", body=PAGE)
            elif path == "/chat-ui.js":
                route.fulfill(content_type="text/javascript", body=SCRIPT)
            elif path == "/api/atlas/dictation/config":
                route.fulfill(json={"enabled": True})
            else:
                route.fulfill(status=404, body="")

        page.route("**/*", serve)
        page.goto(ORIGIN + "/")
        page.wait_for_selector(".atlas-dictation-button", state="attached")
        page.evaluate("document.querySelector('.atlas-dictation-button').click()")
        page.wait_for_function("Boolean(window.speech?.onmessage)")
        page.wait_for_timeout(200)
        return page

    def shows(self, page: Any, text: str) -> None:
        page.wait_for_function(
            "text => document.getElementById('chat-input').textContent"
            ".replace(/\\s+/g, ' ').trim() === text",
            arg=text,
            timeout=4000,
        )

    def test_a_corrected_language_replaces_the_text_shown_and_nothing_else(
        self,
    ) -> None:
        page = self.dictate()
        page.evaluate(
            """() => {
              window.seen = new Set();
              new MutationObserver(() => seen.add(document.getElementById('chat-input').textContent))
                .observe(document.getElementById('chat-input'), {childList: true, subtree: true, characterData: true});
            }"""
        )
        say = "data => speech.say(data)"
        # Heard in the wrong language first: a closed segment and an open one.
        page.evaluate(say, {"type": "final", "index": 0, "text": "Bon jaw."})
        page.evaluate(say, {"type": "partial", "text": "Wee sir"})
        self.shows(page, "Note : Bon jaw. Wee sir")
        page.evaluate(
            say,
            {
                "type": "revised",
                "from": 0,
                "texts": ["Bonjour."],
                "partial": "Oui, c'est",
            },
        )
        self.shows(page, "Note : Bonjour. Oui, c'est")
        # Replaced in one go: the field never showed the note alone in between.
        seen = page.evaluate("[...seen].map(text => text.trim())")
        self.assertNotIn("Note :", seen[1:])
        # The dictation goes on from there: a piece closes what was corrected, then a
        # later change of language leaves it alone.
        page.evaluate(say, {"type": "final", "index": 1, "text": "Oui, c'est moi."})
        page.evaluate(
            say,
            {"type": "transcript", "piece": 0, "to": 2, "last": False, "text": None},
        )
        self.shows(page, "Note : Bonjour. Oui, c'est moi.")
        page.evaluate(say, {"type": "partial", "text": "Et maille naime"})
        self.shows(page, "Note : Bonjour. Oui, c'est moi. Et maille naime")
        page.evaluate(
            say, {"type": "revised", "from": 2, "texts": [], "partial": "And my name"}
        )
        self.shows(page, "Note : Bonjour. Oui, c'est moi. And my name")
        page.evaluate(say, {"type": "final", "index": 2, "text": "And my name is Ada."})
        self.shows(page, "Note : Bonjour. Oui, c'est moi. And my name is Ada.")

    def test_each_piece_replaces_exactly_the_one_before(self) -> None:
        page = self.dictate()
        # The editor draws its content again without the piece just written (seen on the real
        # page in Firefox): what the person typed must stay whole.
        page.evaluate("speech.say({type: 'partial', text: 'Al'})")
        page.wait_for_function(
            "document.getElementById('chat-input').textContent.endsWith('Al')"
        )
        page.evaluate(
            "document.getElementById('chat-input').innerHTML = '<p>Note :</p>'"
        )
        for count in range(1, len(WORDS) + 1):
            text = " ".join(WORDS[:count])
            page.evaluate("text => speech.say({type: 'partial', text})", text)
            page.wait_for_function(
                "text => document.getElementById('chat-input').textContent"
                ".replace(/\\s+/g, ' ') === text",
                arg="Note : " + text,
                timeout=4000,
            )


if __name__ == "__main__":
    unittest.main()
