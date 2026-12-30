"""A state shown to the person follows the real result of the action.

Approval cards show the recorded decision, file links of an answer download the
file in place, and a turn stopped after it saved files says what it saved.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

from browser_lifecycle import SharedPlaywright
from services.orchestrator.code_mode import (
    WORK_FAILURE,
    mark_saved_then_changed,
)
from services.orchestrator.interactions import Interaction

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://atlas.test"
CHAT_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<script src="/chat-ui.js"></script></head><body><div id="answer"></div></body></html>"""
ORG = "10000000-0000-4000-8000-000000000001"
PROJECT = "20000000-0000-4000-8000-000000000001"
FILE = "70000000-0000-4000-8000-000000000001"


class SavedThenChangedTests(unittest.TestCase):
    def test_the_saved_files_come_first_then_why_the_work_stopped(self) -> None:
        link = f"[Download Pier_Inventory.xlsx](/api/atlas/orgs/{ORG}/projects/{PROJECT}/deliverables/{FILE}/download)"
        for lang, words in WORK_FAILURE.items():
            with self.subTest(lang=lang):
                item = Interaction()
                mark_saved_then_changed(item, [link], "revision_conflict", lang)
                self.assertEqual(item.state, "failed")
                self.assertTrue(item.reponse.startswith(link), item.reponse)
                self.assertIn(words["changed_elsewhere"], item.reponse)
                self.assertIn("revision_conflict", item.erreurs)


class BrowserTests(unittest.TestCase):
    browser: Any
    playwright: Any

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.browser, cls.playwright = SharedPlaywright.start()
        except Exception as error:  # noqa: BLE001
            raise unittest.SkipTest(f"no browser: {type(error).__name__}")

    @classmethod
    def tearDownClass(cls) -> None:
        SharedPlaywright.stop()


class FileLinkTests(BrowserTests):
    def setUp(self) -> None:
        self.page = self.browser.new_page()
        self.errors: list[str] = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        script = (ROOT / "services/orchestrator/chat-ui.js").read_text()

        def serve(route: Any) -> None:
            path = route.request.url.removeprefix(ORIGIN).split("?")[0]
            if path in {"/", "/chat-ui.js"}:
                route.fulfill(
                    status=200,
                    content_type=("text/html" if path == "/" else "text/javascript")
                    + "; charset=utf-8",
                    body=CHAT_PAGE if path == "/" else script,
                )
                return
            route.fulfill(status=404, content_type="text/plain", body="")

        self.page.route("**/*", serve)
        self.page.goto(ORIGIN + "/")

    def tearDown(self) -> None:
        self.page.close()
        self.assertEqual(self.errors, [])

    def test_answer_links_to_served_files_download_in_place(self) -> None:
        base = f"/api/atlas/orgs/{ORG}/projects/{PROJECT}"
        links = {
            "deliverable": f"{base}/deliverables/{FILE}/download",
            "project_file": f"{base}/files/{FILE}/content?version={FILE}",
            "served": "/api/v1/terminals/atlas-files/files/serve/home/user/Tide%20table.pdf",
            "preview": f"{base}/deliverables/{FILE}/preview",
            "elsewhere": "https://example.org/Tide_table.pdf",
            "foreign": f"http://other.test{base}/deliverables/{FILE}/download",
            "page": "/c/30000000-0000-4000-8000-000000000001",
        }
        # Rendered after the page loaded, as a streamed answer is.
        self.page.evaluate(
            """links => {
                const answer = document.querySelector('#answer');
                for (const [name, href] of Object.entries(links)) {
                    const link = document.createElement('a');
                    link.id = name; link.href = href; link.target = '_blank';
                    link.rel = 'nofollow'; link.textContent = name;
                    answer.append(link);
                }
            }""",
            links,
        )
        self.page.wait_for_timeout(100)
        found = self.page.evaluate(
            """names => Object.fromEntries(names.map(name => {
                const link = document.getElementById(name);
                return [name, [link.getAttribute('download'), link.getAttribute('target')]];
            }))""",
            list(links),
        )
        self.assertEqual(found["deliverable"], ["", None])
        self.assertEqual(found["project_file"], ["", None])
        self.assertEqual(found["served"], ["Tide table.pdf", None])
        for name in ("preview", "elsewhere", "foreign", "page"):
            self.assertEqual(found[name], [None, "_blank"], name)


