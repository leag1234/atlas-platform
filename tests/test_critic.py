"""A product used by someone who did not make it (services/orchestrator/critic.py)."""

from __future__ import annotations

import asyncio
import json
import time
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
        witness: dict[str, list[str]] | None = None,
        sorts: Any = (),
        undone: dict[str, dict[str, Any]] | None = None,
    ):
        self.undone = undone or {}
        self.sorted = list(sorts)
        self.critic_says, self.reader_says = critic_says, reader_says
        self.suspects = suspects
        # What the witness says of a report; by default, what its reader found.
        self.witness, self.found = witness or {}, "shown"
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
            # What it lists first is its own way to the suspects, nothing more.
            value = {"kept": [{"thing": "Water", "up": "none"}], "asked": []}
            value["suspects"] = self.suspects
        elif messages[0]["content"] == critic.SORT:
            value = {"sorted": self.sorted.pop(0) if self.sorted else []}
        elif messages[0]["content"] == critic.UNDO:
            report = messages[1]["content"].split("THE REPORT:")[1]
            value = next((v for k, v in self.undone.items() if k in report), {})
        elif messages[0]["content"] == critic.WITNESS:
            says = [
                says
                for name, says in self.witness.items()
                if name in messages[1]["content"] and says
            ]
            verdict = says[0].pop(0) if says else self.found
            # "same": a product without the defect gives this too.
            same = verdict == "same"
            value = {"verdict": "shown" if same else verdict, "why": "Seen."}
            value |= {"same": same, "right": "+ Roses planted"}
        else:
            asked = messages[1]["content"]
            value = next(
                says.pop(0) for name, says in self.reader_says.items() if name in asked
            )
            self.found = "absent" if value.get("finding") == "works" else "shown"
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

    async def run(self, command: str, seconds: float) -> dict[str, Any]:
        self.calls.append(([command], False))
        if command == "broken":
            raise RuntimeError("no container")
        return {"output": f"{command}: lent twice\n", "exit_code": 3}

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

    def test_a_program_is_run_and_what_it_prints_proves_the_defect(self) -> None:
        lends = {"run": {"command": "python3 desk.py lend", "seconds": 5}}
        stands = {"finding": "stands", "shown": "python3 desk.py lend: lent twice"}
        model = Model(
            [{"works": [], "disappoints": [defect("One tool is lent twice")]}],
            {"One tool is lent twice": [lends, stands]},
        )
        browser = Browser()
        (point,) = review(model, browser).defects
        self.assertEqual(point.finding, "stands")
        self.assertIn(
            "[exit code 3]\npython3 desk.py lend: lent twice",
            "".join(model.sent),
        )
        # The same command says later whether it was corrected.
        self.assertEqual(json.loads(point.replay), lends)

    def test_what_could_not_be_tried_does_not_make_a_clean_report(self) -> None:
        broken = {"run": {"command": "broken"}}
        gives_up = {"finding": "stands", "shown": "I read it in the source"}
        lends = {"run": {"command": "python3 desk.py lend"}}
        stands = {"finding": "stands", "shown": "python3 desk.py lend: lent twice"}
        for tries, completed, blind in (
            ([broken, gives_up, gives_up], False, "RuntimeError"),
            ([broken, lends, gives_up, gives_up], True, ""),
            ([broken, lends, stands], True, ""),
        ):
            with self.subTest(tries=len(tries), completed=completed):
                model = Model(
                    [{"works": [], "disappoints": [defect("Lent twice")]}],
                    {"Lent twice": tries},
                )
                report = review(model, Browser())
                self.assertEqual((report.completed, report.blind), (completed, blind))

    def test_a_program_is_not_opened_as_a_page(self) -> None:
        program = examiner.Delivered("desk.py", b"print('Lend')")
        reader = critic.Session(
            [program],
            Model([], {}),
            Browser(),  # type: ignore[arg-type]
            examiner.Usage(),
            time.monotonic() + 60,
            False,
        )
        steps = [{"action": "click", "target": "Lend"}]
        said = asyncio.run(reader.act({"app": {"file": "desk.py", "steps": steps}}))
        self.assertIn("use it with run", said)
        for asked in ({}, {"command": " "}, {"command": 4}):
            self.assertIn("needs a command", asyncio.run(reader.act({"run": asked})))
        said = asyncio.run(reader.act({"run": {"command": "broken"}}))
        self.assertIn("the computer", said)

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

    def test_a_result_of_other_steps_proves_nothing(self) -> None:
        """A line quoted from any result was a proof: what worked was reported
        broken on the strength of something else that was done."""
        stands = {"finding": "stands", "shown": "+ Shed planted", "cause": "x"}
        right = {"finding": "stands", "shown": "+ Roses planted", "cause": "x"}
        model = Model(
            [use("Beds"), {"disappoints": [defect("Roses vanish")]}],
            {"Roses": [use("Shed"), stands, use("Roses", fresh=True), right]},
            witness={"Roses": ["other", "absent"]},
        )
        report = review(model, Browser())
        self.assertEqual([item.finding for item in report.defects], ["works"])
        sent = "".join(model.sent)
        self.assertIn("does not show what is reported: Seen.", sent)
        # The witness has what was done and what came back, never the source.
        witnessed = [text for text in model.sent if "WHAT CAME BACK" in text]
        self.assertEqual(len(witnessed), 2)
        self.assertNotIn("<div class=bed>", "".join(witnessed))
        # Opened as new, the page owes nothing to what was done before.
        self.assertNotIn("Shed planted", witnessed[1])

    def test_a_proof_tells_a_right_product_from_a_wrong_one(self) -> None:
        """Steps that give the same on both were kept as a proof: the defect still
        "stood" once corrected, and the project was stuck on it."""
        stands = {"finding": "stands", "shown": "+ Roses planted", "cause": "x"}
        for said, finding in (
            (["same", "shown", "shown"], "stands"),
            # One reader alone does not hold a project back.
            (["shown", "other", "shown", "shown"], "stands"),
            # Two who disagree settle nothing: it is tried again.
            (["shown", "absent", "shown", "shown"], "stands"),
            (["shown", "absent", "absent"], "works"),
            (["same"] * 9, "unproven"),
        ):
            model = Model(
                [use("Beds"), {"disappoints": [defect("Roses vanish")]}],
                {"Roses": [use("Roses"), *(dict(stands) for _ in range(9))]},
                witness={"Roses": list(said)},
            )
            report = review(model, Browser())
            self.assertEqual([item.finding for item in report.defects], [finding], said)
            if said[0] == "same":
                sent = "".join(model.sent)
                self.assertIn("gives the same with these steps: + Roses", sent)

    def test_what_is_not_worth_a_trial_is_sorted_out(self) -> None:
        """Without what it had asked before, a review asked for the opposite."""
        asked = [dict(what="Roses start alone", expected="One click plants them")]
        reports = ["Roses need a click", "Tulips vanish", "Tulips go", "Moss is green"]
        reports += ["Moss is not blue", "Ferns wilt"]
        stands = {"finding": "stands", "shown": "+ Tulips planted", "cause": "x"}
        agreed = [
            dict(report=2, **{"as": "same"}, of=3),
            dict(report=3, **{"as": "same"}, of=2),
            dict(report=4, **{"as": "taste"}),
            # What it says again is not tried: it is.
            dict(report=5, **{"as": "same"}, of=4),
            dict(report=9, **{"as": "taste"}),
            dict(report=[1], **{"as": {}}),
            "nothing",
        ]
        quoted = dict(number=1, said="One click plants them", as_asked=True)
        model = Model(
            [use("Beds"), {"disappoints": [defect(what) for what in reports]}],
            {
                name: [use("Tulips"), dict(stands)]
                for name in ("Tulips vanish", "Moss is not", "Ferns")
            },
            sorts=[agreed, [*agreed, dict(report=6, **{"as": "taste"})]],
            undone={"Roses": quoted},
        )
        report = review(model, Browser(), asked=asked)
        self.assertEqual(
            [item.finding for item in report.defects],
            ["undo", "stands", "same", "taste", "stands", "stands"],
        )
        self.assertEqual(report.defects[0].shown, "One click plants them")
        # The critic and the reader of the source are told what was asked before.
        told = [text for text in model.sent if "- Roses start alone -> One" in text]
        self.assertEqual(len(told), 2)
        # Without the words of a change, nothing says that it takes one back.
        for changed in (
            dict(said="Two clicks"),
            dict(said=""),
            dict(number=2),
            dict(number=None),
            dict(as_asked=False),
        ):
            model = Model(
                [use("Beds"), {"disappoints": [defect("Tulips vanish")]}],
                {"Tulips": [use("Tulips"), dict(stands)]},
                undone={"Tulips": {**quoted, **changed}},
            )
            standing = review(model, Browser(), asked=asked).standing()
            self.assertEqual(len(standing), 1, changed)

    def test_what_showed_a_defect_is_done_again_once_corrected(self) -> None:
        stands = {"finding": "stands", "shown": "+ Roses planted", "cause": "x"}
        model = Model(
            [use("Beds"), {"disappoints": [defect("Roses vanish")]}],
            {"Roses": [use("Gate"), use("Roses"), stands]},
        )
        (found,) = review(model, Browser()).standing()
        steps = json.loads(found.replay)["app"]["steps"]
        self.assertEqual([step["target"] for step in steps], ["Gate", "Roses"])
        # Nobody has to find it anew: one look at the same steps says it.
        for verdict, finding in (("absent", "works"), ("shown", "stands")):
            browser, model = Browser(), Model([], {}, witness={"Roses": [verdict]})
            (item,) = review(model, browser, known=[found]).defects
            self.assertEqual((item.finding, item.cause), (finding, "x"))
            self.assertIn((["Gate", "Roses"], False), browser.calls)
            self.assertEqual(item.replay, found.replay)
        # The same steps do not see the correction: a new look does, and is believed.
        works = {"finding": "works", "shown": "+ Arch planted"}
        model = Model(
            [],
            {"Roses": [use("Arch"), works]},
            witness={"Roses": ["shown", "absent"]},
        )
        (item,) = review(model, Browser(), known=[found]).defects
        self.assertEqual((item.finding, item.shown), ("works", "+ Arch planted"))
        # A control that changed its name is looked for.
        model = Model(
            [],
            {"Roses": [use("Rose bed"), {"finding": "works", "shown": "Rose bed"}]},
            witness={"Roses": ["other", "absent"]},
        )
        (item,) = review(model, Browser(), known=[found]).defects
        self.assertEqual(item.finding, "works")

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

    def test_a_critic_without_rounds_is_asked_again_for_its_report(self) -> None:
        look = {"app": {"file": "garden.html", "steps": []}, "trying": "one more"}
        end = {"works": ["planting"], "disappoints": [], "level": "fair"}
        # Its six rounds, then one action too many before the report.
        model, browser = Model([look] * 7 + [end], {}), Browser()
        report = review(model, browser)
        self.assertTrue(report.completed)
        self.assertEqual(report.works, ["planting"])
        self.assertIn(critic.NOT_A_REPORT, model.sent)
        # That last action was not run, and it is not asked for ever.
        self.assertEqual(sum(picture for _, picture in browser.calls), 6)
        self.assertFalse(review(Model([look] * 9, {}), Browser()).completed)

    def test_a_critic_that_cannot_finish_says_nothing_of_the_product(self) -> None:
        class Silent(Model):
            async def complete(self, *_: Any, **__: Any) -> examiner.Reply:
                raise examiner.Unavailable("provider")

        report = review(Silent([], {}), Browser())
        self.assertFalse(report.completed)
        self.assertEqual(report.defects, [])


if __name__ == "__main__":
    unittest.main()
