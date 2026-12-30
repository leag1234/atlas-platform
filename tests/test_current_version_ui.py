"""What a person sees of the versions of a file: on the cards of a project
conversation, live and after reopening it, and beside the file links of the
chat. Synthetic HTTP fixtures, invented files."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
import unittest
from urllib.parse import urlsplit

from test_real_state_ui import BrowserTests
import own_tests
import project_composer_browser as composer

ROOT = Path(__file__).resolve().parents[1]
BASE = composer.BASE
FILE = "70000000-0000-4000-8000-000000000001"
# A folder the pages are drawn in, to look at them.
SHOTS = os.environ.get("ATLAS_TEST_SHOTS", "")


def uid(kind: int, number: int) -> str:
    return f"{kind}0000000-0000-4000-8000-{number:012}"


class CardTests(BrowserTests):
    def setUp(self) -> None:
        ui = composer.ProjectComposerTests()
        ui.calls, ui.turns, ui.deliverables, ui.events = [], [], [], []
        ui.approvals, ui.errors = [], []
        ui.projects = [{"id": composer.PROJECT, "name": "Example"}]
        ui.context = self.browser.new_context(locale="fr-FR")
        ui.page = ui.context.new_page()
        ui.page.on("pageerror", lambda error: ui.errors.append(str(error)))
        ui.context.add_init_script(
            "localStorage.setItem('locale','fr');"
            "window.atlasSideView={close(){},open(value){window.preview=value;}};"
        )
        ui.context.route("**/*", self.respond)
        self.ui, self.page = ui, ui.page
        self.files: list[dict[str, Any]] = []
        self.versions: list[tuple[int, int | None]] = []

    def tearDown(self) -> None:
        self.ui.context.close()
        self.assertEqual(self.ui.errors, [])

    def respond(self, route: Any) -> None:
        path = urlsplit(route.request.url).path
        if path == BASE + "/files":
            route.fulfill(json={"items": self.files, "next_cursor": None})
        elif path == "/project-mode":
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body='<html><head><link rel="stylesheet" href="/chat-ui.css">'
                '<link rel="stylesheet" href="/project-mode/style.css">'
                '</head><body><script src="/locale.js"></script>'
                '<script src="/client.js"></script></body></html>',
            )
        elif path in {"/project-mode/style.css", "/chat-ui.css"}:
            name = "chat-ui.css" if path == "/chat-ui.css" else "project_mode.css"
            css = ROOT / "services/orchestrator" / name
            route.fulfill(content_type="text/css", body=css.read_text())
        elif path.endswith("/content"):
            route.fulfill(content_type="text/csv", body="port,height\n")
        else:
            self.ui.respond(route)

    # ---- the project -------------------------------------------------------------

    def saved(self, *turns: int | None, name: str = "tides.csv") -> None:
        """The file as it stands after these turns each saved a version of it
        (None: a version nobody made a deliverable of)."""
        self.files = [
            dict(
                id=FILE,
                version_id=uid(5, len(turns)),
                folder_id=composer.VERSION,
                relative_path=name,
                locality="server",
                index_status="ready",
                availability="available",
                mime="text/csv",
                size_bytes=1000 * len(turns) + 240,
            )
        ]
        self.ui.deliverables = [
            dict(
                id=uid(6, number),
                file_id=FILE,
                file_version_id=uid(5, number),
                relative_path=name,
                turn_id=uid(4, turn),
                download_route=f"{BASE}/deliverables/{uid(6, number)}/download",
                mime="text/csv",
                size_bytes=1000 * number + 240,
                version=dict(
                    number=number,
                    count=len(turns),
                    current_version_id=uid(5, len(turns)),
                    current_at="2026-12-30T14:05:00Z",
                ),
            )
            for number, turn in enumerate(turns, 1)
            if turn is not None
        ]

    def said(self, *answers: str | None, last: str = "completed") -> None:
        """The turns of the conversation, each with its answer."""
        self.ui.turns = [
            dict(
                id=uid(8, number),
                request_id=uid(4, number),
                action="work",
                state=last if number == len(answers) else "completed",
                content_refs=[
                    dict(kind="question", text=f"Request {number}"),
                    *([dict(kind="answer", text=answer)] if answer else []),
                ],
            )
            for number, answer in enumerate(answers, 1)
        ]

    def asked(self, turn: int, number: int, decision: str) -> None:
        """An approval of a turn, as its events carry it."""
        value = dict(
            id=uid(9, number),
            session_id=composer.SESSION,
            action_kind="overwrite",
            paths=["tides.csv"],
            version_refs=[dict(file_id=FILE, version_id=uid(5, 1))],
            destination={"kind": "server"},
            maximum_bytes=40,
            expires_at="2099-01-01T00:00:00Z",
            decision=decision,
            action_digest="a" * 64,
        )
        self.ui.events.append(
            dict(
                org_id=composer.ORG,
                project_id=composer.PROJECT,
                conversation_id=composer.CONVERSATION,
                request_id=uid(4, turn),
                session_id=composer.SESSION,
                version=1,
                seq=len(self.ui.events) + 1,
                type="approval",
                status="running" if decision == "pending" else "completed",
                output={"approval": value},
            )
        )
        self.ui.approvals = [value] if decision == "pending" else []

    def opened(self) -> None:
        self.ui.mount("&session=" + composer.SESSION)
        self.page.wait_for_timeout(300)

    def cards(self) -> list[dict[str, Any]]:
        """The cards of the conversation, in order."""
        found: list[dict[str, Any]] = self.page.evaluate(
            """() => [...document.querySelectorAll('.atlas-project-transcript .atlas-project-file-card')].map(card => ({
                name: card.querySelector('strong').textContent,
                said: card.querySelector('small')?.textContent || '',
                actions: [...card.querySelectorAll('div > :is(a, button)')].map(node => node.textContent),
                links: [...card.querySelectorAll('a')].map(link => new URL(link.href).pathname.split('/').slice(-3).join('/')),
            }))"""
        )
        return found

    def answers(self) -> str:
        nodes = self.page.locator(".atlas-project-transcript .answer")
        return "\n".join(nodes.all_text_contents())

    def draw(self, name: str) -> None:
        if not SHOTS:
            return
        for width in (1280, 390):
            self.page.set_viewport_size({"width": width, "height": 900})
            self.page.wait_for_timeout(200)
            self.page.screenshot(path=f"{SHOTS}/{name}-{width}.png", full_page=True)

    # ---- the cards -----------------------------------------------------------------

    def test_each_card_says_its_version_and_offers_the_current_one_first(self) -> None:
        self.saved(1, 2, 3)
        self.said(
            *[
                f"[Télécharger tides.csv]({d['download_route']})"
                for d in self.ui.deliverables
            ]
        )
        self.opened()
        first, second, third = self.cards()
        self.assertEqual({c["name"] for c in (first, second, third)}, {"tides.csv"})
        for number, card in enumerate((first, second), 1):
            self.assertIn(f"Ancienne version ({number} sur 3)", card["said"])
            self.assertIn("30 décembre 2026", card["said"])
            self.assertEqual(
                card["actions"],
                [
                    "Aperçu de la version actuelle",
                    "Télécharger la version actuelle",
                    f"Télécharger la version {number}",
                ],
            )
            self.assertEqual(
                card["links"],
                [
                    f"files/{FILE}/content",
                    f"deliverables/{uid(6, number)}/download",
                ],
            )
        self.assertTrue(third["said"].startswith("Version 3 sur 3 · actuelle · 3,2"))
        self.assertEqual(third["actions"], ["Aperçu", "Télécharger"])
        # The panel shows the project: the file once, as it is now.
        panel = self.page.locator('[data-panel="files"] .atlas-project-file-card')
        self.assertEqual(panel.count(), 1)
        self.assertIn("Version 3 sur 3", panel.text_content() or "")
        self.draw("versions")

    def test_a_file_written_twice_in_a_turn_has_one_card(self) -> None:
        self.saved(1, 1)
        self.said("Fait.")
        self.opened()
        (card,) = self.cards()
        self.assertIn("Version 2 sur 2", card["said"])

    def test_a_project_file_linked_by_its_own_route_has_its_card(self) -> None:
        self.saved(1, None)
        route = f"{BASE}/files/{FILE}/content"
        self.said(
            "Fait.",
            f"Voilà.\n\nFichier du projet mis à jour : [tides.csv]({route}?version={uid(5, 2)})",
            f"Le fichier [tides.csv]({route}) est prêt.",
        )
        self.opened()
        first, second, third = self.cards()
        self.assertIn("Ancienne version (1 sur 2)", first["said"])
        for card in (second, third):
            self.assertEqual(card["name"], "tides.csv")
            self.assertEqual(card["actions"], ["Aperçu", "Télécharger"])
        text = self.answers()
        self.assertNotIn("Fichier du projet mis à jour", text)
        self.assertIn("Le fichier tides.csv est prêt.", text)

    # ---- one state per file and per turn ---------------------------------------------

    EXPIRED = (
        f"Non enregistré : [tides.csv]({BASE}/files/{FILE}/content#atlas-file=expired). "
        "La proposition a expiré sans réponse ; le fichier du projet est inchangé. La "
        "modification est conservée : il suffit de demander à Atlas de la proposer à "
        "nouveau."
    )

    def states(self) -> list[str]:
        return [line for line in self.answers().split("\n") if "nregistré" in line]

    def test_expired_then_proposed_again_then_saved(self) -> None:
        self.saved(1)
        self.asked(2, 1, "pending")
        self.asked(2, 1, "expired")
        self.said("Fait.", "Corrigé.\n\n" + self.EXPIRED)
        self.opened()
        cards = self.page.locator("[data-approval]")
        self.assertEqual(cards.count(), 0)
        (line,) = self.states()
        self.assertIn("il suffit de demander à Atlas", line)
        self.draw("expired")
        # Proposed again: the page follows without being reopened.
        self.asked(3, 2, "pending")
        self.said("Fait.", "Corrigé.\n\n" + self.EXPIRED, None, last="running")
        cards.wait_for(timeout=10000)
        self.page.wait_for_timeout(1700)
        self.assertEqual(cards.count(), 1)
        self.assertEqual(cards.get_attribute("data-decision"), "pending")
        (line,) = self.states()
        self.assertIn("proposée à nouveau plus loin", line)
        self.assertNotIn("expiré", line)
        self.draw("proposed-again")
        # Approved, and the turn ends.
        self.asked(3, 2, "allowed")
        self.saved(1, 3)
        self.said("Fait.", "Corrigé.\n\n" + self.EXPIRED, "C’est enregistré.")
        self.page.locator('[data-version="2/2"]').first.wait_for(timeout=10000)
        for reopened in (False, True):
            with self.subTest(reopened=reopened):
                if reopened:
                    self.opened()
                self.assertEqual(cards.count(), 0)
                self.assertIn("puis enregistré plus loin", self.states()[0])
                self.assertIn("(version 2)", self.states()[0])
                self.assertNotIn("expiré", self.answers())
                self.assertEqual(
                    [card["said"].split(" · ")[0] for card in self.cards()][1],
                    "Version 2 sur 2",
                )
        self.draw("saved")

    def test_a_stopped_turn_says_what_became_of_what_it_asked(self) -> None:
        for decision, words in (
            ("denied", "Cette modification a été refusée"),
            ("expired", "La proposition a expiré sans réponse"),
        ):
            with self.subTest(decision=decision):
                self.ui.events = []
                self.saved(1)
                self.asked(2, 1, "pending")
                self.asked(2, 1, decision)
                self.said("Fait.", None, last="cancelled")
                self.opened()
                (line,) = self.states()
                self.assertIn(words, line)
                self.assertEqual(self.page.locator("[data-approval]").count(), 0)


ORIGIN = "http://atlas.test"


class ChatLinkTests(BrowserTests):
    def test_a_link_to_an_older_version_says_it_and_offers_the_current_one(
        self,
    ) -> None:
        page = self.browser.new_page()
        self.addCleanup(page.close)
        script = (ROOT / "services/orchestrator/chat-ui.js").read_text()
        counts = {uid(6, 1): (1, 1)}
        body = (
            '<!doctype html><html lang="fr"><head><meta charset="utf-8"><script>'
            "localStorage.setItem('locale','fr')</script>"
            '<script src="/chat-ui.js"></script></head><body></body></html>'
        )

        def serve(route: Any) -> None:
            path = urlsplit(route.request.url).path
            identifier = path.rpartition("/")[2]
            if path == "/":
                route.fulfill(content_type="text/html", body=body)
            elif path == "/chat-ui.js":
                route.fulfill(content_type="text/javascript", body=script)
            elif identifier in counts:
                number, count = counts[identifier]
                route.fulfill(
                    json=dict(file_id=FILE, version=dict(number=number, count=count))
                )
            else:
                route.fulfill(status=404, body="")

        page.route("**/*", serve)
        page.goto(ORIGIN + "/")

        def answer(number: int) -> None:
            page.evaluate(
                """href => {
                    const answer = document.createElement('div');
                    answer.className = 'chat-assistant';
                    const link = document.createElement('a');
                    link.href = href; link.textContent = 'Télécharger notes.md';
                    answer.append(link); document.body.append(answer);
                }""",
                f"{BASE}/deliverables/{uid(6, number)}/download",
            )
            page.wait_for_timeout(600)

        def notes() -> list[str]:
            texts: list[str] = page.locator(
                "[data-atlas-file-version]"
            ).all_text_contents()
            return texts

        answer(1)
        self.assertEqual(notes(), [])
        # The next answer delivers its second version.
        counts.update({uid(6, 1): (1, 2), uid(6, 2): (2, 2)})
        answer(2)
        self.assertEqual(notes(), [" (version 1 sur 2 · version actuelle)"])
        self.assertEqual(
            page.locator("[data-atlas-file-version] a").get_attribute("href"),
            f"{BASE}/files/{FILE}/content",
        )
        # A later one: the same note is brought up to date, never a second one.
        counts.update({uid(6, 1): (1, 3), uid(6, 2): (2, 3), uid(6, 3): (3, 3)})
        answer(3)
        self.assertEqual(
            notes(),
            [
                " (version 1 sur 3 · version actuelle)",
                " (version 2 sur 3 · version actuelle)",
            ],
        )


load_tests = own_tests.only_own(__name__)

if __name__ == "__main__":
    unittest.main()
