"""The supervisor's page, its badge and the mark on what it sent, in a real
browser. Synthetic HTTP fixtures, invented projects."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from test_current_version_ui import SHOTS, CardTests, uid
import own_tests
import project_composer_browser as composer

PAGE = f"/api/atlas/orgs/{composer.ORG}/supervisor"
AT = "2026-12-31T09:00:00Z"


class SupervisorPageTests(CardTests):
    def setUp(self) -> None:
        super().setUp()
        self.capable = True
        self.sent: list[tuple[str, Any]] = []
        self.value: dict[str, Any] = dict(
            everywhere=False,
            on=True,
            projects=[
                dict(id=composer.PROJECT, name="Harbour survey", enabled=True),
                dict(id=uid(2, 7), name="Lamp inventory", enabled=False),
            ],
            activity=[
                self.row("Finished chart", "finished"),
                self.row("Tide tables", "moving", steps_done=3, steps_total=7),
                self.row("Buoy list", "waiting"),
                self.row("Lamp prices", "over_budget"),
            ],
            journal=[
                self.entry(1, "tell", "question", "Which year do the tides cover?"),
                self.entry(2, "answer", "finished", "Use metric units everywhere"),
                self.entry(3, "relaunch", "failed", "interrupted", read=True),
                self.entry(4, "checked", "done", "", read=True),
            ],
            unread=1,
            spent_eur=0.0012,
            day_eur=0.1,
        )

    def row(self, title: str, situation: str, **changes: Any) -> dict[str, Any]:
        value = dict(
            project_id=composer.PROJECT,
            project_name="Harbour survey",
            conversation_id=composer.CONVERSATION,
            title=title,
            turn_id=uid(8, 1),
            situation=situation,
            steps_done=0,
            steps_total=0,
            progress_at=AT,
        )
        return {**value, **changes}

    def entry(
        self, number: int, kind: str, state: str, detail: str, read: bool = False
    ) -> dict[str, Any]:
        return dict(
            id=uid(3, number),
            at=AT,
            project_id=composer.PROJECT,
            project_name="Harbour survey",
            conversation_id=composer.CONVERSATION,
            title="Document discussion",
            turn_id=uid(8, number),
            kind=kind,
            state=state,
            detail=detail,
            cost_eur=0.0004,
            read=read,
        )

    def respond(self, route: Any) -> None:
        path = urlsplit(route.request.url).path
        if path == "/api/atlas/me":
            route.fulfill(
                json=dict(
                    memberships=[
                        dict(org_id=composer.ORG, role="member", name="Orion")
                    ],
                    capabilities=dict(supervisor=self.capable),
                )
            )
        elif path == PAGE + "/read":
            self.sent.append(("read", None))
            self.value["unread"] = 0
            self.value["journal"] = [dict(e, read=True) for e in self.value["journal"]]
            route.fulfill(json=self.value)
        elif path == PAGE:
            if route.request.method == "PUT":
                asked = route.request.post_data_json
                self.sent.append(("switch", asked))
                for project in self.value["projects"]:
                    if asked["project_id"] in (None, project["id"]):
                        project["enabled"] = asked["enabled"]
                if asked["project_id"] is None:
                    self.value["everywhere"] = asked["enabled"]
            route.fulfill(json=self.value)
        else:
            super().respond(route)

    def shown(self, query: str = "&supervisor=true") -> None:
        self.page.goto(f"http://127.0.0.1:18790/project-mode?org={composer.ORG}{query}")
        self.page.wait_for_timeout(500)

    def test_the_page_says_what_moves_and_what_was_done(self) -> None:
        self.shown()
        page = self.page.locator(".atlas-project-supervisor")
        rows = page.locator("[data-situation]")
        self.assertEqual(
            rows.evaluate_all("rows => rows.map(row => row.dataset.situation)"),
            ["waiting", "over_budget", "moving", "finished"],
        )
        text = page.inner_text()
        for words in (
            "Attend votre réponse",
            "Étapes 3/7",
            "Une question pour vous :",
            "Which year do the tides cover?",
            "“Use metric units everywhere”",
            "Interrompue : relancée.",
            "Terminée, rien à signaler.",
        ):
            self.assertIn(words.lower(), text.lower())
        # An error code is said by its sentence, never shown.
        self.assertNotIn("interrupted", text)
        self.assertEqual(self.sent, [("read", None)])

    def test_off_the_switches_come_first(self) -> None:
        self.value.update(on=False, activity=[], journal=[], unread=0)
        self.shown()
        heads = self.page.locator(".atlas-project-supervisor h2").all_text_contents()
        self.assertEqual(heads[0], "Projets suivis")
        self.assertIn(
            "Le superviseur est désactivé",
            self.page.locator(".atlas-project-supervisor").inner_text(),
        )
        self.assertEqual(self.sent, [])

    def test_a_switch_is_sent_and_kept(self) -> None:
        self.shown()
        switches = self.page.get_by_role("switch")
        self.assertEqual(
            [box.is_checked() for box in switches.all()], [False, True, False]
        )
        self.page.get_by_role("switch", name="Lamp inventory").click()
        self.page.wait_for_timeout(200)
        self.assertEqual(
            self.sent[-1],
            ("switch", dict(enabled=True, project_id=uid(2, 7), locale="fr")),
        )
        self.assertTrue(
            self.page.get_by_role("switch", name="Lamp inventory").is_checked()
        )
        self.page.get_by_role("switch", name="Tous mes projets").click()
        self.page.wait_for_timeout(200)
        self.assertIsNone(self.sent[-1][1]["project_id"])

    def test_the_badge_and_the_entry(self) -> None:
        self.shown("")
        entry = self.page.locator("[data-supervisor]")
        self.assertEqual(entry.locator("span").inner_text(), "1")
        entry.click()
        self.page.wait_for_timeout(300)
        self.assertTrue(self.page.locator(".atlas-project-supervisor").is_visible())
        self.assertIn("supervisor=true", self.page.url)
        self.assertFalse(self.page.locator("[data-supervisor] span").is_visible())

    def test_no_entry_when_the_instance_does_not_have_it(self) -> None:
        self.capable = False
        self.shown("")
        self.assertEqual(self.page.locator("[data-supervisor]").count(), 0)

    def test_a_turn_it_sent_says_so(self) -> None:
        self.said("First answer", "Second answer")
        self.opened()
        marks = self.page.locator(".atlas-project-supervised")
        self.assertEqual(marks.all_text_contents(), ["Envoyé par le superviseur"])
        self.assertIn("Request 2", marks.first.locator("xpath=..").inner_text())

    def test_a_followed_project_can_be_seen_through(self) -> None:
        self.shown()
        # An installation that does not lead projects says nothing of it.
        self.assertEqual(self.page.locator("[data-lead]").count(), 0)
        self.led()
        self.shown()
        switch = self.page.locator("[data-lead]")
        self.assertIn("Mener à terme", switch.inner_text())
        self.sent.clear()
        switch.get_by_role("switch").click()
        self.page.wait_for_timeout(300)
        ((_, asked),) = (sent for sent in self.sent if sent[0] == "switch")
        self.assertEqual((asked["enabled"], asked["lead"]), (True, True))
        text = self.page.locator(".atlas-project-supervisor").inner_text()
        for words in (
            "Renvoyé à corriger",
            "1. The total forgets a line",
            "Prêt : essayé",
        ):
            self.assertIn(words, text)

    def led(self) -> None:
        """The first project is followed and may be led; the journal says so."""
        self.value["on"] = True
        self.value["projects"][0].update(enabled=True, lead=False)
        self.value["journal"] += [
            self.entry(7, "correct", "finished", "1. The total forgets a line"),
            self.entry(8, "tell", "ready", ""),
        ]

    def test_it_fits_a_phone_and_both_themes(self) -> None:
        self.led()
        for width, height in ((1280, 1100), (390, 844)):
            self.page.set_viewport_size(dict(width=width, height=height))
            for theme in ("light", "dark"):
                self.shown()
                self.page.evaluate(
                    "name => document.documentElement.className = name", theme
                )
                self.page.wait_for_timeout(150)
                wide = self.page.evaluate(
                    "document.querySelector('.atlas-project-center').scrollWidth - document.querySelector('.atlas-project-center').clientWidth"
                )
                self.assertLessEqual(wide, 0)
                left = self.page.locator(".atlas-project-left").bounding_box()
                middle = self.page.locator(".atlas-project-center").bounding_box()
                assert middle
                if left:
                    self.assertGreaterEqual(middle["x"], left["x"] + left["width"])
                for box in self.page.get_by_role("switch").all():
                    place = box.bounding_box()
                    assert place
                    self.assertLessEqual(place["x"] + place["width"], width)
                if SHOTS:
                    self.page.screenshot(
                        path=f"{SHOTS}/supervisor-{width}-{theme}.png", full_page=True
                    )


load_tests = own_tests.only_own(__name__)
