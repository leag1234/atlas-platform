"""The constraint pipeline never makes a reply worse (docs/33, section 4 bis).

- a count or form about one PART of the reply is never checked on the whole
  reply: per part when the parts are delimited, otherwise undecided;
- a repair keeps the subject, the content and every delivered item, never
  copies the person's instructions, is never empty, and replaces the reply
  only when it passes strictly more constraints and loses none;
- a gap is said only for what code decided failed, naming what is missing,
  impersonally (right in either register);
- a reply code wrote for a stopped turn is neither checked nor rewritten;
- one log line per turn, counts only.

Fictional content in English, French, German, Spanish and Italian.
"""

import asyncio
from decimal import Decimal
from collections.abc import Coroutine
import json
import os
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock

from services.orchestrator.constraints import checks, pipeline, verify
from services.orchestrator.constraints.pipeline import delivered
from services.orchestrator.constraints.checks import Result
from services.orchestrator.constraints.model import Constraint, part_of
from services.orchestrator.constraints.views import answer_view

LINK = "[Open buoy-counter (version 1)](/api/atlas/artifacts/b7/versions/1/open)"


def run(coroutine: Coroutine[Any, Any, pipeline.Outcome]) -> pipeline.Outcome:
    return asyncio.run(coroutine)


class Gateway:
    """Answers each call kind (reading, verifier, repair) from a script."""

    MARKERS = {
        "read": "FORM and exact CONTENT",
        "verify": "You check a reply",
        "repair": "You correct a reply",
        "confirm": "another reader found",
    }

    def __init__(self, **replies: Any) -> None:
        self.replies = replies
        self.payloads: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, payload: dict[str, Any], seconds: float) -> dict[str, Any]:
        system = payload["messages"][0]["content"]
        if "another reader found" in system and "confirm" not in self.replies:
            # A second reading that agrees with the first (the person asked for it).
            sent = json.loads(payload["messages"][1]["content"])
            ids = [item["id"] for item in sent.get("constraints", [])]
            return {"text": json.dumps({"confirmed": ids}), "cost_eur": "0.0001"}
        if "another reader found" in system and callable(self.replies.get("confirm")):
            self.payloads.append(("confirm", payload))
            sent = json.loads(payload["messages"][1]["content"])
            reply = self.replies["confirm"](sent)
            return {"text": json.dumps(reply), "cost_eur": "0.0001"}
        for name, marker in self.MARKERS.items():
            if marker in system:
                self.payloads.append((name, payload))
                reply = self.replies.get(name)
                if reply is None:
                    return {"text": "{}"}
                text = reply if isinstance(reply, str) else json.dumps(reply)
                return {"text": text, "cost_eur": "0.0003"}
        return {"text": "{}"}

    def sent(self, name: str) -> dict[str, Any]:
        payload = next(p for kind, p in self.payloads if kind == name)
        return dict(json.loads(payload["messages"][1]["content"]))


def items(count: int, quote: str) -> dict[str, Any]:
    return {
        "kind": "items",
        "scope": "answer",
        "count": count,
        "relation": "exact",
        "quote": quote,
        "statement": quote,
    }


class ModelProfile(unittest.TestCase):
    def setUp(self) -> None:
        import packages.profiles as profiles

        self._picture_profile = profiles.picture_profile
        profiles.picture_profile = lambda role: "fast-check"

    def tearDown(self) -> None:
        import packages.profiles as profiles

        profiles.picture_profile = self._picture_profile


