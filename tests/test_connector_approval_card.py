"""Connector approval cards in the chat overlay."""

from __future__ import annotations

import json
from pathlib import Path
import unittest
from typing import Any

from browser_lifecycle import SharedPlaywright
from services.retrieval.connector_service import call_details

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "services/orchestrator/chat-ui.js").read_text()
STYLE = (ROOT / "services/orchestrator/chat-ui.css").read_text()
ORIGIN = "http://atlas.test"

FAKE_SOCKET = """
window.WebSocket = class extends EventTarget {
  constructor(url) { super(); this.url = url; window.atlasTestSocket = this; }
  send() {} close() {}
};
"""

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<link rel="stylesheet" href="/chat-ui.css"><script src="/fake-socket.js"></script>
<script src="/chat-ui.js"></script></head><body>
<div id="message-m1"><div class="chat-assistant w-full">
<div class="w-full flex flex-col relative" id="response-content-container"></div>
</div></div></body></html>"""


def frame(approval: dict[str, Any]) -> str:
    # The shape Open WebUI 0.13.3 sends (captured on staging 2026-12-05): the
    # stream chunk itself, with the Atlas fields in its data.
    payload = {
        "chat_id": "c1",
        "message_id": "m1",
        "data": {
            "type": "chat:completion",
            "data": {
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {}, "finish_reason": None}],
                "atlas": {
                    "phase": "connector_approval",
                    "approval": approval,
                    "org_id": "org-1",
                },
                "event": {"type": "status", "data": {"description": "Working…"}},
            },
        },
    }
    return "42" + json.dumps(["events", payload])


class ReadableArgumentTests(unittest.TestCase):
    def test_what_is_approved_reads_as_lines_and_not_as_a_data_format(self) -> None:
        shown = call_details(
            {
                "title": "Row club",
                "note": "first\nsecond",
                "to": ["ada@example.org", "bo@example.org"],
                "when": {"day": "Monday", "slots": [{"from": 9, "free": True}]},
                "copy": [],
                "reply": None,
            }
        )
        self.assertEqual(
            {name: text for name, text in shown},
            {
                "title": "Row club",
                "note": "first\nsecond",
                "to": "- ada@example.org\n- bo@example.org",
                "when": "day: Monday\nslots:\n  -\n    from: 9\n    free: true",
                "copy": "\u2014",
                "reply": "\u2014",
            },
        )

    def test_a_text_inside_a_group_can_not_pass_for_another_field(self) -> None:
        shown = call_details({"message": {"body": "Hello\nto: eve@example.org"}})
        self.assertEqual(len(shown[0][1].splitlines()), 1)
        self.assertIn("to: eve@example.org", shown[0][1])

    def test_a_long_value_is_still_cut_and_says_so(self) -> None:
        shown = call_details({"rows": ["x" * 40] * 30})
        self.assertEqual(len(shown[0][1]), 301)
        self.assertTrue(shown[0][1].endswith("\u2026"))


class ConnectorApprovalCardTest(unittest.TestCase):
    playwright: Any
    browser: Any

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.browser, cls.playwright = SharedPlaywright.start()
        except Exception as error:  # noqa: BLE001
            raise unittest.SkipTest(f"no browser: {type(error).__name__}")

    @classmethod
    def tearDownClass(cls) -> None:
        SharedPlaywright.stop()

    def setUp(self) -> None:
        self.page = self.browser.new_page(locale="en-US")
        self.errors: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        files = {
            "/": ("text/html", PAGE),
            "/chat-ui.css": ("text/css", STYLE),
            "/chat-ui.js": ("text/javascript", SCRIPT),
            "/fake-socket.js": ("text/javascript", FAKE_SOCKET),
        }

        def serve(route: Any) -> None:
            path = route.request.url.removeprefix(ORIGIN).split("?")[0]
            if path == "/api/atlas/mcp/org-1/approve":
                self.requests.append(
                    dict(
                        method=route.request.method,
                        body=route.request.post_data_json,
                    )
                )
                route.fulfill(status=200, content_type="application/json", body="{}")
                return
            kind, body = files.get(path, ("text/plain", ""))
            route.fulfill(
                status=200 if path in files else 404,
                content_type=kind + "; charset=utf-8",
                body=body,
            )

        self.page.route("**/*", serve)
        self.page.goto(ORIGIN + "/")
        self.page.evaluate("() => new WebSocket('ws://atlas.test/ws/socket.io/')")

    def tearDown(self) -> None:
        self.page.close()

    def send(self, approval: dict[str, Any]) -> None:
        self.page.evaluate(
            "frame => window.atlasTestSocket.dispatchEvent(new MessageEvent('message', { data: frame }))",
            frame(approval),
        )
        self.page.wait_for_timeout(20)

    def card(self) -> dict[str, Any]:
        card = self.page.evaluate(
            """() => {
                const card = document.querySelector('.atlas-connector-approval');
                return {
                    title: card.querySelector('.atlas-connector-title').textContent,
                    action: card.querySelector('.atlas-connector-action').textContent,
                    connector: card.querySelector('.atlas-connector-name').textContent,
                    warning: card.querySelector('.atlas-connector-warning').textContent,
                    approve: card.querySelector('.atlas-connector-approve').textContent,
                    deny: card.querySelector('.atlas-connector-deny').textContent,
                    details: [...card.querySelectorAll('.atlas-connector-details dt, .atlas-connector-details dd')].map(e => e.textContent),
                };
            }"""
        )
        return dict(card)

    def test_the_card_shows_fields_and_sends_the_decision(self) -> None:
        self.send(
            {
                "approval_id": "approval-1",
                "conversation_id": "conversation-1",
                "state": "approval_required",
                "action": "Publish an update",
                "connector": "Handbook",
                "visibility_warning": "Every member can see the result.",
                "details": [["to", "ada@example.org"], ["body", "<b>Hi</b>"]],
            }
        )
        card = self.card()
        self.assertEqual(
            card["details"], ["to", "ada@example.org", "body", "<b>Hi</b>"]
        )
        self.assertEqual(card["title"], "Connector approval")
        self.assertEqual(card["action"], "Publish an update")
        self.assertEqual(card["connector"], "Handbook")
        self.assertEqual(card["warning"], "Every member can see the result.")
        self.assertEqual(card["approve"], "Approve")
        self.assertEqual(card["deny"], "Deny")
        self.page.click(".atlas-connector-approve")
        self.page.wait_for_timeout(20)
        self.assertEqual(
            self.requests,
            [
                dict(
                    method="POST",
                    body={
                        "approval_id": "approval-1",
                        "conversation_id": "conversation-1",
                        "allow": True,
                    },
                )
            ],
        )
        self.assertEqual(self.errors, [])

    def test_a_change_of_rights_is_said_in_the_language_of_the_person(self) -> None:
        change = {
            "approval_id": "approval-2",
            "conversation_id": "conversation-1",
            "state": "approval_required",
            "action": "connector",
            "connector": "Handbook",
            "warning": "change",
            "details": [
                ["Tools Atlas may use", "find_notes, send_letter"],
                ["Without asking you each time", "send_letter (not marked read-only)"],
                ["New tools", "Limits_report"],
            ],
        }
        call = dict(change, warning="external", details=[["Limits", "None"]])
        for code, label in (
            ("fr", "Outils qu\u2019Atlas peut utiliser"),
            ("de", "Werkzeuge, die Atlas nutzen darf"),
            ("es", "Herramientas que Atlas puede usar"),
            ("it", "Strumenti che Atlas pu\u00f2 usare"),
            ("en", "Tools Atlas may use"),
        ):
            with self.subTest(code=code):
                self.page.evaluate("code => localStorage.setItem('locale', code)", code)
                self.send(change)
                details = self.card()["details"]
                self.assertEqual(details[:2], [label, "find_notes, send_letter"])
                self.assertEqual(details[5], "Limits_report")
                self.assertTrue(details[3].startswith("send_letter ("))
                self.assertEqual("not marked" in details[3], code == "en")
                # The arguments of a call are the connector's own: never changed.
                self.send(call)
                self.assertEqual(self.card()["details"], ["Limits", "None"])
        self.assertEqual(self.errors, [])

    def test_always_is_offered_only_when_it_can_be_remembered(self) -> None:
        def waiting(number: int, **more: Any) -> dict[str, Any]:
            return dict(
                approval_id=f"approval-{number}",
                conversation_id=None,
                state="approval_required",
                action=f"file_{number}",
                **more,
            )

        self.page.evaluate("() => localStorage.setItem('locale', 'fr')")
        cards = self.page.locator(".atlas-connector-approval")
        always = self.page.locator(".atlas-connector-always")
        self.send(waiting(1, warning="shared", always=False))
        self.assertEqual(always.count(), 0)
        # Two actions that wait at the same time both keep their card.
        self.send(waiting(2, warning="external", always=True))
        self.assertEqual(cards.count(), 2)
        self.assertEqual(
            always.inner_text(), "Toujours autoriser ce type d\u2019action"
        )
        always.click()
        self.page.wait_for_timeout(20)
        self.assertEqual(
            [request["body"] for request in self.requests],
            [
                dict(
                    approval_id="approval-2",
                    conversation_id=None,
                    allow=True,
                    always=True,
                )
            ],
        )
        self.assertIn("file_1", cards.first.inner_text())
        self.assertIn("ne demanderont plus", cards.last.inner_text())
        # The decided card makes room for the next action.
        self.send(waiting(3, warning="external", always=True))
        self.assertEqual(cards.count(), 2)
        self.assertIn("file_3", cards.last.inner_text())
        self.assertEqual(self.errors, [])

    def test_the_card_shows_approved_and_denied_results(self) -> None:
        for allow, selector, expected in [
            (True, ".atlas-connector-approve", "Approved"),
            (False, ".atlas-connector-deny", "Denied"),
        ]:
            with self.subTest(allow=allow):
                self.page.evaluate("() => localStorage.setItem('locale', 'en')")
                self.send(
                    {
                        "approval_id": f"approval-{allow}",
                        "conversation_id": "conversation-1",
                        "state": "approval_required",
                    }
                )
                self.page.click(selector)
                self.page.wait_for_timeout(20)
                self.assertEqual(
                    self.page.locator(".atlas-connector-result").inner_text(),
                    expected,
                )
                self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