class ApprovalCardTests(BrowserTests):
    def setUp(self) -> None:
        import project_composer_browser as composer

        self.composer = composer
        ui = composer.ProjectComposerTests()
        ui.calls, ui.turns, ui.deliverables, ui.events = [], [], [], []
        ui.approvals, ui.errors = [], []
        ui.projects = [{"id": composer.PROJECT, "name": "Example"}]
        ui.context = self.browser.new_context()
        ui.page = ui.context.new_page()
        ui.page.on("pageerror", lambda error: ui.errors.append(str(error)))
        ui.context.route("**/*", ui.respond)
        ui.context.add_init_script(
            "localStorage.setItem('locale','en');"
            "window.atlasSideView={close(){},open(value){window.preview=value;}};"
        )
        self.ui = ui

    def tearDown(self) -> None:
        self.ui.context.close()
        self.assertEqual(self.ui.errors, [])

    # A decided overwrite is said by its turn once it ended (project_mode.js,
    # test_current_version_ui): the closed card is that of any other action.
    kind = "overwrite"

    def approval(self, decision: str = "pending") -> dict[str, Any]:
        return dict(
            id=self.composer.VERSION,
            session_id=self.composer.SESSION,
            action_kind=self.kind,
            paths=["Notes.md"],
            destination={"kind": "server"},
            maximum_bytes=40,
            expires_at="2099-01-01T00:00:00Z",
            decision=decision,
            action_digest="a" * 64,
        )

    def show(self, turn_state: str, *decisions: str) -> Any:
        c = self.composer
        self.ui.turns = [
            dict(
                id=c.VERSION,
                request_id=c.SESSION,
                action="work",
                state=turn_state,
                content_refs=[],
            )
        ]
        self.ui.events = [
            dict(
                org_id=c.ORG,
                project_id=c.PROJECT,
                conversation_id=c.CONVERSATION,
                request_id=c.SESSION,
                session_id=c.SESSION,
                version=1,
                seq=seq,
                type="approval",
                status="running" if decision == "pending" else "completed",
                output={"approval": self.approval(decision)},
            )
            for seq, decision in enumerate(decisions, 1)
        ]
        self.ui.mount("&session=" + c.SESSION)
        card = self.ui.page.locator("[data-approval]")
        card.wait_for()
        return card

    def test_a_decided_card_shows_the_decision_without_buttons(self) -> None:
        card = self.show("running", "pending", "allowed")
        self.assertEqual(card.get_attribute("data-decision"), "allowed")
        self.assertEqual(card.locator("strong").text_content(), "Overwrite · Approved")
        self.assertEqual(card.locator("button").count(), 0)

    def test_a_finished_turn_closes_a_card_no_longer_pending(self) -> None:
        self.kind = "delete"
        card = self.show("completed", "pending")
        self.assertEqual(card.get_attribute("data-decision"), "approvalClosed")
        self.assertEqual(
            card.locator("strong").text_content(), "Delete · No longer pending"
        )
        self.assertEqual(card.locator("button").count(), 0)

    def test_a_request_still_pending_keeps_its_buttons(self) -> None:
        # A request that outlives its turn (a command awaiting approval).
        self.ui.approvals = [self.approval()]
        card = self.show("completed", "pending")
        self.assertEqual(card.get_attribute("data-decision"), "pending")
        self.assertEqual(card.locator("strong").text_content(), "Pending approvals")
        self.assertTrue(card.get_by_role("button", name="Accept").is_enabled())


if __name__ == "__main__":
    unittest.main()