class PartScope(ModelProfile):
    PERSON_EN = (
        "Before you book anything, sketch two picnic menus for the lighthouse "
        "crew: one with 4 dishes and one with 6. Start your reply with "
        '"Two menus".'
    )

    def outcome(self, person: str, reply: str, read: list[dict[str, Any]]) -> Any:
        return run(
            pipeline.enforce(
                [("user", person)],
                reply,
                complete=Gateway(read={"constraints": read}),
                run_mode="full",
            )
        )

    def menus(self, *sizes: int) -> str:
        parts = ["Two menus"]
        for number, size in enumerate(sizes, start=1):
            dishes = "\n".join(f"- dish {number}.{n}" for n in range(1, size + 1))
            parts.append(f"**Menu {number}**\n{dishes}")
        return "\n\n".join(parts)

    def test_counts_of_two_parts_are_checked_per_part(self) -> None:
        read = [items(4, "one with 4 dishes"), items(6, "one with 6")]
        outcome = self.outcome(self.PERSON_EN, self.menus(6, 4), read)
        parts = [c for c in outcome.constraints if c.kind == "items"]
        self.assertEqual({c.part for c in parts}, {"one"})
        verdicts = {r.id: r.passed for r in outcome.results}
        self.assertTrue(all(verdicts[c.id] for c in parts))
        self.assertEqual(outcome.unmet(), [])

    def test_a_part_no_list_meets_is_a_certain_gap(self) -> None:
        read = [items(4, "one with 4 dishes"), items(6, "one with 6")]
        outcome = self.outcome(self.PERSON_EN, self.menus(4, 5), read)
        self.assertEqual([c.count for c in outcome.unmet()], [6])

    def test_parts_not_delimited_are_undecided_never_a_gap(self) -> None:
        read = [items(4, "one with 4 dishes"), items(6, "one with 6")]
        merged_list = "Two menus\n\n" + "\n".join(f"- dish {n}" for n in range(10))
        outcome = self.outcome(self.PERSON_EN, merged_list, read)
        self.assertEqual(outcome.unmet(), [])
        self.assertEqual(outcome.unmet(), [])

    def test_more_part_counts_than_parts_are_undecided(self) -> None:
        person = (
            "Proposez-moi trois menus de fête pour le club de voile : un de 2 plats, "
            "un de 3 et un de 4."
        )
        read = [
            items(2, "un de 2 plats"),
            items(3, "un de 3"),
            items(4, "un de 4"),
        ]
        reply = (
            "**Menu A**\n- soupe\n- tarte\n\n**Menu B**\n- salade\n- poisson\n- flan"
        )
        outcome = self.outcome(person, reply, read)
        self.assertTrue(all(r.passed is None for r in outcome.results))
        self.assertEqual(outcome.unmet(), [])

    def test_each_part_is_checked_on_every_introduced_part(self) -> None:
        person = (
            "Gliedere die Antwort in zwei Abschnitte, Anreise und Ausrüstung, mit "
            "jeweils drei Stichpunkten."
        )
        read = [items(3, "mit jeweils drei Stichpunkten")]
        good = (
            "## Anreise\n- Zug\n- Rad\n- Bus\n\n## Ausrüstung\n- Zelt\n- Lampe\n- Seil"
        )
        short = "## Anreise\n- Zug\n- Rad\n- Bus\n\n## Ausrüstung\n- Zelt\n- Lampe"
        passed = run(
            pipeline.enforce(
                [("user", person)],
                good,
                complete=Gateway(read={"constraints": read}),
                run_mode="full",
            )
        )
        self.assertEqual([c.part for c in passed.constraints], ["each"])
        self.assertEqual(passed.unmet(), [])
        failed = run(
            pipeline.enforce(
                [("user", person)],
                short,
                complete=Gateway(read={"constraints": read}),
                run_mode="full",
            )
        )
        self.assertTrue(failed.unmet())

    def test_counts_that_cannot_all_hold_on_the_whole_reply(self) -> None:
        person = "Dame exactamente tres ideas para decorar el faro y dos ejemplos de colores."
        read = [items(3, "tres ideas"), items(2, "dos ejemplos")]
        reply = "- guirnaldas\n- farolillos\n- banderines\n- azul\n- blanco"
        outcome = self.outcome(person, reply, read)
        self.assertEqual({c.part for c in outcome.constraints}, {"one"})
        self.assertEqual(outcome.unmet(), [])

    def test_one_count_read_twice_stays_on_the_whole_reply(self) -> None:
        person = "Réponds en deux phrases : pourquoi les bouées sont-elles rouges ?"
        read = [
            {
                "kind": "sentences",
                "scope": "answer",
                "count": 2,
                "quote": "en deux phrases",
                "statement": "deux phrases",
            }
        ]
        reply = "Pour être vues. Le rouge tranche. La mer est bleue. Voilà."
        outcome = run(
            pipeline.enforce(
                [("user", person)],
                reply,
                complete=Gateway(read={"constraints": read}),
                run_mode="full",
            )
        )
        self.assertEqual([c.part for c in outcome.constraints], [""])
        self.assertTrue(outcome.unmet())

    def test_an_offered_sentence_is_a_part_not_the_reply_length(self) -> None:
        person = "¿Me propones una frase de cierre para el boletín del club de remo?"
        reply = (
            "«Nos vemos en el agua el sábado.»\n\nEs breve y deja la cita clara. "
            "Si prefieres otro tono, dímelo."
        )
        outcome = run(pipeline.enforce([("user", person)], reply, run_mode="code"))
        self.assertEqual([c.part for c in outcome.constraints], ["one"])
        self.assertEqual(outcome.unmet(), [])
        whole = run(
            pipeline.enforce(
                [("user", "Responde en una frase: ¿cuándo sale el bote?")],
                "Sale a mediodía. Llega tarde.",
                run_mode="code",
            )
        )
        self.assertTrue(whole.unmet())

    def test_words_about_parts(self) -> None:
        self.assertEqual(part_of("one with 4 dishes and one with 6"), "one")
        self.assertEqual(part_of("l'autre en cinq points"), "one")
        self.assertEqual(part_of("zwei Listen mit Ideen"), "one")
        self.assertEqual(part_of("tres puntos por sección"), "each")
        self.assertEqual(part_of("tre punti in ogni sezione"), "each")
        self.assertEqual(part_of("Toujours en une phrase, à chaque réponse"), "")
        self.assertEqual(part_of("in exactly three bullet points"), "")
        self.assertEqual(part_of("entre trois et cinq points"), "")
        self.assertEqual(part_of("Suggest one sentence for the invitation card"), "one")
        self.assertEqual(part_of("Schlag mir einen Satz für die Karte vor"), "one")
        self.assertEqual(part_of("Answer in one sentence for now"), "")


