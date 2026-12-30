"""The connection drops while a message of a project is sent (a phone that leaves
the wifi): the failure is said only as long as the server may not have the
message. Synthetic HTTP fixtures, invented requests."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import expect
from test_current_version_ui import CardTests
import own_tests

NOTICE = ".atlas-project-notice"
ASKED = "Add the evening ferry"


class LostConnectionTests(CardTests):
    received = True
    refused: dict[str, Any] | None = None

    def respond(self, route: Any) -> None:
        if urlsplit(route.request.url).path != "/v1/chat/completions":
            super().respond(route)
            return
        if self.received:
            self.said("Three ferries.", None, last="running")
            self.ui.turns[-1]["content_refs"][0]["text"] = ASKED
        if self.refused:
            route.fulfill(**self.refused)
        else:
            route.abort("connectionreset")

    def sent(self) -> None:
        self.said("Three ferries.")
        self.opened()
        self.page.locator(".atlas-project-composer textarea").fill(ASKED)
        self.page.keyboard.press("Enter")

    def test_the_server_has_the_message(self) -> None:
        self.sent()
        expect(self.page.locator(".atlas-project-transcript")).to_contain_text(ASKED)
        # Past the failure of the request and the reading of the turns after it.
        self.page.wait_for_timeout(1500)
        expect(self.page.locator(NOTICE)).to_have_text("")
        self.assertEqual(self.page.locator("textarea").first.input_value(), "")

    def test_the_message_never_arrived(self) -> None:
        self.received = False
        self.sent()
        expect(self.page.locator(NOTICE)).to_contain_text("Échec")
        expect(self.page.locator("[data-unsent]")).to_be_visible()
        self.page.wait_for_timeout(1500)
        expect(self.page.locator(NOTICE)).to_contain_text("Échec")

    def test_what_the_service_answers_stays(self) -> None:
        self.refused = {"status": 503, "json": {"error": {"code": "unavailable"}}}
        self.sent()
        expect(self.page.locator(NOTICE)).not_to_have_text("")
        self.page.wait_for_timeout(1500)
        expect(self.page.locator(NOTICE)).not_to_have_text("")


load_tests = own_tests.only_own(__name__)
