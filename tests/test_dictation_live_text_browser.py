"""The live text of a dictation replaces exactly itself in the composer (chat-ui.js).

Each growing piece replaces the one before. The start of what it replaces was found by moving
the cursor back one character at a time: at a line wrap Firefox takes one step without moving
(30 pieces of 35 wrong by one character in Firefox 162), and an emoji counted for one step but
two characters. Letters were left behind or lost. The place was then counted in the text and
checked by comparing it with the text sent: an editor that turns a straight apostrophe into a
typographic one made the comparison fail, and the text was written a second time after the first
(real page, 2026-12-29). The place is now a position that follows the changes of the content.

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
# An editor with typing rules: typographic apostrophe, one character for "...", at once or a moment
# later, and a dash that is longer than what was typed.
TYPOGRAPHIC = """delay => {
  const field = document.getElementById('chat-input');
  const rules = text => text.replaceAll("'", "\u2019").replaceAll('...', '\u2026').replaceAll('--', ' \u2014 ');
  const apply = () => {
    const walker = document.createTreeWalker(field, NodeFilter.SHOW_TEXT); let node, last = null;
    while ((node = walker.nextNode())) if (rules(node.data) !== node.data) { node.data = rules(node.data); last = node; }
    if (last) getSelection().collapse(last, last.length);
  };
  field.addEventListener('input', () => { if (delay) setTimeout(apply, delay); else apply(); });
}"""
# The part of Tiptap the page uses, over one paragraph: positions start at 1, every change says
# how it moves them, and a listener is told of each.
RICH = """() => {
  const field = document.getElementById('chat-input'), listeners = new Set();
  let text = field.textContent, selection = text.length + 1;
  const parent = () => ({ isTextblock: true, textBetween: (a, b) => text.slice(a, b) });
  const doc = () => ({ content: { size: text.length + 2 },
    descendants: visit => visit({ isTextblock: true, nodeSize: text.length + 2 }, 0),
    resolve: at => { if (at < 1 || at > text.length + 1) throw new RangeError(at); return { parentOffset: at - 1, parent: parent() }; } });
  const step = (from, to, value, whole) => {
    const before = doc(), size = value.length, old = whole ? [0, text.length + 2] : [from, to];
    text = text.slice(0, from - 1) + value + text.slice(to - 1);
    const map = (at, side) => at < from || (at === from && (side < 0 || from !== to && at < to)) ? at : at > to || at === to ? at - (to - from) + size : side < 0 ? from : from + size;
    selection = map(selection, 1); field.firstElementChild.textContent = text;
    const mapping = { map, maps: [{ forEach: visit => visit(old[0], old[1], 0, 0) }] };
    for (const listener of [...listeners]) listener({ transaction: { docChanged: true, before, doc: doc(), mapping } });
  };
  const change = () => { const made = []; const self = { doc: doc(), made,
    insertText: (value, from, to) => { made.push([from, to, value]); return self; },
    delete: (from, to) => { made.push([from, to, '']); return self; }, scrollIntoView: () => self }; return self; };
  field.contentEditable = 'false'; field.tabIndex = 0;
  field.editor = { isFocused: false, isDestroyed: false,
    get state() { const at = { parent: parent() }; return { doc: doc(), tr: change(), selection: { from: selection, to: selection, $from: at, $to: at } }; },
    view: { dom: field, hasFocus: () => document.activeElement === field, dispatch: tr => { for (const [from, to, value] of tr.made) step(from, to, value); } },
    commands: { setTextSelection: at => { selection = at; } },
    on: (name, listener) => listeners.add(listener), off: (name, listener) => listeners.delete(listener) };
  // The person types at a place of the text; the editor alters or draws again its content.
  window.typeAt = (at, value) => step(at + 1, at + 1, value);
  window.alter = (found, value) => { const at = text.indexOf(found); step(at + 1, at + 1 + found.length, value); };
  window.redraw = value => step(1, text.length + 1, value, true);
  window.listening = () => listeners.size;
}"""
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

    def dictate(self, prepare: str = "() => 0", option: object = None) -> Any:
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
        page.evaluate(prepare, option)
        page.evaluate("document.querySelector('.atlas-dictation-button').click()")
        page.wait_for_function("Boolean(window.speech?.onmessage)")
        page.wait_for_timeout(200)
        return page

    def shows(self, page: Any, text: str) -> None:
        page.wait_for_function(
            "text => { const field = document.getElementById('chat-input');"
            " return (field.value ?? field.textContent).replace(/\\s+/g, ' ').trim() === text; }",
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

    def say(self, page: Any, kind: str, **fields: object) -> None:
        page.evaluate("data => speech.say(data)", {"type": kind} | fields)

    def test_an_editor_that_rewrites_characters_gets_no_text_twice(self) -> None:
        for delay in (0, 60):
            with self.subTest(delay=delay):
                page = self.dictate(TYPOGRAPHIC, delay)
                self.say(page, "partial", text="l'adresse d'une")
                self.shows(page, "Note : l’adresse d’une")
                self.say(page, "partial", text="l'adresse d'une rue...")
                self.shows(page, "Note : l’adresse d’une rue…")
                self.say(page, "partial", text="l'adresse--d'une rue... l'été")
                self.shows(page, "Note : l’adresse — d’une rue… l’été")
                self.say(
                    page, "revised", **{"from": 0}, texts=["It's here."], partial="I'm"
                )
                self.shows(page, "Note : It’s here. I’m")
                self.say(page, "final", index=1, text="I'm in...")
                self.shows(page, "Note : It’s here. I’m in…")
                self.say(
                    page,
                    "transcript",
                    piece=0,
                    to=2,
                    last=False,
                    text="It's here: I'm in.",
                )
                self.shows(page, "Note : It’s here: I’m in.")
                self.say(page, "partial", text="That's all...")
                self.shows(page, "Note : It’s here: I’m in. That’s all…")
                page.keyboard.press("Escape")  # only the open text goes
                self.shows(page, "Note : It’s here: I’m in.")

    def test_what_the_person_types_meanwhile_is_kept(self) -> None:
        page = self.dictate(TYPOGRAPHIC, 0)
        place = """([at, text]) => {
          const node = document.createTreeWalker(document.getElementById('chat-input'), NodeFilter.SHOW_TEXT).nextNode();
          document.getElementById('chat-input').focus();
          getSelection().collapse(node, at < 0 ? node.length : at); document.execCommand('insertText', false, text);
        }"""
        self.say(page, "partial", text="c'est")
        self.shows(page, "Note : c’est")
        page.evaluate(place, [0, "Ma "])
        self.shows(page, "Ma Note : c’est")
        page.evaluate(place, [-1, " (vu)"])
        self.shows(page, "Ma Note : c’est (vu)")
        self.say(page, "partial", text="c'est l'heure")
        self.shows(page, "Ma Note : c’est l’heure (vu)")
        self.say(page, "transcript", piece=0, to=0, last=False, text="C'est l'heure.")
        self.shows(page, "Ma Note : C’est l’heure. (vu)")

    def test_a_plain_text_field_keeps_its_place_too(self) -> None:
        page = self.dictate(
            """() => {
              const area = document.createElement('textarea'); area.id = 'chat-input'; area.value = 'Note : (vu)';
              document.getElementById('chat-input').replaceWith(area); area.focus(); area.setSelectionRange(6, 6);
            }"""
        )
        self.say(page, "partial", text="l'adresse")
        self.shows(page, "Note : l'adresse (vu)")
        page.evaluate(
            """() => { const area = document.getElementById('chat-input');
              area.setSelectionRange(0, 0); document.execCommand('insertText', false, 'Ma '); }"""
        )
        self.say(page, "revised", **{"from": 0}, texts=["It's here."], partial="I'm")
        self.shows(page, "Ma Note : It's here. I'm (vu)")
        self.say(page, "transcript", piece=0, to=1, last=False, text="It's here:")
        self.shows(page, "Ma Note : It's here: I'm (vu)")
        page.keyboard.press("Escape")
        self.shows(page, "Ma Note : It's here: (vu)")

    def test_the_rich_editor_says_where_the_text_went(self) -> None:
        page = self.dictate(RICH)
        self.say(page, "partial", text="l'adresse")
        self.shows(page, "Note : l'adresse")
        page.evaluate("alter(\"l'\", '‘l’’')")  # its own rule, longer than the text
        page.evaluate("typeAt(0, 'Ma ')")
        page.evaluate(
            "typeAt(document.getElementById('chat-input').textContent.length, ' (vu)')"
        )
        self.shows(page, "Ma Note : ‘l’’adresse (vu)")
        self.say(page, "partial", text="l'adresse d'une rue")
        self.shows(page, "Ma Note : l'adresse d'une rue (vu)")
        self.say(page, "revised", **{"from": 0}, texts=["It's here."], partial="I'm")
        self.shows(page, "Ma Note : It's here. I'm (vu)")
        # Drawn again as a whole, with other characters, then without the dictated text.
        page.evaluate("redraw('Ma Note : It’s here. I’m (vu)')")
        self.say(page, "partial", text="I'm in")
        self.shows(page, "Ma Note : It's here. I'm in (vu)")
        page.evaluate("redraw('Ma Note : (vu)')")
        self.say(page, "transcript", piece=0, to=1, last=False, text="It's here.")
        self.shows(page, "Ma Note : It's here. I'm in (vu)")
        page.keyboard.press("Escape")
        self.shows(page, "Ma Note : It's here. (vu)")
        self.assertEqual(page.evaluate("listening()"), 0)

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