class Repairs(ModelProfile):
    PERSON = (
        "Name three tide-pool creatures as bullet points, then hold on until I "
        "pick one."
    )
    NUMBERED = "1. Sea star\n2. Hermit crab\n3. Anemone"
    READ = {
        "constraints": [
            {
                "kind": "list_style",
                "scope": "answer",
                "style": "bullets",
                "quote": "as bullet points",
                "statement": "bullet points",
            }
        ]
    }

    def repaired(self, rewrite: str, person: str = "", reply: str = "") -> Any:
        gateway = Gateway(read=self.READ, repair={"answer": rewrite})
        outcome = run(
            pipeline.enforce(
                [
                    ("user", "Hi."),
                    ("assistant", "Hello."),
                    ("user", person or self.PERSON),
                ],
                reply or self.NUMBERED,
                complete=gateway,
                run_mode="full",
            )
        )
        return outcome, gateway

    def test_repair_gets_the_conversation_and_is_kept_when_better(self) -> None:
        outcome, gateway = self.repaired("- Sea star\n- Hermit crab\n- Anemone")
        sent = gateway.sent("repair")
        self.assertEqual(
            [m["role"] for m in sent["conversation"]], ["user", "assistant", "user"]
        )
        self.assertIn("tide-pool", sent["conversation"][-1]["text"])
        self.assertEqual(outcome.repaired, "model")
        self.assertEqual(outcome.unmet(), [])

    def test_repair_copying_the_instruction_is_dropped(self) -> None:
        outcome, _ = self.repaired(
            "- Sea star\n- Hermit crab\n- Anemone\n\nHold on until I pick one."
        )
        self.assertEqual(outcome.answer, self.NUMBERED)
        self.assertIn("model:parrots_request", outcome.dropped)

    def test_repair_with_other_content_is_dropped(self) -> None:
        outcome, _ = self.repaired("- Introduction\n- Development\n- Conclusion")
        self.assertEqual(outcome.answer, self.NUMBERED)
        self.assertIn("model:new_content", outcome.dropped)
        # What code decided is still said, naming what is missing.
        self.assertTrue(outcome.unmet())

    def test_repair_adding_a_turn_failure_is_dropped(self) -> None:
        outcome, _ = self.repaired(
            "I could not attach the file.\n\n- Sea star\n- Hermit crab\n- Anemone"
        )
        self.assertEqual(outcome.answer, self.NUMBERED)
        self.assertIn("model:new_failure", outcome.dropped)

    def test_repair_receives_the_delivered_files(self) -> None:
        reply = "Here is the report.\n\n" + LINK
        messages = verify.repair_messages(
            reply,
            [
                (
                    Constraint(
                        "judge",
                        "answer",
                        "If you could not attach it, say so",
                        1,
                        statement="say whether the attachment failed",
                        condition="you could not attach the file",
                        id="K1",
                    ),
                    Result("K1", False, "Here is the report.", "model"),
                )
            ],
            [("user", "Send the report.")],
            sorted(delivered(reply)),
        )
        self.assertIn(
            '"/api/atlas/artifacts/b7/versions/1/open"', messages[1]["content"]
        )

    def test_repair_losing_a_constraint_that_passed_is_dropped(self) -> None:
        person = (
            "Empieza tu respuesta con «Buenas noticias» y contesta en una frase como "
            "máximo: ¿a qué hora sale el ferry?"
        )
        reply = "Buenas noticias: el ferry sale a las 9. Llega a las 11."
        outcome = run(
            pipeline.enforce(
                [("user", person)],
                reply,
                complete=Gateway(
                    repair={"answer": "El ferry sale a las 9 y llega a las 11."}
                ),
                run_mode="full",
            )
        )
        self.assertEqual(outcome.answer, reply)
        self.assertIn("model:no_gain", outcome.dropped)
        self.assertTrue(outcome.unmet())

    def test_refusals(self) -> None:
        person = ["Bau die Seite und schick den Link."]
        self.assertEqual(pipeline.refusal("Fertig.", "  ", person, "", []), "empty")
        self.assertEqual(
            pipeline.refusal("Fertig: " + LINK, "Fertig.", person, "", []),
            "lost_delivered",
        )
        code = "Run:\n\n```sh\nmake buoys\n```"
        self.assertEqual(
            pipeline.refusal(code, "Run: make buoys", person, "", []),
            "lost_delivered",
        )
        self.assertEqual(
            pipeline.refusal("Fertig: " + LINK, LINK + "\n\nFertig.", person, "", []),
            "",
        )


