"""A product used by someone who did not make it (services/orchestrator/critic.py)."""

from __future__ import annotations

import asyncio
import json
import unittest
from decimal import Decimal
from typing import Any

from services.orchestrator import critic, examiner

REQUEST = "Make me a page to plan my garden."
PAGE = examiner.Delivered("garden.html", b"<title>Garden</title><div class=bed></div>")


class Model:
    """Answers by role; a judge's answer may depend on what it was sent."""

    def __init__(
        self,
        critic_says: list[Any],
        reader_says: dict[str, list[Any]],
        suspects: Any = (),
    ):
        self.critic_says, self.reader_says = critic_says, reader_says
        self.suspects = suspects
        self.sent: list[str] = []

    async def complete(
        self, role: str, messages: list[dict[str, Any]], **_: Any
    ) -> examiner.Reply:
        if role == "look":
            return examiner.Reply("A wide empty screen.", Decimal("0.001"))
        self.sent.append(messages[-1]["content"])
        if messages[0]["content"] == critic.CRITIC:
            value = self.critic_says.pop(0)
        elif messages[0]["content"] == critic.SUSPECT:
            value = {"suspects": self.suspects}
        else:
            asked = messages[1]["content"]
            value = next(
                says.pop(0) for name, says in self.reader_says.items() if name in asked
            )
        return examiner.Reply(json.dumps(value), Decimal("0.01"))


