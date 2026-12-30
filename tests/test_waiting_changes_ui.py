"""What a person sees of a change that waits for them: its card in the turn that
proposed it, live and after reopening the conversation, and what their answer
does. Synthetic HTTP fixtures, invented files."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from test_current_version_ui import BASE, FILE, SHOTS, CardTests, uid
import own_tests
import project_composer_browser as composer

DIFF = "@@ -1,2 +1,3 @@\n port,height\n-Calder,4.1\n+Calder,4.3\n+Wren,<b>3.9</b>\n"
SAID = (
    f"C’est prêt.\n\nProposé : [tides.csv]({BASE}/files/{FILE}/content"
    "#atlas-file=waiting). La modification attend votre approbation sur sa carte, pendant "
    "7 jours au plus ; le fichier du projet est inchangé d’ici là."
)
CARD = "[data-proposal]"


class ProposalCardTests(CardTests):
    def setUp(self) -> None:
        super().setUp()
        self.proposals: list[dict[str, Any]] = []
        self.decisions: list[tuple[str, dict[str, Any]]] = []
        self.refused = ""
        self.saved(1)

    def respond(self, route: Any) -> None:
        path = urlsplit(route.request.url).path
        if path == BASE + "/approvals":
            route.fulfill(json={"items": self.proposals, "next_cursor": None})
        elif path.startswith(BASE + "/approvals/") and path.endswith("/decision"):
            identifier = path.split("/")[-2]
            asked = route.request.post_data_json
            self.decisions.append((identifier, asked))
            (item,) = [i for i in self.proposals if i["id"] == identifier]
            if self.refused:
                item["state"] = self.refused
                route.fulfill(status=409, json={"error": {"code": "revision_conflict"}})
                return
            item["state"] = "allowed" if asked["allow"] else "denied"
            if asked["allow"]:
                self.saved(1, 2)
            route.fulfill(json=dict(item["approval"], decision=item["state"]))
        else:
            super().respond(route)

    def waits(self, turn: int = 2, number: int = 1, **changes: Any) -> dict[str, Any]:
        item = dict(
            id=uid(9, number),
            state="waiting",
            session_id=composer.SESSION,
            conversation_id=composer.CONVERSATION,
            request_id=uid(4, turn),
            file_id=FILE,
            path="tides.csv",
            sha256="b" * 64,
            created_at="2026-12-30T14:05:00Z",
            change=dict(
                size_before=30, size_after=44, added=2, removed=1, diff=DIFF, cut=False
            ),
            approval=dict(
                id=uid(9, number),
                action_digest="a" * 64,
                expires_at="2027-01-06T14:05:00Z",
            ),
        )
        item.update(changes)
        self.proposals.insert(0, item)
        return item

    def draw(self, name: str) -> None:
        """The card in the middle of the page, at each width."""
        for width in (1280, 390) if SHOTS else ():
            self.page.set_viewport_size({"width": width, "height": 900})
            shown = self.page.locator(
                f".atlas-project-transcript :is({CARD}, .atlas-project-file-card)"
            ).last
            shown.evaluate("node => node.scrollIntoView({block: 'center'})")
            self.page.wait_for_timeout(200)
            self.page.screenshot(path=f"{SHOTS}/{name}-{width}.png")

    def texts(self) -> str:
        return " ".join(self.page.locator(CARD).all_text_contents())

    def test_the_card_after_reopening_and_the_click(self) -> None:
        item = self.waits()
        self.said("Fait.", SAID, "Bonne question.")
        self.opened()
        card = self.page.locator(CARD)
        self.assertEqual(card.count(), 1)
        text = card.text_content() or ""
        self.assertIn("Modification à approuver", text)
        self.assertIn("jusqu’au 6 janvier", text)
        self.assertIn("Lignes ajoutées : 2 · retirées : 1", text)
        # The card says it: the line of the answer does not repeat it.
        self.assertNotIn("Proposé :", self.answers())
        self.assertIn("C’est prêt.", self.answers())
        # In the turn that proposed it, and named from the end of the page.
        turn = card.locator("xpath=ancestor::article[1]")
        self.assertIn("attend votre approbation", turn.text_content() or "")
        self.assertEqual(self.page.locator(".atlas-project-above").count(), 1)
        # What will change, as text whatever the file holds.
        card.locator("summary").click()
        self.assertIn("+Wren,<b>3.9</b>", card.text_content() or "")
        self.assertEqual(card.locator("b").count(), 0)
        self.draw("waiting")
        card.get_by_role("button", name="Approuver").click()
        self.page.locator('[data-version="2/2"]').first.wait_for(timeout=10000)
        self.assertEqual(
            self.decisions, [(item["id"], dict(allow=True, action_digest="a" * 64))]
        )
        for reopened in (False, True):
            with self.subTest(reopened=reopened):
                if reopened:
                    # The version was given to the turn that proposed it.
                    self.ui.deliverables[-1]["turn_id"] = uid(4, 2)
                    self.opened()
                self.assertEqual(self.page.locator(CARD).count(), 0)
                self.assertNotIn("attend", self.page.locator("body").inner_text())
                self.assertIn("Version 2 sur 2", self.cards()[-1]["said"])
        self.draw("approved")

    def test_the_card_says_what_the_check_found(self) -> None:
        self.waits(
            open_checks=[
                dict(statement="Les hauteurs restent en mètres", met_before=True),
                dict(statement="Le port <i>Wren</i> est ajouté", met_before=False),
            ]
        )
        self.said("Fait.", SAID)
        self.opened()
        card = self.page.locator(CARD)
        self.assertIn("La version actuelle reste en place", card.text_content() or "")
        broken, unmet = card.locator("[data-checks]").all()
        self.assertEqual(broken.all_inner_texts(), ["Les hauteurs restent en mètres"])
        self.assertIn("<i>Wren</i>", unmet.inner_text())
        self.assertEqual(card.locator("i").count(), 0)
        self.draw("checks")
        # The person still decides.
        self.assertEqual(card.get_by_role("button", name="Approuver").count(), 1)

    def test_declined(self) -> None:
        self.waits()
        self.said("Fait.", SAID)
        self.opened()
        self.page.locator(CARD).get_by_role("button", name="Refuser").click()
        self.page.get_by_text("Cette modification a été refusée").wait_for(
            timeout=10000
        )
        self.assertEqual(self.decisions[0][1]["allow"], False)
        self.assertEqual(self.page.locator(CARD + " button").count(), 0)
        self.assertEqual(len(self.cards()), 1)

    def test_what_can_no_longer_be_written_says_it(self) -> None:
        for state, words, again in (
            ("file_changed", "a changé depuis cette proposition", True),
            ("rights_changed", "règles de l’organisation ont changé", True),
            ("expired", "La proposition a expiré sans réponse", True),
            ("denied", "Cette modification a été refusée", False),
        ):
            with self.subTest(state=state):
                self.proposals = []
                self.waits(state=state)
                self.said("Fait.", SAID)
                self.opened()
                self.assertIn(words, self.texts())
                self.assertNotIn("Approuver", self.texts())
                self.assertNotIn("attend votre approbation", self.answers())
                button = self.page.get_by_role("button", name="Redemander à Atlas")
                self.assertEqual(button.count(), int(again))
                if again:
                    button.click()
                    field = self.page.locator("textarea").first
                    self.assertIn("tides.csv", field.input_value())
                if state == "file_changed":
                    self.draw("file-changed")

    def test_the_file_changes_before_the_click(self) -> None:
        self.waits()
        self.refused = "file_changed"
        self.said("Fait.", SAID)
        self.opened()
        self.page.locator(CARD).get_by_role("button", name="Approuver").click()
        self.page.get_by_text("a changé depuis cette proposition").wait_for(
            timeout=10000
        )
        self.assertEqual(self.page.locator('[data-version="2/2"]').count(), 0)

    def test_a_newer_proposal_and_two_files(self) -> None:
        self.waits(2, 1, state="replaced")
        self.waits(3, 2)
        self.waits(3, 3, file_id=uid(7, 2), path="crew.md")
        self.said("Fait.", SAID, "Voilà.")
        self.opened()
        cards = self.page.locator(CARD)
        waiting = self.page.locator(CARD + '[data-state="waiting"]')
        self.assertEqual(waiting.count(), 2)
        self.assertIn("proposée à nouveau plus loin", self.page.inner_text("body"))
        self.assertGreaterEqual(cards.count(), 2)
        self.draw("two-files")


load_tests = own_tests.only_own(__name__)