class Notes(ModelProfile):
    def test_a_verifier_verdict_is_never_said_as_a_gap(self) -> None:
        reply = "The ferry leaves at nine. Bring a coat."
        gateway = Gateway(
            read={
                "constraints": [
                    {
                        "kind": "judge",
                        "scope": "answer",
                        "quote": "End with a friendly closing line",
                        "statement": "a friendly closing line",
                    }
                ]
            },
            verify={
                "results": [{"id": "K1", "met": False, "evidence": "Bring a coat."}]
            },
            repair="not json",
        )
        outcome = run(
            pipeline.enforce(
                [
                    (
                        "user",
                        "When does the ferry leave? End with a friendly closing line.",
                    )
                ],
                reply,
                complete=gateway,
                run_mode="full",
            )
        )
        self.assertEqual([r.passed for r in outcome.results], [False])
        self.assertEqual(outcome.unmet(), [])
        self.assertEqual(outcome.unmet(), [])


class ReliableCalls(ModelProfile):
    """Quality calls keep room for reasoning and enough time to answer."""

    PERSON = (
        "Answer with a friendly closing line and exactly two ferry times, one per line."
    )
    REPLY = "09:00\n11:00\nHave a good crossing."

    def outcome(self, gateway: Gateway) -> pipeline.Outcome:
        return run(
            pipeline.enforce(
                [("user", self.PERSON)],
                self.REPLY,
                complete=gateway,
                reasoning_room=2000,
                run_mode="full",
            )
        )

    def test_calls_use_the_lowest_accepted_reasoning_and_widened_budget(
        self,
    ) -> None:
        gateway = Gateway(
            read={"constraints": []},
            verify={"results": []},
        )
        self.outcome(gateway)
        for _, payload in gateway.payloads:
            self.assertEqual(payload["reasoning_effort"], "none")
            self.assertEqual(payload["reasoning_ceiling"], "low")
            self.assertNotIn("reasoning_disabled", payload)
            self.assertGreaterEqual(
                payload["max_tokens"],
                verify.READ_TOKENS + 2000
                if "FORM and exact CONTENT" in payload["messages"][0]["content"]
                else verify.VERIFY_TOKENS + 2000,
            )

    def test_a_call_that_spends_a_small_budget_reasoning_is_retried_with_room(
        self,
    ) -> None:
        class LengthThenContent(Gateway):
            def __init__(self) -> None:
                super().__init__(
                    read={"constraints": []},
                    verify={"results": []},
                )
                self.profiles: list[str] = []
                self.responses: list[dict[str, Any]] = []

            async def __call__(
                self, payload: dict[str, Any], seconds: float
            ) -> dict[str, Any]:
                self.profiles.append(payload["profile"])
                reply = await super().__call__(payload, seconds)
                if len(self.profiles) == 1:
                    response = {
                        "text": "{",
                        "finish_reason": "length",
                        "completion_tokens": 700,
                    }
                    self.responses.append(response)
                    return response
                self.responses.append(reply)
                return reply

        gateway = LengthThenContent()
        outcome = self.outcome(gateway)
        self.assertEqual(outcome.constraints, [])
        self.assertEqual(outcome.failed_calls, [])
        self.assertEqual(len(gateway.payloads), 2)
        self.assertEqual(gateway.responses[0]["finish_reason"], "length")
        self.assertEqual(gateway.responses[0]["completion_tokens"], 700)
        self.assertEqual(gateway.payloads[1][1]["reasoning_ceiling"], "low")
        self.assertGreaterEqual(
            gateway.payloads[1][1]["max_tokens"],
            verify.READ_TOKENS + 2000,
        )

    def test_a_slow_call_within_the_new_timeout_succeeds(self) -> None:
        class SlowGateway(Gateway):
            async def __call__(
                self, payload: dict[str, Any], seconds: float
            ) -> dict[str, Any]:
                await asyncio.sleep(0.01)
                return await super().__call__(payload, seconds)

        gateway = SlowGateway()
        outcome = self.outcome(gateway)
        self.assertEqual(outcome.failed_calls, [])
        self.assertEqual(outcome.answer, self.REPLY)
        line = json.loads(outcome.log_line())
        self.assertEqual(line["failed_calls"], 0)

    def test_read_and_verify_get_twenty_seconds_before_the_profile_split(
        self,
    ) -> None:
        self.assertEqual((pipeline.READ_SECONDS, pipeline.VERIFY_SECONDS), (20, 20))
        gateway = Gateway(read={"constraints": []}, verify={"results": []})
        outcome = self.outcome(gateway)
        read = next(payload for kind, payload in gateway.payloads if kind == "read")
        self.assertEqual(read["timeout"], 12.0)
        self.assertEqual(outcome.answer, self.REPLY)

    def test_a_rewrite_that_mends_nothing_goes_to_the_next_model(self) -> None:
        person = "Réponds en une phrase : combien de marches a le phare ?"
        reply, mended = "Bonjour ! Le phare a cent marches.", "Le phare a cent marches."
        asked: list[str] = []

        async def gateway(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            if payload["messages"][0]["content"] != verify.REPAIR_SYSTEM:
                return {"text": json.dumps({"constraints": []})}
            asked.append(payload["profile"])
            # The first, fast model gives the reply back as it was.
            answer = reply if len(asked) == 1 else mended
            return {"text": json.dumps({"answer": answer})}

        outcome = run(
            pipeline.enforce(
                [("user", person)],
                reply,
                complete=gateway,
                run_mode="full",
                profile="writer",
            )
        )
        self.assertEqual(len(asked), 2)
        self.assertEqual(asked[-1], "writer")
        self.assertEqual((outcome.answer, outcome.repaired), (mended, "model"))

    def test_the_message_is_read_while_the_answer_is_written(self) -> None:
        person = "Réponds en une phrase : où est le phare ?"
        gateway = Gateway(read={"constraints": []})
        spent: list[Decimal] = []

        async def slow(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            await asyncio.sleep(0.2)
            return {**await gateway(payload, seconds), "cost_eur": "0.0003"}

        async def turn() -> pipeline.Outcome:
            with mock.patch.dict(os.environ, {"ATLAS_ANSWER_CONSTRAINTS": "full"}):
                messages = [("user", person)]
                reading = pipeline.start_reading(messages, complete=slow)
                self.assertIsNotNone(reading)
                await asyncio.sleep(0.3)  # the answer is being written
                return await pipeline.enforce(
                    messages,
                    "Au nord.",
                    complete=slow,
                    run_mode="full",
                    reading=reading,
                    spend=spent.append,
                )

        outcome = run(turn())
        self.assertLess(outcome.seconds, 0.15)
        self.assertEqual([kind for kind, _ in gateway.payloads], ["read"])
        self.assertEqual((outcome.calls, outcome.cost_eur), (1, Decimal("0.0003")))
        self.assertEqual(spent, [Decimal("0.0003")])

    def test_a_reading_that_fails_early_never_blocks_the_answer(self) -> None:
        async def broken(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            raise RuntimeError("provider_error")

        async def turn() -> pipeline.Outcome:
            with mock.patch.dict(os.environ, {"ATLAS_ANSWER_CONSTRAINTS": "full"}):
                messages = [("user", "Réponds en une phrase : où est le phare ?")]
                reading = pipeline.start_reading(messages, complete=broken)
                return await pipeline.enforce(
                    messages, "Au nord.", run_mode="full", reading=reading
                )

        self.assertEqual(run(turn()).answer, "Au nord.")

    def test_a_gap_is_never_written_into_the_reply(self) -> None:
        reply = '{"steps": 100}'
        person = "Réponds en JSON et commence par « Voici »."
        outcome = run(pipeline.enforce([("user", person)], reply, run_mode="code"))
        self.assertTrue(outcome.unmet())
        self.assertEqual(outcome.answer, reply)

    def test_a_reply_already_sent_costs_nothing(self) -> None:
        gateway = Gateway()
        outcome = run(
            pipeline.enforce(
                [("user", "Réponds en une phrase : où est le phare ?")],
                "Au nord. Sur la falaise.",
                complete=gateway,
                run_mode="full",
                streamed=True,
            )
        )
        self.assertEqual((outcome.skipped, outcome.calls), ("already_sent", 0))

    def test_line_written_inside_a_paragraph_is_moved_under_the_link(self) -> None:
        person = "Bau mir die Seite und schreib unter den Link „Geprüft:“ mit Ergebnis."
        reply = "Die Seite zählt Bojen am Steg. Geprüft: nein.\n\n" + LINK
        outcome = run(pipeline.enforce([("user", person)], reply, run_mode="code"))
        self.assertEqual(outcome.repaired, "code")
        self.assertTrue(outcome.answer.rstrip().endswith("Geprüft: nein."))
        self.assertIn(LINK, outcome.answer)
        self.assertEqual(outcome.unmet(), [])


class Turn(unittest.TestCase):
    def test_reply_of_a_stopped_turn_is_left_alone(self) -> None:
        explanation = (
            "The model service refused the request (provider_error, HTTP 429). "
            "Nothing was created; send the message again to retry."
        )
        outcome = run(
            pipeline.enforce(
                [("user", 'Start your reply with "Three routes" and list them.')],
                explanation,
                run_mode="code",
                stopped=True,
            )
        )
        self.assertEqual(outcome.answer, explanation)
        self.assertEqual(outcome.skipped, "stopped_turn")
        self.assertEqual(outcome.calls, 0)

    def test_log_line_has_counts_only(self) -> None:
        outcome = run(
            pipeline.enforce(
                [
                    (
                        "user",
                        "Réponds en une phrase : quand rentre le goéland Zéphyrin ?",
                    )
                ],
                "Sur le toit. Toujours.",
                run_mode="code",
            )
        )
        line = json.loads(outcome.log_line())
        self.assertEqual(line["event"], "answer_constraints")
        self.assertEqual(line["kinds"], {"sentences": 1})
        self.assertEqual((line["failed_certain"], line["undecided"]), (1, 0))
        self.assertIn("repair_dropped", line)
        self.assertNotIn("Zéphyrin", outcome.log_line())
        self.assertNotIn("toit", outcome.log_line())


def _request(person: str) -> Any:
    return SimpleNamespace(
        atlas_ui=False,
        conversation_messages=[SimpleNamespace(role="user", text=person)],
        ui_locale="fr",
        answer_language="fr",
        model="writer",
    )


def _item(reply: str) -> Any:
    return SimpleNamespace(
        reponse=reply, files=[], artifacts=[], images=[], cout_eur=0.0, steps=[]
    )


class Hook(unittest.TestCase):
    PERSON = "Commencez votre réponse par « Trois pistes » et proposez des balades."

    def setUp(self) -> None:
        self._mode = os.environ.get("ATLAS_ANSWER_CONSTRAINTS")
        os.environ["ATLAS_ANSWER_CONSTRAINTS"] = "code"

    def tearDown(self) -> None:
        if self._mode is None:
            os.environ.pop("ATLAS_ANSWER_CONSTRAINTS", None)
        else:
            os.environ["ATLAS_ANSWER_CONSTRAINTS"] = self._mode

    def hook(self, item: Any, plan: Any = None, request: Any = None) -> None:
        from services.orchestrator import chat_pipeline, work_plan

        token = work_plan.current.set(plan)
        try:
            asyncio.run(
                chat_pipeline._answer_constraints(
                    request or _request(self.PERSON), item, None
                )
            )
        finally:
            work_plan.current.reset(token)

    def test_explanation_of_a_stopped_plan_is_not_rewritten(self) -> None:
        from services.orchestrator import work_plan

        plan = work_plan.ChatPlan(language="fr", profile="writer", route="work-file")
        plan.steps = [mock.Mock()]
        plan.finished, plan.success = True, False
        explanation = "Le service de modèle a refusé la demande (HTTP 429)."
        item = _item(explanation)
        self.hook(item, plan)
        self.assertEqual(item.reponse, explanation)
        self.assertEqual(item.steps, [])

    def test_a_chat_reply_is_checked(self) -> None:
        item = _item("Voici des balades le long de la côte.")
        self.hook(item)
        self.assertEqual(item.steps[-1]["unmet"], 1)
        self.assertEqual(item.reponse, "Voici des balades le long de la côte.")

    def test_router_parts_reach_the_answer_constraints_hook(self) -> None:
        from services.orchestrator import request_router

        person = (
            "Give me a short definition of the fictional Lumen Trail, "
            "a bulleted list of three causes, and one sentence on its history."
        )
        request = _request(person)
        os.environ["ATLAS_MODEL_ROUTER"] = "1"
        request.__dict__[request_router.DECISION_KEY] = request_router.Decision(
            kind="answer",
            requested_parts=(
                "a short definition of the fictional Lumen Trail",
                "a bulleted list of three causes",
                "one sentence on its history",
            ),
        )
        item = _item("The Lumen Trail is a quiet coastal path.")
        empty = pipeline.Outcome(item.reponse)
        with mock.patch.object(
            pipeline, "enforce", new=mock.AsyncMock(return_value=empty)
        ) as enforce:
            self.hook(item, request=request)
        self.assertEqual(
            enforce.call_args.kwargs["parts_requested"],
            request.__dict__[request_router.DECISION_KEY].requested_parts,
        )
        os.environ.pop("ATLAS_MODEL_ROUTER", None)

    def test_an_empty_result_never_replaces_the_reply(self) -> None:
        from services.orchestrator import chat_pipeline

        empty = pipeline.Outcome(
            "",
            constraints=[
                Constraint("starts_with", "answer", "q", 1, text="X", id="K1")
            ],
        )
        item = _item("Trois pistes : la dune, le port, le bois.")
        with mock.patch.object(pipeline, "enforce", mock.AsyncMock(return_value=empty)):
            asyncio.run(
                chat_pipeline._answer_constraints(_request(self.PERSON), item, None)
            )
        self.assertEqual(item.reponse, "Trois pistes : la dune, le port, le bois.")


class LayoutParts(unittest.TestCase):
    def test_counts_that_cannot_all_hold_go_to_the_judge(self) -> None:
        from services.orchestrator.expectations import Requirement, layout_part_scoped

        def layout(rid: str, statement: str, count: int, where: str = "") -> Any:
            check = {"part": "layout", "rule": "items", "count": count}
            if where:
                check["where"] = where
            return Requirement(rid, statement, 1, method="code", check=check)

        scoped = layout_part_scoped(
            [
                layout("R1", "three points on each slide", 3, "each"),
                layout("R2", "twelve points in all", 12, "each"),
                layout("R3", "a checklist of four boxes", 4),
                layout("R4", "a second checklist of four boxes", 4),
                layout("R5", "two points on slide 2", 2, "slide:2"),
            ]
        )
        self.assertEqual(scoped, {"R3", "R4"})

    def test_multilingual_unit_and_total_counts_stay_separate(self) -> None:
        from services.orchestrator.expectations import Requirement, layout_part_scoped

        def layout(rid: str, statement: str, count: int, where: str) -> Any:
            return Requirement(
                rid,
                statement,
                1,
                method="code",
                check={
                    "part": "layout",
                    "rule": "items",
                    "count": count,
                    "where": where,
                },
            )

        self.assertEqual(
            layout_part_scoped(
                [
                    layout("R1", "quatre cases par page", 4, "each"),
                    layout("R2", "douze cases au total", 12, "each"),
                ]
            ),
            set(),
        )
        self.assertEqual(
            layout_part_scoped(
                [
                    layout("R3", "vier Punkte pro Folie", 4, "each"),
                    layout("R4", "zwölf Punkte insgesamt", 12, "each"),
                ]
            ),
            set(),
        )
        self.assertEqual(
            layout_part_scoped(
                [
                    layout("R5", "cuatro filas por tabla", 4, "each"),
                    layout("R6", "doce filas en total", 12, "each"),
                ]
            ),
            set(),
        )


class PartsView(unittest.TestCase):
    def test_runs_of_list_items_are_the_parts(self) -> None:
        view = answer_view(
            "Intro.\n\nOption A:\n- a\n- b\n\nOption B:\n1. c\n2. d\n3. e\n\nBye."
        )
        self.assertEqual(checks.list_runs(view), [(2, True), (3, True)])


if __name__ == "__main__":
    unittest.main()


class SecondReading(ModelProfile):
    """A constraint only a model read is acted on and said only when a second
    reading of the message confirms it (staging 2026-12-08: a small owned model
    read the text to rephrase as text the reply had to contain, and the closing
    sentence said the reply did not meet the request)."""

    CASES = (
        (
            "fr",
            "Reformule plus poliment : « Rends-moi le carnet de bord avant jeudi, sinon on sera en retard. »",
            "Pourrais-tu me rendre le carnet de bord avant jeudi ? Cela nous éviterait un retard.",
        ),
        (
            "en",
            "Translate into German: 'The ferry to the island leaves at noon.'",
            "Die Fähre zur Insel fährt mittags ab.",
        ),
        (
            "es",
            "Resume en una frase: «El faro de la isla Brava se apagó dos noches por una avería eléctrica.»",
            "El faro de la isla Brava estuvo apagado dos noches por una avería.",
        ),
    )

    def read_material(self, person: str) -> list[dict[str, Any]]:
        quoted = person.split(":", 1)[1].strip().strip("«»'\" ")
        return [
            {
                "kind": "contains",
                "scope": "answer",
                "quote": quoted[:40],
                "statement": "contains the given text",
                "text": quoted,
            },
        ]

    def test_unconfirmed_material_is_neither_repaired_nor_said(self) -> None:
        for language, person, reply in self.CASES:
            with self.subTest(language=language):
                gateway = Gateway(
                    read={"constraints": self.read_material(person)},
                    confirm={"confirmed": []},
                )
                outcome = run(
                    pipeline.enforce(
                        [("user", person)],
                        reply,
                        complete=gateway,
                        run_mode="full",
                    )
                )
                self.assertEqual(outcome.unmet(), [])
                self.assertEqual(outcome.answer, reply)
                self.assertEqual(len(outcome.unconfirmed), 1)
                self.assertNotIn("repair", [kind for kind, _ in gateway.payloads])
                self.assertIn('"unconfirmed": 1', outcome.log_line())

    def test_a_failed_second_reading_claims_nothing(self) -> None:
        language, person, reply = self.CASES[0]
        gateway = Gateway(
            read={"constraints": self.read_material(person)}, confirm="not json"
        )
        outcome = run(
            pipeline.enforce(
                [("user", person)],
                reply,
                complete=gateway,
                run_mode="full",
            )
        )
        self.assertEqual(outcome.unmet(), [])
        self.assertEqual(outcome.answer, reply)

    def test_a_confirmed_constraint_is_still_said(self) -> None:
        person = 'Write two lines about the harbour and end with "Fair winds".'
        reply = "The harbour wakes early.\nGulls circle the cranes."
        read = [
            {
                "kind": "contains",
                "scope": "answer",
                "quote": 'end with "Fair winds"',
                "statement": "contains Fair winds",
                "text": "Fair winds",
            }
        ]
        gateway = Gateway(read={"constraints": read}, repair={"answer": reply})
        outcome = run(
            pipeline.enforce(
                [("user", person)],
                reply,
                complete=gateway,
                run_mode="full",
            )
        )
        self.assertEqual(outcome.unconfirmed, [])
        self.assertTrue(outcome.unmet())

    def test_the_reading_rule_names_material(self) -> None:
        self.assertIn("is material, never", verify.READ_SYSTEM)


class TypedConfirmation(ModelProfile):
    """A second reading confirms the typed constraint, not merely that the
    person asked about the same words; inverted polarity stays invisible."""

    REQUIRED = (
        ("en", "Write exactly: ready", "ready"),
        ("fr", "Écris exactement : voile", "voile"),
        ("es", "Escribe exactamente: faro", "faro"),
    )
    FORBIDDEN = (
        ("en", "Answer without the word: storm", "The storm is over."),
        ("fr", "Réponds sans le mot « brume »", "La brume est dense."),
        ("es", "Responde sin la palabra «marea»", "La marea sube."),
    )

    def inverted(self, person: str, text: str) -> list[dict[str, Any]]:
        return [
            {
                "kind": "excludes",
                "scope": "answer",
                "quote": person,
                "statement": f"excludes {text}",
                "text": text,
            }
        ]

    def forbidden(self, person: str, text: str) -> list[dict[str, Any]]:
        return [
            {
                "kind": "excludes",
                "scope": "answer",
                "quote": person,
                "statement": f"excludes {text}",
                "text": text,
            }
        ]

    def test_an_inverted_required_text_is_never_said(self) -> None:
        for language, person, reply in self.REQUIRED:
            with self.subTest(language=language):
                gateway = Gateway(
                    read={"constraints": self.inverted(person, reply)},
                    confirm={"confirmed": []},
                )
                outcome = run(
                    pipeline.enforce(
                        [("user", person)],
                        reply,
                        complete=gateway,
                        run_mode="full",
                    )
                )
                self.assertEqual(outcome.unmet(), [])
                self.assertEqual(outcome.answer, reply)
                self.assertEqual(len(outcome.unconfirmed), 1)

    def test_a_confirmed_forbidden_text_is_unmet(self) -> None:
        for language, person, reply in self.FORBIDDEN:
            with self.subTest(language=language):
                text = person.rsplit(None, 1)[1].strip(" .")
                gateway = Gateway(
                    read={"constraints": self.forbidden(person, text)},
                    confirm=lambda sent: {
                        "confirmed": [item["id"] for item in sent["constraints"]]
                    },
                    repair={"answer": reply},
                )
                outcome = run(
                    pipeline.enforce(
                        [("user", person)],
                        reply,
                        complete=gateway,
                        run_mode="full",
                    )
                )
                self.assertEqual(outcome.unconfirmed, [])
                self.assertTrue(outcome.unmet())

    def test_confirmation_receives_the_typed_polarity(self) -> None:
        language, person, reply = self.REQUIRED[0]
        gateway = Gateway(
            read={"constraints": self.inverted(person, reply)},
            confirm={"confirmed": []},
        )
        run(
            pipeline.enforce(
                [("user", person)],
                reply,
                complete=gateway,
                run_mode="full",
            )
        )
        sent = gateway.sent("confirm")["constraints"][0]
        self.assertEqual(sent["kind"], "excludes")
        self.assertEqual(sent["text"], reply)
        self.assertIn("same polarity", verify.CONFIRM_SYSTEM)


class OwnedModelReview(ModelProfile):
    """On owned inference only, the model steps run only when the operator says
    the owned model can review (staging 2026-12-08)."""

    def test_strict_uses_code_unless_the_owned_model_reviews(self) -> None:
        from packages import privacy

        with mock.patch.dict(os.environ, {"ATLAS_ANSWER_CONSTRAINTS": "full"}):
            os.environ.pop("ATLAS_OWNED_MODEL_REVIEW", None)
            self.assertEqual(pipeline.mode(), "full")
            token = privacy.elevate(privacy.STRICT)
            try:
                self.assertEqual(pipeline.mode(), "code")
                gateway = Gateway(
                    read={
                        "constraints": [
                            {
                                "kind": "contains",
                                "scope": "answer",
                                "quote": "the reminder",
                                "statement": "contains it",
                                "text": "Ferry at noon",
                            }
                        ]
                    }
                )
                outcome = run(
                    pipeline.enforce(
                        [("user", "Rephrase: 'Ferry at noon, be on time.'")],
                        "The ferry leaves at noon; please be on time.",
                        complete=gateway,
                    )
                )
                self.assertEqual(gateway.payloads, [])
                self.assertEqual(outcome.unmet(), [])
                with mock.patch.dict(os.environ, {"ATLAS_OWNED_MODEL_REVIEW": "on"}):
                    self.assertEqual(pipeline.mode(), "full")
            finally:
                privacy.reset(token)