class Browser:
    """Keeps the steps of each call; a bed is planted once clicked."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], bool]] = []

    async def app(
        self,
        name: str,
        content: bytes,
        steps: list[dict[str, Any]],
        seconds: float,
        picture: bool = False,
    ) -> dict[str, Any]:
        self.calls.append(([step["target"] for step in steps], picture))
        text = "Garden"
        reports: list[dict[str, Any]] = [{"step": 0, "ok": True, "state": state(text)}]
        for number, step in enumerate(steps, 1):
            text += f"\n{step['target']} planted"
            reports.append({"step": number, **step, "ok": True, "state": state(text)})
        return {
            "loaded": True,
            "steps": reports,
            "final": state(text),
            "page_errors": [],
            "blocked_requests": [],
            "dialogs": [],
            "picture": "QUJD" if picture else "",
        }

    async def tests(self, names: Any, seconds: float) -> None:
        return None


def state(text: str) -> dict[str, Any]:
    return {"title": "Garden", "text": text, "fields": [], "storage": {}}


def use(*targets: str, **more: Any) -> dict[str, Any]:
    return {
        "app": {
            "file": "garden.html",
            "steps": [{"action": "click", "target": target} for target in targets],
            **more,
        }
    }


def defect(what: str, about: str = "use", weight: str = "serious") -> dict[str, Any]:
    return dict(what=what, seen="s", expected="e", weight=weight, about=about)


def review(model: Model, browser: Browser, **more: Any) -> critic.Report:
    return asyncio.run(
        critic.review(REQUEST, [PAGE], model, browser, **more)  # type: ignore[arg-type]
    )


class CriticTests(unittest.TestCase):
    def test_a_refuted_report_falls_and_a_shown_one_stands_with_its_cause(self) -> None:
        model = Model(
            [
                use("Beds"),
                {
                    "works": ["it opens"],
                    "disappoints": [
                        defect("It looks bare", "look", "minor"),
                        defect("Roses cannot be planted"),
                        defect("Tulips vanish", weight="blocks"),
                        defect("Nobody knows"),
                    ],
                    "level": "A sketch.",
                },
            ],
            {
                "Roses": [
                    use("Roses"),
                    {"finding": "works", "shown": "+ Roses planted"},
                ],
                "Tulips": [
                    # Having read the source is no proof.
                    {"finding": "stands", "shown": "Tulips", "cause": "guess"},
                    use("Tulips"),
                    {"finding": "stands", "shown": "never said by any result"},
                    {"finding": "stands", "shown": "+ Tulips planted", "cause": "x"},
                ],
                "Nobody": [
                    use("a"),
                    {"finding": "stands", "shown": "invented"},
                    {"finding": "stands", "shown": "invented again"},
                ],
            },
        )
        report = review(model, Browser())
        self.assertTrue(report.completed)
        self.assertEqual(
            {item.what: item.finding for item in report.defects},
            {
                "It looks bare": "remark",
                "Roses cannot be planted": "works",
                "Tulips vanish": "stands",
                "Nobody knows": "unproven",
            },
        )
        self.assertEqual(
            [item.what for item in report.standing()],
            ["Tulips vanish", "It looks bare"],
        )
        self.assertEqual(report.standing()[0].cause, "x")
        self.assertIn(critic.NOT_TRIED, "".join(model.sent))
        self.assertIn(critic.NOT_SHOWN, "".join(model.sent))

    def test_the_page_stays_open_and_only_the_new_steps_are_told(self) -> None:
        browser = Browser()
        model = Model(
            [
                use("Beds"),
                use("Rose"),
                use("Shed", fresh=True),
                {"disappoints": []},
            ],
            {},
        )
        report = review(model, browser)
        self.assertTrue(report.completed)
        self.assertEqual(report.standing(), [])
        used = [steps for steps, _ in browser.calls if steps]
        self.assertEqual(used, [["Beds"], ["Beds", "Rose"], ["Shed"]])
        self.assertIn("+ Rose planted", model.sent[2])
        self.assertNotIn("+ Beds planted", model.sent[2])
        self.assertIn("THE SCREEN AFTER THE LAST STEP: A wide empty", model.sent[2])

    def test_a_long_session_opens_the_page_as_new_and_says_so(self) -> None:
        browser = Browser()
        many = [f"bed {number}" for number in range(critic.SERIES)]
        model = Model([use(*many)] * 4 + [{"disappoints": []}], {})
        review(model, browser)
        self.assertEqual(
            [len(steps) for steps, _ in browser.calls if steps], [10, 20, 30, 10]
        )
        self.assertTrue(any("opened as new" in text for text in model.sent))

    def test_known_points_are_tried_again_without_a_new_look(self) -> None:
        first = critic.Defect(
            "Roses", "s", "e", "blocks", finding="stands", shown="old"
        )
        model = Model(
            [],
            {"Roses": [use("Roses"), {"finding": "works", "shown": "Roses planted"}]},
        )
        report = review(model, Browser(), known=[first])
        self.assertEqual([item.finding for item in report.defects], ["works"])
        self.assertEqual(first.finding, "stands")

    def test_what_holds_nothing_back_is_not_tried(self) -> None:
        found = [defect("Roses lean", weight="minor"), defect("Tulips vanish")]
        shown = {"finding": "stands", "shown": "+ Tulips planted", "cause": "A leak"}
        # A trial of the first would find nobody to answer.
        model = Model(
            [use("Beds"), {"disappoints": found}], {"Tulips": [use("Tulips"), shown]}
        )
        report = review(model, Browser())
        self.assertEqual([item.what for item in report.standing()], ["Tulips vanish"])
        self.assertTrue(report.completed)

    def test_what_is_read_in_the_source_is_tried_like_the_rest(self) -> None:
        report = {"disappoints": [defect("Roses fade")], "level": "Fair."}
        readers = {
            "Roses": [use("Roses"), {"finding": "works", "shown": "+ Roses planted"}],
            "Water": [
                use("Pump"),
                {"finding": "stands", "shown": "+ Pump planted", "cause": "No tank"},
            ],
        }
        model = Model([use("Beds"), report], readers, [defect("Water runs out")])
        read = review(model, Browser())
        self.assertEqual([item.what for item in read.standing()], ["Water runs out"])
        asked = next(text for text in model.sent if "ALREADY REPORTED" in text)
        self.assertIn("- Roses fade", asked)
        self.assertIn("<div class=bed>", asked)
        # A review that was only half made is no proof that all is well.
        model = Model([use("Beds"), {"disappoints": []}], {}, "none")
        self.assertFalse(review(model, Browser()).completed)

    def test_a_critic_that_cannot_finish_says_nothing_of_the_product(self) -> None:
        class Silent(Model):
            async def complete(self, *_: Any, **__: Any) -> examiner.Reply:
                raise examiner.Unavailable("provider")

        report = review(Silent([], {}), Browser())
        self.assertFalse(report.completed)
        self.assertEqual(report.defects, [])


if __name__ == "__main__":
    unittest.main()
