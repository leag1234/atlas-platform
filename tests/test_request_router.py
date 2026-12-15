"""Model routing of plain chat turns (ATLAS_MODEL_ROUTER) and the gates that read it."""

import asyncio
import json
import os
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from services.orchestrator import request_router
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import Reservation, Result, Turn
from services.orchestrator.request_router import DECISION_KEY, Decision

ARTIFACT_LINK = (
    "/api/atlas/artifacts/" + "a" * 32 + "/versions/1/open"
)  # an app delivered earlier


def request(
    text: str, history: list[dict[str, str]] | None = None, **fields: object
) -> ChatRequest:
    return ChatRequest.model_validate(
        {
            "messages": [*(history or []), {"role": "user", "content": text}],
            "ui_locale": "en",
            "lang": "en",
            **fields,
        }
    )


def routed(request_: ChatRequest, **decision: Any) -> ChatRequest:
    request_.__dict__[DECISION_KEY] = Decision.model_validate(decision)
    return request_


def reply(text: str, cost: str = "0.0002") -> dict[str, object]:
    return {"text": text, "calls": [], "cost_eur": cost}


@contextmanager
def router_on() -> Iterator[None]:
    with patch.dict(
        os.environ, {"ATLAS_MODEL_ROUTER": "1", "ATLAS_SECOND_READING": "on"}
    ):
        yield


class ParseTests(unittest.TestCase):
    def test_valid_and_tolerant_outputs(self) -> None:
        self.assertEqual(
            request_router.parse('{"kind": "drawing", "file_format": null}'),
            Decision(kind="drawing"),
        )
        fenced = '```json\n{"kind": "file", "file_format": "Excel"}\n```'
        self.assertEqual(
            request_router.parse(fenced), Decision(kind="file", file_format="xlsx")
        )
        prose = 'Here: {"kind": "APP", "follow_up": true} done'
        self.assertEqual(
            request_router.parse(prose), Decision(kind="app", follow_up=True)
        )
        # A format outside a file request is dropped, an unknown one is unspecified.
        self.assertIsNone(
            request_router.parse('{"kind": "answer", "file_format": "pdf"}').file_format
        )
        self.assertIsNone(
            request_router.parse('{"kind": "file", "file_format": "odt"}').file_format
        )

    def test_image_formats_are_valid_for_drawings(self) -> None:
        for name in ("svg", "png", "jpg", "jpeg", "webp", "gif"):
            with self.subTest(format=name):
                self.assertEqual(
                    request_router.parse(
                        f'{{"kind": "drawing", "file_format": "{name}"}}'
                    ),
                    Decision(kind="drawing", file_format=name),
                )

    def test_the_model_decides_whether_a_delivered_file_changes(self) -> None:
        self.assertTrue(
            request_router.parse(
                '{"kind": "app", "follow_up": true, "changes_delivered": true}'
            ).changes_delivered
        )
        self.assertFalse(
            request_router.parse(
                '{"kind": "file", "follow_up": true, "changes_delivered": false}'
            ).changes_delivered
        )

    def test_a_decision_without_the_field_keeps_the_change(self) -> None:
        # A model that omits the field must not turn a real edit into a chat reply.
        self.assertTrue(
            request_router.parse('{"kind": "app", "follow_up": true}').changes_delivered
        )

    def test_the_model_decides_whether_the_reply_states_facts(self) -> None:
        self.assertTrue(request_router.parse('{"kind": "answer"}').states_facts)
        self.assertFalse(
            request_router.parse(
                '{"kind": "answer", "states_facts": false}'
            ).states_facts
        )
        self.assertIn("states_facts", request_router.SYSTEM)

    def test_research_followups_inherit_the_earlier_question_kind(self) -> None:
        self.assertIn(
            "A message that only makes sense with an earlier question keeps that question's kind",
            request_router.SYSTEM,
        )
        self.assertIn(
            'when that question needed web facts, the kind is "research"',
            request_router.SYSTEM,
        )
        self.assertIn("explain, shorten, translate, rephrase", request_router.SYSTEM)

    def test_requested_parts_are_kept_from_the_persons_message(self) -> None:
        message = (
            "Give me a short definition of the fictional Lumen Trail, "
            "a bulleted list of three causes, and one sentence on its history."
        )
        parts = (
            "a short definition of the fictional Lumen Trail",
            "a bulleted list of three causes",
            "one sentence on its history",
        )
        reply = json.dumps(
            {"kind": "answer", "requested_parts": list(parts)}, ensure_ascii=False
        )
        self.assertEqual(
            request_router.parse(reply, message),
            Decision(kind="answer", requested_parts=parts),
        )
        self.assertIn("Include every part", request_router.SYSTEM)

    def test_requested_parts_fold_case_and_spacing(self) -> None:
        message = "Donne une définition courte, puis trois causes en puces."
        parts = ("une DÉFINITION courte", "trois causes en  puces")
        reply = json.dumps(
            {"kind": "answer", "requested_parts": list(parts)}, ensure_ascii=False
        )
        self.assertEqual(
            request_router.parse(reply, message).requested_parts,
            ("une DÉFINITION courte", "trois causes en  puces"),
        )

    def test_the_model_decides_whether_the_message_provides_text(self) -> None:
        self.assertIsNone(request_router.parse('{"kind": "answer"}').provides_text)
        self.assertTrue(
            request_router.parse(
                '{"kind": "answer", "provides_text": true}'
            ).provides_text
        )
        self.assertFalse(
            request_router.parse(
                '{"kind": "answer", "provides_text": false}'
            ).provides_text
        )
        self.assertIn("provides_text", request_router.SYSTEM)

    def test_a_broken_delivery_complaint_is_a_fix_request(self) -> None:
        cases = (
            "The seed-trader app shows nothing.",
            "L'écran de l'appli reste vide.",
            "Der Button macht nichts.",
            "La página no funciona.",
            "L'app della ricette non funziona.",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertIn("does not work", request_router.SYSTEM)
                self.assertIn("shows nothing", request_router.SYSTEM)
                self.assertIn("ça ne marche pas", request_router.SYSTEM)
                self.assertIn("no funciona", request_router.SYSTEM)
                self.assertIn("non funziona", request_router.SYSTEM)
                self.assertIn("sie funktioniert nicht", request_router.SYSTEM)
                self.assertEqual(
                    request_router.parse(
                        '{"kind": "app", "follow_up": true, "changes_delivered": true}'
                    ),
                    Decision(kind="app", follow_up=True, changes_delivered=True),
                )

    def test_a_no_change_followup_is_answered_in_chat(self) -> None:
        cases = (
            "What does the export button do?",
            "Merci, peux-tu renvoyer le lien ?",
            "Kannst du den Link noch einmal schicken?",
            "¿Puedes repetir cómo se guarda?",
            "Puoi spiegarmi di nuovo questa parte?",
        )
        for text in cases:
            with self.subTest(text=text):
                routed = Decision(kind="app", follow_up=True, changes_delivered=False)
                settled, rule = request_router._settle(text, routed)
                assert settled is not None
                self.assertEqual(settled.kind, "answer")
                self.assertEqual(rule, "no_change")

    def test_a_real_change_followup_still_reaches_the_deliverable(self) -> None:
        cases = (
            "Add a link to the help page, please",
            "Je veux que le titre soit rouge",
            "Der Titel ist zu klein, mach ihn größer",
            "Añade un enlace a la guía",
            "Aggiungi un pulsante per il riepilogo",
        )
        for text in cases:
            with self.subTest(text=text):
                routed = Decision(kind="app", follow_up=True, changes_delivered=True)
                settled, rule = request_router._settle(text, routed)
                assert settled is not None
                self.assertEqual(settled.kind, "app")
                self.assertEqual(rule, "")

    def test_a_format_named_for_later_keeps_the_answer(self) -> None:
        # The model answered in the chat; the named format is for after the
        # choice, so the named_file rule must not turn it into a file now.
        deferred = (
            "Avant de faire la présentation PowerPoint, propose-moi deux plans pour "
            "un atelier sur la reliure, puis attends mon choix avant de créer le fichier.",
            "Before you make the Word document, suggest two outlines and wait for my pick.",
            "Bevor du die Excel-Tabelle erstellst, schlag mir zwei Varianten vor und warte.",
            "Antes de hacer el PDF, propónme dos esquemas y espera a que elija.",
        )
        for text in deferred:
            with self.subTest(text=text):
                settled, rule = request_router._settle(text, Decision(kind="answer"))
                assert settled is not None
                self.assertEqual(settled.kind, "answer")
                self.assertNotEqual(rule, "named_file")
        # A document asked now is still delivered as that file.
        settled, rule = request_router._settle(
            "Écris-moi un court rapport Word d'une page sur les marées.",
            Decision(kind="answer"),
        )
        assert settled is not None
        self.assertEqual((settled.kind, rule), ("file", "named_file"))

    def test_prompt_orders_deliverables_before_later_proposals(self) -> None:
        self.assertIn("The ORDER decides", request_router.SYSTEM)
        self.assertIn(
            "a deliverable asked for NOW keeps its kind", request_router.SYSTEM
        )
        examples = (
            "Bau mir jetzt eine kleine App für meine Pflanzengiesser, "
            "danach schlag mir zwei Varianten vor",
            "make me a tiny recipe file in Markdown now, then ask me what I'd change",
            "hazme un dibujo de un gato astronauta, despues dime dos ideas para mejorarlo",
            "creami subito un disegno di una barca, poi proponimi due varianti",
            "fais-moi une petite appli de minuteur tout de suite, "
            "apres propose deux variantes",
        )
        for example in examples:
            with self.subTest(example=example):
                self.assertIn(example, request_router.SYSTEM)
        self.assertIn(
            '"propose d\'abord deux plans ici, puis attends mon choix" '
            '{"kind": "answer"',
            request_router.SYSTEM,
        )

    def test_invalid_outputs_raise(self) -> None:
        for text in ("", "no json here", '{"kind": "poem"}', '{"format": "pdf"}'):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    request_router.parse(text)

    def test_prompt_carries_turns_as_data_and_marks_deliveries(self) -> None:
        messages = request_router.messages(
            "plus grand",
            [
                {"role": "user", "content": "fais un jeu de dames"},
                {"role": "assistant", "content": "Voici le jeu: " + ARTIFACT_LINK},
            ],
        )
        self.assertEqual(messages[0]["role"], "system")
        data = json.loads(messages[1]["content"])
        self.assertEqual(data["last_message"], "plus grand")
        self.assertIn(
            "[delivered: an interactive app", data["earlier_turns"][1]["text"]
        )

    def test_an_app_delivered_before_the_window_is_named(self) -> None:
        # Staging 2026-11-20: sample links sent for the app four turns after
        # its last version were routed as a new question.
        history = [
            {"role": "user", "content": "fais une boîte à rythme"},
            {"role": "assistant", "content": "Voici: " + ARTIFACT_LINK},
            {"role": "user", "content": "ce sont de vrais sons ?"},
            {"role": "assistant", "content": "Non, ils sont synthétisés."},
            {"role": "user", "content": "trouve de vrais sons"},
            {"role": "assistant", "content": "Donne-moi les liens et je les intègre."},
        ]
        data = json.loads(
            request_router.messages("voici les liens", history)[1]["content"]
        )
        self.assertEqual(
            data["delivered_before"], "an interactive app or drawing in the side panel"
        )
        self.assertEqual(
            list(data), ["earlier_turns", "delivered_before", "last_message"]
        )
        self.assertIn("delivered_before", request_router.SYSTEM)
        # Inside the window the turn itself is marked, and nothing is added.
        recent = json.loads(
            request_router.messages("plus grand", history[:2])[1]["content"]
        )
        self.assertNotIn("delivered_before", recent)

    def test_profile_comes_from_the_routing_table(self) -> None:
        import yaml

        routing = yaml.safe_load(
            Path("services/model-gateway/routing.yaml").read_text()
        )
        self.assertEqual(routing["public_profiles"][request_router.profile()], "fast")
        payload = request_router.payload("hello", [])
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["tools"], [])
        self.assertLessEqual(payload["timeout"], 10)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_reading_clears_costly_follow_up_questions(self) -> None:
        history = [
            {"role": "user", "content": "make a small quiz"},
            {"role": "assistant", "content": "Here it is: " + ARTIFACT_LINK},
            {"role": "user", "content": "thanks"},
            {"role": "assistant", "content": "You are welcome."},
        ]
        cases = (
            ("What changed in the new rules this year?", "file"),
            ("Et pour deux personnes ?", "run"),
            ("Can you explain this picture?", "drawing"),
            ("Que faut-il brancher sur cet appareil ?", "remote"),
        )
        for text, kind in cases:
            with self.subTest(text=text):

                async def gateway(
                    payload: dict[str, Any], seconds: float, kind: str = kind
                ) -> dict[str, object]:
                    if payload["max_tokens"] == 32:
                        return reply('{"confirmed": false}')
                    return reply(
                        f'{{"kind": "{kind}", "follow_up": true, '
                        '"changes_delivered": true}'
                    )

                req = request(text, history)
                with (
                    router_on(),
                    patch("services.orchestrator.request_router._gateway", gateway),
                    self.assertLogs(
                        "services.orchestrator.request_router", "WARNING"
                    ) as router_logs,
                    self.assertLogs(
                        "services.orchestrator.second_reading", "WARNING"
                    ) as reading_logs,
                ):
                    routed = await request_router.route(req)
                assert routed is not None
                self.assertEqual(routed.kind, "answer")
                self.assertIsNone(routed.file_format)
                self.assertIn(
                    f"second_reading kind={kind} outcome=cleared",
                    reading_logs.output[0],
                )
                self.assertIn("second_reading=cleared", router_logs.output[-1])

    async def test_second_reading_confirms_a_real_file_follow_up(self) -> None:
        history = [
            {"role": "user", "content": "summarise the plan"},
            {"role": "assistant", "content": "Here is the summary."},
        ]

        async def gateway(payload: dict[str, Any], seconds: float) -> dict[str, object]:
            if payload["max_tokens"] == 32:
                return reply('{"confirmed": true}')
            return reply(
                '{"kind": "file", "follow_up": true, "changes_delivered": true, '
                '"file_format": "docx"}'
            )

        req = request("now put that in a Word document", history)
        with (
            router_on(),
            patch("services.orchestrator.request_router._gateway", gateway),
            self.assertLogs("services.orchestrator.request_router", "WARNING"),
        ):
            routed = await request_router.route(req)
        assert routed is not None
        self.assertEqual(routed.kind, "file")
        self.assertEqual(routed.file_format, "docx")

    async def test_reading_key_is_the_one_the_prompt_names(self) -> None:
        """The reader parses the key its own instruction asks the model for."""
        from services.orchestrator import second_reading

        seen: list[str] = []

        async def gateway(payload: dict[str, Any], seconds: float) -> dict[str, object]:
            system = payload["messages"][0]["content"]
            seen.append(system)
            key = system.split('{"', 1)[1].split('"', 1)[0]
            return reply(f'{{"{key}": false}}')

        outcome, _, _ = await second_reading.read(
            "Combien de temps ça prend ?", "Voici l'appli.", "q", {}, gateway, 5
        )
        self.assertEqual(outcome, "cleared")
        self.assertEqual(len(seen), 1)

    async def test_a_complaint_about_a_delivered_app_is_kept_as_a_fix(self) -> None:
        history = [
            {"role": "user", "content": "build a small flashcard app"},
            {"role": "assistant", "content": "Here it is: " + ARTIFACT_LINK},
        ]
        questions: list[str] = []

        async def gateway(payload: dict[str, Any], seconds: float) -> dict[str, object]:
            if payload["max_tokens"] == 32:
                questions.append(payload["messages"][1]["content"])
                return reply('{"confirmed": true}')
            return reply(
                '{"kind": "app", "follow_up": true, "changes_delivered": true}'
            )

        for text in ("ça marche pas, l'écran reste blanc", "the buttons do nothing"):
            with self.subTest(text=text):
                req = request(text, history)
                with (
                    router_on(),
                    patch("services.orchestrator.request_router._gateway", gateway),
                    self.assertLogs("services.orchestrator.request_router", "WARNING"),
                ):
                    routed = await request_router.route(req)
                assert routed is not None
                self.assertEqual(routed.kind, "app")
        self.assertTrue(all("does not work counts" in q for q in questions))

    async def test_failed_second_reading_keeps_the_costly_decision(self) -> None:
        history = [
            {"role": "user", "content": "make a small quiz"},
            {"role": "assistant", "content": "Here it is: " + ARTIFACT_LINK},
        ]

        async def gateway(payload: dict[str, Any], seconds: float) -> dict[str, object]:
            if payload["max_tokens"] == 32:
                raise TimeoutError("gateway_timeout")
            return reply(
                '{"kind": "app", "follow_up": true, "changes_delivered": true}'
            )

        req = request("Can you explain how it works?", history)
        with (
            router_on(),
            patch("services.orchestrator.request_router._gateway", gateway),
            self.assertLogs("services.orchestrator.request_router", "WARNING"),
        ):
            routed = await request_router.route(req)
        assert routed is not None
        self.assertEqual(routed.kind, "app")

    async def test_second_reading_skips_rules_and_first_turns(self) -> None:
        cases = (
            (
                request("please manage my workstation"),
                '{"kind": "remote"}',
            ),
            (
                request("Draw me a lighthouse at dusk"),
                '{"kind": "drawing"}',
            ),
        )
        for req, model_reply in cases:
            with self.subTest(text=req.user_text):
                gateway = AsyncMock(return_value=reply(model_reply))
                with (
                    router_on(),
                    patch("services.orchestrator.request_router._gateway", gateway),
                    self.assertLogs(
                        "services.orchestrator.request_router", "WARNING"
                    ) as logs,
                ):
                    routed = await request_router.route(req)
                assert routed is not None
                self.assertIn(routed.kind, {"remote", "drawing"})
                self.assertIn("second_reading=skipped", logs.output[-1])
                self.assertEqual(gateway.await_count, 2)

    async def test_second_reading_off_makes_no_call(self) -> None:
        history = [
            {"role": "user", "content": "make a small quiz"},
            {"role": "assistant", "content": "Here it is: " + ARTIFACT_LINK},
        ]
        gateway = AsyncMock(
            return_value=reply(
                '{"kind": "app", "follow_up": true, "changes_delivered": true}'
            )
        )
        req = request("Can you explain how it works?", history)
        with (
            router_on(),
            patch.dict(os.environ, {"ATLAS_SECOND_READING": "off"}),
            patch("services.orchestrator.request_router._gateway", gateway),
            self.assertLogs("services.orchestrator.request_router", "WARNING") as logs,
        ):
            routed = await request_router.route(req)
        assert routed is not None
        self.assertEqual(routed.kind, "app")
        self.assertIn("second_reading=skipped", logs.output[0])
        self.assertEqual(gateway.await_count, 2)

    async def test_requested_parts_survive_the_router_and_are_logged(self) -> None:
        message = (
            "Give me a short definition of the fictional Lumen Trail, "
            "a bulleted list of three causes, and one sentence on its history."
        )
        parts = (
            "a short definition of the fictional Lumen Trail",
            "a bulleted list of three causes",
            "one sentence on its history",
        )
        gateway = AsyncMock(
            return_value=reply(
                json.dumps(
                    {"kind": "answer", "requested_parts": list(parts)},
                    ensure_ascii=False,
                )
            )
        )
        req = request(message)
        with (
            router_on(),
            patch("services.orchestrator.request_router._gateway", gateway),
            self.assertLogs("services.orchestrator.request_router", "WARNING") as logs,
        ):
            routed = await request_router.route(req)
        assert routed is not None
        self.assertEqual(routed.requested_parts, parts)
        self.assertEqual(
            req.__dict__[request_router.DECISION_KEY].requested_parts, parts
        )
        self.assertIn("parts=3", logs.output[0])

    async def test_second_reading_cost_is_added(self) -> None:
        history = [
            {"role": "user", "content": "make a small quiz"},
            {"role": "assistant", "content": "Here it is: " + ARTIFACT_LINK},
        ]

        async def gateway(payload: dict[str, Any], seconds: float) -> dict[str, object]:
            if payload["max_tokens"] == 32:
                return reply('{"confirmed": true}', cost="0.0001")
            return reply(
                '{"kind": "app", "follow_up": true, "changes_delivered": true}',
                cost="0.0002",
            )

        req = request("Can you explain how it works?", history)
        with (
            router_on(),
            patch("services.orchestrator.request_router._gateway", gateway),
        ):
            await request_router.route(req)
        self.assertEqual(req.__dict__[request_router.COST_KEY], Decimal("0.0003"))

    async def test_flag_off_returns_none_without_a_call(self) -> None:
        gateway = AsyncMock(return_value=reply('{"kind": "drawing"}'))
        with (
            patch.dict(os.environ, {}, clear=False),
            patch("services.orchestrator.request_router._gateway", gateway),
        ):
            os.environ.pop("ATLAS_MODEL_ROUTER", None)
            req = request("Draw me a lighthouse at dusk")
            self.assertIsNone(await request_router.route(req))
        gateway.assert_not_awaited()
        self.assertNotIn(DECISION_KEY, req.__dict__)

    async def test_valid_decision_is_stored_once_and_logged(self) -> None:
        gateway = AsyncMock(
            return_value=reply(
                '{"kind": "drawing", "follow_up": false, "requested_parts": []}'
            )
        )
        req = request("Draw me a lighthouse at dusk")
        with (
            router_on(),
            patch("services.orchestrator.request_router._gateway", gateway),
            self.assertLogs("services.orchestrator.request_router", "INFO") as logs,
        ):
            self.assertEqual(await request_router.route(req), Decision(kind="drawing"))
            self.assertEqual(request_router.decision(req), Decision(kind="drawing"))
            await request_router.route(req)
        # Both router roles are asked at once, and only once per turn.
        self.assertEqual(gateway.await_count, 2)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("request_router kind=drawing", logs.output[0])
        self.assertIn("parts=0", logs.output[0])
        self.assertIn("fallback=none", logs.output[0])
        # Never the user's text.
        self.assertNotIn("sheep", logs.output[0])
        self.assertEqual(req.__dict__[request_router.COST_KEY], Decimal("0.0002"))

    async def test_the_router_path_uses_the_model_change_decision(self) -> None:
        history = [
            {"role": "user", "content": "make a small quiz"},
            {"role": "assistant", "content": "Here it is: " + ARTIFACT_LINK},
        ]
        cases = (
            (
                "Can you send the link again?",
                '{"kind": "app", "follow_up": true, "changes_delivered": false}',
                Decision(kind="answer", follow_up=True, changes_delivered=False),
            ),
            (
                "Add a link back to the start, please",
                '{"kind": "app", "follow_up": true, "changes_delivered": true}',
                Decision(kind="app", follow_up=True, changes_delivered=True),
            ),
        )
        for text, model_reply, expected in cases:
            with self.subTest(text=text):
                gateway = AsyncMock(
                    side_effect=lambda payload, seconds, model_reply=model_reply: reply(
                        "no" if payload["max_tokens"] == 8 else model_reply
                    )
                )
                req = request(text, history)
                with (
                    router_on(),
                    patch("services.orchestrator.request_router._gateway", gateway),
                    self.assertLogs(
                        "services.orchestrator.request_router", "WARNING"
                    ) as logs,
                ):
                    self.assertEqual(await request_router.route(req), expected)
                    self.assertEqual(request_router.decision(req), expected)
                self.assertIn(
                    "source=settle" if expected.kind == "answer" else "source=model",
                    logs.output[0],
                )
                self.assertIn(
                    "rule=no_change" if expected.kind == "answer" else "rule=none",
                    logs.output[0],
                )

    async def test_a_contradiction_keeps_the_change_unless_the_model_says_no(
        self,
    ) -> None:
        history = [
            {"role": "user", "content": "make a small quiz"},
            {"role": "assistant", "content": "Here it is: " + ARTIFACT_LINK},
        ]
        contradictory = (
            '{"kind": "file", "follow_up": true, "changes_delivered": false}'
        )
        cases = (
            ("Remove the third card and send the file again", "Yes.", "file"),
            ("Enlève la dernière page et renvoie le document", "oui", "file"),
            ("Was steht auf der zweiten Seite?", "No", "answer"),
            ("Change the colour of the header", RuntimeError("gateway_down"), "file"),
            ("Quita la tabla del final", "I think so", "file"),
        )
        for text, confirmation, kind in cases:
            with self.subTest(text=text):

                def answer(
                    payload: dict[str, Any],
                    seconds: float,
                    confirmation: object = confirmation,
                ) -> dict[str, object]:
                    if payload["max_tokens"] != 8:
                        return reply(contradictory)
                    if isinstance(confirmation, Exception):
                        raise confirmation
                    return reply(str(confirmation))

                gateway = AsyncMock(side_effect=answer)
                with (
                    router_on(),
                    patch("services.orchestrator.request_router._gateway", gateway),
                    self.assertLogs("services.orchestrator.request_router", "WARNING"),
                ):
                    routed = await request_router.route(request(text, history))
                assert routed is not None
                self.assertEqual(routed.kind, kind)

    async def test_a_consistent_decision_asks_nothing_more(self) -> None:
        history = [
            {"role": "user", "content": "make a small quiz"},
            {"role": "assistant", "content": "Here it is: " + ARTIFACT_LINK},
        ]
        gateway = AsyncMock(
            return_value=reply(
                '{"kind": "app", "follow_up": true, "changes_delivered": true}'
            )
        )
        with (
            router_on(),
            patch("services.orchestrator.request_router._gateway", gateway),
            self.assertLogs("services.orchestrator.request_router", "WARNING"),
        ):
            await request_router.route(request("Make the buttons bigger", history))
        self.assertFalse(
            any(call.args[0]["max_tokens"] == 8 for call in gateway.await_args_list)
        )

    async def test_forgetting_a_machine_goes_to_the_machine_tools(self) -> None:
        from packages.work_intent import manages_machine, work_reason

        asked = [
            "oublie mon ordinateur portable",
            "oubli mon ordi portabl",
            "retir la machine portable stp",
            "suprime mon serveur build",
            "déconnecte mon portable",
            "forget my laptop",
            "please remove my labtop",
            "disconnect my computer",
            "vergiss meinen Laptop",
            "entferne meinen Rechner",
            "olvida mi portátil",
            "desconecta mi ordenador",
            "dimentica il mio portatile",
            "rimuovi il mio computer",
        ]
        others = [
            "j'ai oublié mon portable dans le train",
            "delete the server section of my CV",
            "how do I remove my laptop from iCloud",
            "retire le paragraphe sur les serveurs",
            "oublie ça",
        ]
        for text in asked:
            with self.subTest(text=text):
                self.assertTrue(manages_machine(text))
                self.assertEqual(work_reason(text), "remote")
                # The router's answer is overridden: the chat alone removes nothing.
                req = request(text)
                gateway = AsyncMock(return_value=reply('{"kind": "answer"}'))
                with (
                    router_on(),
                    patch("services.orchestrator.request_router._gateway", gateway),
                ):
                    self.assertEqual(
                        await request_router.route(req), Decision(kind="remote")
                    )
        for text in others:
            with self.subTest(text=text):
                self.assertFalse(manages_machine(text))
        self.assertIn("forgetting", request_router.SYSTEM)

    async def test_a_machine_setup_request_is_remote_by_the_router_contract(
        self,
    ) -> None:
        # The model decides; the contract tells it that asking how to connect one's
        # own machine (or for the command to do it) is "remote", and the router
        # keeps that decision. No word list decides it.
        self.assertIn("asking for setup instructions", request_router.SYSTEM)
        self.assertIn(
            "command to let this assistant run commands", request_router.SYSTEM
        )
        self.assertIn("MCP servers or connectors", request_router.SYSTEM)
        for text in (
            "my workstation at the office should take your commands: what do I install?",
            "mon NAS doit pouvoir exécuter tes commandes, comment je fais ?",
            "please plug https://tools.example.org/mcp into my account so you can use it",
        ):
            with self.subTest(text=text):
                gateway = AsyncMock(return_value=reply('{"kind": "remote"}'))
                with (
                    router_on(),
                    patch("services.orchestrator.request_router._gateway", gateway),
                ):
                    self.assertEqual(
                        await request_router.route(request(text)),
                        Decision(kind="remote"),
                    )

    async def test_invalid_json_falls_back_to_the_local_classifier(self) -> None:
        req = request("Draw me a lighthouse at dusk")
        with (
            router_on(),
            patch(
                "services.orchestrator.request_router._gateway",
                AsyncMock(return_value=reply("drawing, I think")),
            ),
            self.assertLogs("services.orchestrator.request_router", "INFO") as logs,
        ):
            self.assertEqual(await request_router.route(req), Decision(kind="drawing"))
            self.assertEqual(request_router.decision(req), Decision(kind="drawing"))
        self.assertIn("source=local", logs.output[0])
        self.assertIn("fallback=router_invalid_json", logs.output[0])

    async def test_without_the_local_classifier_the_lexical_gates_decide(self) -> None:
        req = request("Draw me a lighthouse at dusk")
        with (
            router_on(),
            patch(
                "services.orchestrator.request_router._gateway",
                AsyncMock(return_value=reply("drawing, I think")),
            ),
            patch(
                "services.orchestrator.router_local.decide",
                side_effect=FileNotFoundError("router_examples.jsonl"),
            ),
            self.assertLogs("services.orchestrator.request_router", "INFO") as logs,
        ):
            self.assertIsNone(await request_router.route(req))
        self.assertIn("source=lexical", logs.output[-1])
        self.assertIsNone(request_router.decision(req))

    async def test_timeout_falls_back_within_the_bound(self) -> None:
        async def slow(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            await asyncio.sleep(5)
            return reply('{"kind": "app"}')

        req = request("Make me a game")
        with (
            router_on(),
            patch.dict(os.environ, {"ATLAS_MODEL_ROUTER_TIMEOUT": "0.5"}),
            patch("services.orchestrator.request_router._gateway", slow),
            self.assertLogs("services.orchestrator.request_router", "INFO") as logs,
        ):
            started = asyncio.get_running_loop().time()
            self.assertEqual(await request_router.route(req), Decision(kind="app"))
            self.assertLess(asyncio.get_running_loop().time() - started, 2)
        self.assertIn("source=local", logs.output[0])
        self.assertIn("fallback=timeout", logs.output[0])

    async def test_gateway_error_and_tool_call_fall_back(self) -> None:
        for gateway in (
            AsyncMock(side_effect=RuntimeError("gateway_unavailable")),
            AsyncMock(return_value={"text": "", "calls": [{"name": "x"}]}),
        ):
            with self.subTest(gateway=gateway):
                with (
                    router_on(),
                    patch("services.orchestrator.request_router._gateway", gateway),
                ):
                    self.assertEqual(
                        await request_router.route(request("hello")),
                        Decision(kind="answer"),
                    )

    async def test_turns_that_keep_their_handling_are_not_routed(self) -> None:
        gateway = AsyncMock(return_value=reply('{"kind": "answer"}'))
        cases = [
            request("### Task:\nSuggest 3 follow-up questions"),
            request(
                "Summarise this",
                documents=[
                    {"filename": "a.pdf", "file_data": "data:application/pdf;base64,AA"}
                ],
            ),
            request(
                "x",
                project_id="123e4567-e89b-12d3-a456-426614174000",
                conversation_id="123e4567-e89b-12d3-a456-426614174001",
            ),
        ]
        skipped = request("hello")
        skipped.__dict__[request_router.SKIP_KEY] = True
        cases.append(skipped)
        with (
            router_on(),
            patch("services.orchestrator.request_router._gateway", gateway),
        ):
            for req in cases:
                self.assertIsNone(await request_router.route(req))
        gateway.assert_not_awaited()

    async def test_questions_about_an_attached_document_are_not_routed(self) -> None:
        # The chat reads attachments itself: whatever the wording, the language
        # or the way the file arrives, no routing call is made, so the turn can
        # never be handed to Work, which does not receive the attachment.
        gateway = AsyncMock(return_value=reply('{"kind": "run"}'))
        document = {
            "filename": "note.pdf",
            "file_data": "data:application/pdf;base64,AA",
        }
        tag = (
            '<attached_files>\n<file type="filesystem" url="f1" '
            'content_type="application/pdf" name="note.pdf"/>\n</attached_files>\n'
        )
        questions = [
            "Résume ce document en 5 points et donne son numéro de référence officiel.",
            "resume moi ca stp",
            "c'est quoi le numero de reference ?",
            "Summarise this file and list the key dates",
            "what does it say about the budget?",
            "Count the pages of the attached PDF with the terminal",
            "Fasse dieses Dokument in fünf Punkten zusammen",
            "Wie lautet das Aktenzeichen?",
            "Resume este archivo en cinco puntos",
            "¿Cuál es el número de referencia oficial?",
            "Riassumi il file allegato",
            "Qual è il numero di riferimento?",
        ]
        cases = []
        for question in questions:
            cases.append(request(question, documents=[document]))
            cases.append(request(tag + question))
            # A later question in a conversation whose first message had the file.
            cases.append(
                request(
                    question,
                    history=[
                        {"role": "user", "content": tag + "Read this"},
                        {"role": "assistant", "content": "It is a note."},
                    ],
                )
            )
        with (
            router_on(),
            patch("services.orchestrator.request_router._gateway", gateway),
        ):
            for req in cases:
                with self.subTest(text=req.user_text):
                    self.assertTrue(req.has_attachments)
                    self.assertFalse(request_router.eligible(req))
                    self.assertIsNone(await request_router.route(req))
                    self.assertIsNone(request_router.decision(req))
                    # A read of 30 000 tokens is not a 120 s chat answer.
                    self.assertEqual(req.timeout_seconds, 300.0)
        gateway.assert_not_awaited()

    async def test_decision_is_ignored_when_the_flag_is_off(self) -> None:
        req = routed(request("Write a poem"), kind="file", file_format="pdf")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ATLAS_MODEL_ROUTER", None)
            self.assertIsNone(request_router.decision(req))
            self.assertEqual(req.timeout_seconds, 120.0)


class SchemaGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.environment = patch.dict(
            os.environ, {"ATLAS_MODEL_ROUTER": "1", "ATLAS_ARTIFACTS": "1"}
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.images = patch(
            "services.orchestrator.image_tool.images_enabled", return_value=False
        )
        self.images.start()
        self.addCleanup(self.images.stop)

    def owned(self, req: ChatRequest) -> ChatRequest:
        req.__dict__["artifact_owner"] = "owner@example.test"
        return req

    async def process(
        self, req: ChatRequest, *, images: bool = False, owner: str = "o@example.test"
    ) -> tuple[AsyncMock, AsyncMock, AsyncMock, Interaction]:
        req.__dict__["daily_user"] = "user@example.test"
        req.__dict__["artifact_owner"] = owner
        item = Interaction()
        run = AsyncMock(
            return_value=Result("Here it is.", "done", cost=Decimal("0.01"))
        )
        with (
            patch(
                "services.orchestrator.chat_pipeline.GatewayModel.connect",
                new=AsyncMock(return_value=self.model()),
            ),
            patch("services.orchestrator.chat_pipeline.run", new=run),
            patch(
                "services.orchestrator.chat_pipeline.images_enabled",
                return_value=images,
            ),
            patch(
                "services.orchestrator.image_tool.images_enabled", return_value=images
            ),
            patch(
                "services.orchestrator.chat_pipeline.process_image", AsyncMock()
            ) as image,
            patch(
                "services.orchestrator.chat_pipeline._process_simple_drawing",
                AsyncMock(),
            ) as inline_svg,
            patch(
                "services.orchestrator.chat_pipeline.process_app_turn", AsyncMock()
            ) as app_turn,
        ):
            self.app_turn = app_turn
            from services.orchestrator.chat_pipeline import _process

            await _process(req, item)
        return run, image, inline_svg, item

    def model(self) -> Mock:
        from services.orchestrator.model import GatewayModel
        from services.orchestrator.tools import declarations

        model = Mock(generation_ms=1.0, provider_retries=0)
        model.input_tokens, model.output_tokens = 10, 5
        model.observations = []
        model.privacy = "standard"
        model.tools = declarations()
        model.available_tools = lambda messages: GatewayModel.available_tools(
            model, messages
        )
        model.prefix = []
        model.sink = None
        model.spent = Decimal(0)
        model.has_attachments = False
        model.estimate = Mock(return_value=Reservation(0, Decimal("0")))
        model.complete = AsyncMock(
            return_value=Turn("Document summary.", (), Reservation(0, Decimal("0")))
        )
        model.produces_files = False
        model.required_file_tool = None
        model.max_tokens = 6000
        model.reasoning_ceiling = None
        return model

    def test_app_gets_the_app_deadline(self) -> None:
        req = self.owned(routed(request("un petit jeu de calcul"), kind="app"))
        self.assertTrue(req.app_turn)
        self.assertEqual(req.timeout_seconds, 300.0)

    def test_drawing_with_images_off_is_an_app_turn(self) -> None:
        req = self.owned(
            routed(request("Je voudrais que tu me dessines un mouton"), kind="drawing")
        )
        self.assertTrue(req.app_turn)
        self.assertEqual(req.timeout_seconds, 300.0)

    def test_drawing_with_images_on_is_not_an_app_turn(self) -> None:
        with patch(
            "services.orchestrator.image_tool.images_enabled", return_value=True
        ):
            req = self.owned(
                routed(request("Draw me a lighthouse at dusk"), kind="drawing")
            )
            self.assertFalse(req.app_turn)
            explicit = self.owned(
                routed(request("Draw me a sheep in SVG"), kind="drawing")
            )
            self.assertTrue(explicit.app_turn)

    async def test_a_drawing_with_a_named_image_file_is_a_picture_turn(self) -> None:
        run, image, inline_svg, item = await self.process(
            routed(
                request("Draw a fox as a second file called fox.svg"),
                kind="drawing",
                file_format="svg",
            )
        )
        run.assert_not_awaited()
        image.assert_not_awaited()
        inline_svg.assert_not_awaited()
        self.assertEqual(item.task_type, "artifact")
        self.app_turn.assert_awaited_once()
        self.assertEqual(self.app_turn.call_args.kwargs["kind"], "drawing")
        self.assertEqual(self.app_turn.call_args.kwargs["intent"], "create")

    async def test_a_raster_drawing_file_is_not_sent_to_work(self) -> None:
        run, image, inline_svg, item = await self.process(
            routed(
                request("Draw a bicycle as a second file called bicycle.png"),
                kind="drawing",
                file_format="png",
            )
        )
        run.assert_not_awaited()
        image.assert_not_awaited()
        inline_svg.assert_not_awaited()
        self.assertEqual(item.task_type, "artifact")
        self.app_turn.assert_awaited_once()

    async def test_a_chart_file_keeps_the_work_gate(self) -> None:
        run, image, inline_svg, item = await self.process(
            routed(
                request("Make a chart of these sales as sales.png"),
                kind="file",
                file_format="png",
            )
        )
        run.assert_awaited_once()
        image.assert_not_awaited()
        inline_svg.assert_not_awaited()
        self.app_turn.assert_not_awaited()

    def test_answer_overrides_the_lexical_app_test(self) -> None:
        # The lexical test reads "make" + "tool" as an app; the model says answer.
        req = self.owned(
            routed(request("make a list of tools for gardening"), kind="answer")
        )
        self.assertFalse(req.app_turn)
        self.assertEqual(req.timeout_seconds, 120.0)

    def test_file_gets_the_file_deadline(self) -> None:
        req = routed(
            request("make me something to track my expenses"),
            kind="file",
            file_format="xlsx",
        )
        self.assertEqual(req.timeout_seconds, 300.0)


class WorkGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_work_kinds_escalate_and_others_stay(self) -> None:
        from services.orchestrator.chat_work import should_escalate

        with (
            router_on(),
            patch.dict(os.environ, {"ATLAS_CHAT_WORK": "1"}),
            patch("services.orchestrator.chat_work.work_gate_open", return_value=True),
        ):
            for kind in ("file", "run", "remote"):
                with self.subTest(kind=kind):
                    self.assertTrue(
                        should_escalate(routed(request("do the thing"), kind=kind))
                    )
            for kind in ("answer", "research", "drawing", "app", "other"):
                with self.subTest(kind=kind):
                    self.assertFalse(
                        should_escalate(
                            routed(request("Tell me about kite festivals"), kind=kind)
                        )
                    )

    async def test_file_reaches_process_work_with_its_format(self) -> None:
        from services.orchestrator.chat_work import escalate_to_work

        req = routed(
            request("j'ai besoin d'un truc pour suivre mes dépenses"),
            kind="file",
            file_format="xlsx",
        )
        req.__dict__["native_chat_id"] = "123e4567-e89b-12d3-a456-426614174010"
        req.__dict__["artifact_owner"] = "user@example.com"
        seen: list[ChatRequest] = []

        async def fake_process_work(
            scoped: ChatRequest, item: Interaction, **kwargs: object
        ) -> None:
            seen.append(scoped)
            item.reponse, item.state = "done", "done"

        identifier = "123e4567-e89b-12d3-a456-42661417400"
        with (
            router_on(),
            patch.dict(os.environ, {"ATLAS_CHAT_WORK": "1"}),
            patch("services.orchestrator.chat_work.work_gate_open", return_value=True),
            patch(
                "services.orchestrator.chat_work._identity",
                new=AsyncMock(
                    return_value={"memberships": [{"org_id": identifier + "0"}]}
                ),
            ),
            patch(
                "services.orchestrator.chat_work._ensure_scratch_project",
                new=AsyncMock(return_value=identifier + "2"),
            ),
            patch(
                "services.orchestrator.chat_work._find_binding",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "services.orchestrator.chat_work._create_conversation",
                new=AsyncMock(return_value=(identifier + "3", 0)),
            ),
            patch(
                "services.orchestrator.chat_work._ensure_work_session",
                new=AsyncMock(return_value=identifier + "4"),
            ),
            patch("services.orchestrator.chat_work._bind_conversation", AsyncMock()),
            patch("services.orchestrator.code_mode.process_work", fake_process_work),
        ):
            self.assertTrue(await escalate_to_work(req, Interaction()))
            # The decision travels with the Work request: .xlsx is the named format.
            self.assertEqual(
                request_router.decision(seen[0]), req.__dict__[DECISION_KEY]
            )
            routed_decision = request_router.decision(seen[0])
            assert routed_decision is not None
            self.assertEqual(routed_decision.office_format, "xlsx")

    async def test_answer_stays_in_the_chat_without_any_call(self) -> None:
        from services.orchestrator.chat_work import escalate_to_work

        req = routed(request("Écris un script Python et lance-le"), kind="answer")
        req.__dict__["native_chat_id"] = "123e4567-e89b-12d3-a456-426614174010"
        req.__dict__["artifact_owner"] = "user@example.com"
        identity = AsyncMock(side_effect=AssertionError("no Work setup"))
        with (
            router_on(),
            patch.dict(os.environ, {"ATLAS_CHAT_WORK": "1"}),
            patch("services.orchestrator.chat_work.work_gate_open", return_value=True),
            patch("services.orchestrator.chat_work._identity", identity),
        ):
            self.assertFalse(await escalate_to_work(req, Interaction()))
        identity.assert_not_awaited()


class PipelineGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.environment = patch.dict(
            os.environ,
            {
                "ATLAS_MODEL_ROUTER": "1",
                "ATLAS_ARTIFACTS": "1",
                "ATLAS_DATA_DIR": self.directory.name,
                "ATLAS_WEB_CACHE": str(Path(self.directory.name) / "web.sqlite"),
                "ATLAS_PRIVACY_MINIMUM": "",
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def model(self) -> Mock:
        from services.orchestrator.model import GatewayModel
        from services.orchestrator.tools import declarations

        model = Mock(generation_ms=1.0, provider_retries=0)
        model.input_tokens, model.output_tokens = 10, 5
        model.observations = []
        model.privacy = "standard"
        model.tools = declarations()
        model.available_tools = lambda messages: GatewayModel.available_tools(
            model, messages
        )
        model.prefix = []
        model.sink = None
        model.spent = Decimal(0)
        model.has_attachments = False
        model.estimate = Mock(return_value=Reservation(0, Decimal("0")))
        model.complete = AsyncMock(
            return_value=Turn("Document summary.", (), Reservation(0, Decimal("0")))
        )
        model.produces_files = False
        model.required_file_tool = None
        model.max_tokens = 6000
        model.reasoning_ceiling = None
        return model

    async def process(
        self, req: ChatRequest, *, images: bool = False, owner: str = "o@example.test"
    ) -> tuple[AsyncMock, AsyncMock, AsyncMock, Interaction]:
        req.__dict__["daily_user"] = "user@example.test"
        req.__dict__["artifact_owner"] = owner
        item = Interaction()
        run = AsyncMock(
            return_value=Result("Here it is.", "done", cost=Decimal("0.01"))
        )
        with (
            patch(
                "services.orchestrator.chat_pipeline.GatewayModel.connect",
                new=AsyncMock(return_value=self.model()),
            ),
            patch("services.orchestrator.chat_pipeline.run", new=run),
            patch(
                "services.orchestrator.chat_pipeline.images_enabled",
                return_value=images,
            ),
            patch(
                "services.orchestrator.image_tool.images_enabled", return_value=images
            ),
            patch(
                "services.orchestrator.chat_pipeline.process_image", AsyncMock()
            ) as image,
            patch(
                "services.orchestrator.chat_pipeline._process_simple_drawing",
                AsyncMock(),
            ) as inline_svg,
            patch(
                "services.orchestrator.chat_pipeline.process_app_turn", AsyncMock()
            ) as app_turn,
        ):
            self.app_turn = app_turn
            from services.orchestrator.chat_pipeline import _process

            await _process(req, item)
        return run, image, inline_svg, item

    async def test_drawing_with_images_off_goes_to_the_svg_app_panel(self) -> None:
        from services.orchestrator.image_tool import unavailable_reply

        for text in (
            "Je voudrais que tu me dessines un hibou. Un hibou perché sur une branche, la nuit.",
            "Dessine-moi un mouton",
            "Could you sketch a lighthouse at dusk?",
        ):
            with self.subTest(text=text):
                run, image, inline_svg, item = await self.process(
                    routed(request(text), kind="drawing")
                )
                run.assert_not_awaited()
                image.assert_not_awaited()
                inline_svg.assert_not_awaited()
                self.assertEqual(item.task_type, "artifact")
                self.app_turn.assert_awaited_once()
                self.assertEqual(self.app_turn.call_args.kwargs["kind"], "drawing")
                self.assertEqual(self.app_turn.call_args.kwargs["intent"], "create")
                self.assertNotEqual(item.reponse, unavailable_reply("fr"))
                self.assertNotEqual(item.reponse, unavailable_reply("en"))

    async def test_drawing_without_the_panel_is_drawn_inline(self) -> None:
        run, image, inline_svg, item = await self.process(
            routed(request("Je voudrais que tu me dessines un mouton"), kind="drawing"),
            owner="",
        )
        inline_svg.assert_awaited_once()
        run.assert_not_awaited()
        image.assert_not_awaited()

    async def test_drawing_with_images_on_generates_an_image(self) -> None:
        run, image, inline_svg, _ = await self.process(
            routed(request("J'aimerais bien un dessin de mouton"), kind="drawing"),
            images=True,
        )
        image.assert_awaited_once()
        run.assert_not_awaited()
        inline_svg.assert_not_awaited()

    async def test_lexical_fallback_is_unchanged(self) -> None:
        from services.orchestrator.image_tool import unavailable_reply

        # No decision (router off or failed): today's lexical routes, both of the
        # failures the router removes included.
        _, image, inline_svg, item = await self.process(
            request("Dessine-moi un mouton", lang="fr")
        )
        self.assertEqual(item.reponse, unavailable_reply("fr"))
        image.assert_not_awaited()
        inline_svg.assert_not_awaited()

    async def test_a_deferred_app_or_picture_stays_a_chat_answer(self) -> None:
        deferred = (
            "Avant de créer l'application, proposez-moi deux plans et attendez mon choix.",
            "Before you make the picture, propose two options and wait for my choice.",
            "Bevor Sie das Programm erstellen, schlagen Sie zwei Pläne vor "
            "und warten Sie auf meine Auswahl.",
            "Antes de crear la imagen, muéstrame dos opciones y espera a que elija.",
            "Prima di creare l'app, proponimi due piani e aspetta la mia scelta.",
        )
        for text in deferred:
            with self.subTest(text=text):
                run, image, inline_svg, item = await self.process(request(text))
                self.assertEqual(run.await_count, 1)
                image.assert_not_awaited()
                inline_svg.assert_not_awaited()
                self.app_turn.assert_not_awaited()
                self.assertNotEqual(item.task_type, "artifact")

    async def test_an_app_or_picture_made_now_still_takes_its_path(self) -> None:
        made_now = (
            "Crée l'application maintenant, puis propose des variantes.",
            "Make the picture now, then propose variants.",
            "Erstelle die App jetzt und schlage dann Varianten vor.",
            "Crea la aplicación ahora y luego propone variantes.",
            "Crea l'app adesso e poi proponi varianti.",
        )
        for text in made_now:
            with self.subTest(text=text):
                run, image, inline_svg, item = await self.process(request(text))
                self.assertGreater(
                    image.await_count
                    + inline_svg.await_count
                    + self.app_turn.await_count,
                    0,
                )
                self.assertEqual(item.task_type, "artifact")
        run, image, inline_svg, item = await self.process(
            request("Je voudrais que tu me dessines un mouton", lang="fr")
        )
        # A plain chat answer (text or ASCII art), not a drawing.
        run.assert_awaited_once()
        self.assertNotEqual(item.task_type, "artifact")
        image.assert_not_awaited()
        inline_svg.assert_not_awaited()

    async def test_app_creates_and_app_follow_up_modifies(self) -> None:
        run, _, _, item = await self.process(
            routed(request("un truc pour s'entraîner aux tables de 7"), kind="app")
        )
        self.assertEqual(item.task_type, "artifact")
        run.assert_not_awaited()
        self.assertEqual(self.app_turn.call_args.kwargs["intent"], "create")
        self.assertEqual(self.app_turn.call_args.kwargs["kind"], "app")
        history = [
            {"role": "user", "content": "un jeu de dames"},
            {"role": "assistant", "content": "Voici le jeu: " + ARTIFACT_LINK},
        ]
        current = Mock(
            artifact={"artifact_id": "a" * 32, "version": 1},
            message={"role": "user", "content": "{}"},
        )
        with patch(
            "services.orchestrator.chat_pipeline.current_artifact_message",
            return_value=current,
        ):
            run, _, _, item = await self.process(
                routed(request("plus grand", history), kind="app", follow_up=True)
            )
        self.assertEqual(item.task_type, "artifact")
        run.assert_not_awaited()
        # The service resolves the artifact to change; the model never names it.
        self.assertEqual(self.app_turn.call_args.kwargs["intent"], "modify")
        self.assertIs(self.app_turn.call_args.kwargs["current"], current)

    async def test_answer_stays_a_chat_answer(self) -> None:
        # A request to create a small calculator is an app for the lexical test.
        run, image, inline_svg, item = await self.process(
            routed(request("Crée une petite calculatrice"), kind="answer")
        )
        run.assert_awaited_once()
        self.assertNotEqual(item.task_type, "artifact")
        self.assertNotIn(
            "create_artifact",
            [tool["function"]["name"] for tool in run.call_args.args[1].tools],
        )

    async def test_routed_research_forces_the_first_search_only_when_eligible(
        self,
    ) -> None:
        from packages import privacy

        req = routed(request("And the year before?"), kind="research")
        run, _, _, _ = await self.process(req)
        self.assertIsNone(run.call_args.kwargs["required_first_tool"])

        with patch.dict(os.environ, {"ATLAS_ROUTED_RESEARCH": "on"}):
            run, _, _, _ = await self.process(
                routed(request("And the year before?"), kind="research")
            )
            self.assertEqual(run.call_args.kwargs["required_first_tool"], "web_search")

            run, _, _, _ = await self.process(
                routed(request("Explain your answer"), kind="answer")
            )
            self.assertIsNone(run.call_args.kwargs["required_first_tool"])

            run, _, _, _ = await self.process(
                routed(request("What is the latest LumenOS version?"), kind="research")
            )
            self.assertIsNone(run.call_args.kwargs["required_first_tool"])

            run, _, _, _ = await self.process(
                routed(
                    request(
                        "And the year before?",
                        history=[
                            {
                                "role": "assistant",
                                "content": "The fictional Lumenville population in 2025 was 12,000.",
                            },
                            {
                                "role": "user",
                                "content": "Continue",
                            },
                        ],
                        continuation=True,
                    ),
                    kind="research",
                )
            )
            self.assertTrue(
                routed(
                    request(
                        "And the year before?",
                        documents=[
                            {
                                "filename": "notes.txt",
                                "file_data": "data:text/plain;base64,RmljdGlvbmFsIG5vdGVzIHdpdGggZW5vdWdoIHJlYWRhYmxlIHRleHQu",
                            }
                        ],
                    ),
                    kind="research",
                ).documents
            )

            self.assertTrue(
                routed(
                    request(
                        "And the year before?",
                        documents=[
                            {
                                "filename": "notes.txt",
                                "file_data": "data:text/plain;base64,RmljdGlvbmFsIG5vdGVzIHdpdGggZW5vdWdoIHJlYWRhYmxlIHRleHQu",
                            }
                        ],
                    ),
                    kind="research",
                ).documents
            )

            token = privacy.elevate(privacy.STRICT)
            try:
                self.assertFalse(privacy.tool_allowed("web_search"))
            finally:
                privacy.reset(token)

    async def test_the_capability_statement_follows_the_offered_tools(self) -> None:
        from packages import privacy

        req = routed(
            request("Please open https://example.test/fictional-report"),
            kind="research",
        )
        run, _, _, _ = await self.process(req)
        offered = {
            function.get("name")
            for tool in run.call_args.args[1].available_tools([])
            if isinstance(function := tool.get("function"), dict)
        }
        self.assertIn("web_search", offered)
        self.assertIn("web_fetch", offered)
        system_text = run.call_args.args[3]
        self.assertIn("read a web page", system_text)
        self.assertIn("search the web", system_text)

        token = privacy.elevate(privacy.STRICT)
        try:
            self.assertEqual(privacy.current(), "strict")
            req = routed(
                request("Please open https://example.test/fictional-report"),
                kind="research",
            )
            run, _, _, _ = await self.process(req)
            self.assertEqual(privacy.current(), "strict")
            offered = {
                function.get("name")
                for tool in run.call_args.args[1].available_tools([])
                if isinstance(function := tool.get("function"), dict)
            }
            self.assertNotIn("web_search", offered)
            self.assertNotIn("web_fetch", offered)
            system_text = run.call_args.args[3]
            self.assertIn("cannot browse or use external sources", system_text)
            self.assertNotIn("read a web page", system_text)
            self.assertNotIn("search the web", system_text)
        finally:
            privacy.reset(token)

    async def test_the_capability_statement_uses_the_harness_model_tools(self) -> None:
        req = routed(
            request("Please open https://example.test/fictional-report"),
            kind="research",
        )
        run, _, _, _ = await self.process(req)
        offered = {
            function.get("name")
            for tool in run.call_args.args[1].available_tools([])
            if isinstance(function := tool.get("function"), dict)
        }
        self.assertIn("web_search", offered)
        self.assertIn("web_fetch", offered)
        self.assertIn("read a web page", run.call_args.args[3])
        self.assertIn("search the web", run.call_args.args[3])

    async def test_file_kind_sets_the_file_flags_and_format(self) -> None:
        run, _, _, _ = await self.process(
            routed(
                request("un tableau pour suivre mes dépenses à télécharger"),
                kind="file",
                file_format="xlsx",
            )
        )
        self.assertEqual(run.call_args.args[4].cost, Decimal("0.30"))
        self.assertTrue(run.call_args.args[4].produces_files)


class CapabilityStatementTests(unittest.TestCase):
    def test_flag_off_keeps_the_existing_text(self) -> None:
        from services.orchestrator.image_tool import guest_capability_instruction

        with patch.dict(os.environ, {"ATLAS_STABLE": "1"}):
            os.environ.pop("ATLAS_MODEL_ROUTER", None)
            self.assertIn("Do not offer any of them", guest_capability_instruction())

    def test_flag_on_states_what_is_delivered_never_a_denial(self) -> None:
        from services.orchestrator.image_tool import guest_capability_instruction

        for work in (True, False):
            with (
                self.subTest(work=work),
                router_on(),
                patch.dict(os.environ, {"ATLAS_STABLE": "1", "ATLAS_CHAT_WORK": "1"}),
                patch(
                    "services.orchestrator.image_tool.images_enabled",
                    return_value=False,
                ),
                patch(
                    "services.orchestrator.chat_work.work_gate_open", return_value=work
                ),
            ):
                text = guest_capability_instruction()
                self.assertIn("drawn as SVG", text)
                self.assertNotIn("Do not offer", text)
                self.assertNotIn("unavailable here", text)
                self.assertEqual("Work mode" in text, work)

    def test_statement_reflects_offered_tools_and_strict_privacy(self) -> None:
        from services.orchestrator.request_router import capability_statement

        standard = capability_statement(
            ["web_fetch", "publish_document", "mcp_call"], "standard"
        )
        self.assertIn("read a web page", standard)
        self.assertIn("connectors", standard)
        self.assertIn("create and deliver real files", standard)
        self.assertNotIn("cannot browse", standard)

        strict = capability_statement(["web_fetch", "publish_document"], "strict")
        self.assertIn("cannot browse or use external sources", strict)
        self.assertIn("create and deliver real files", strict)
        self.assertNotIn("read a web page", strict)
        self.assertNotIn("connectors", strict)

    def test_statement_does_not_claim_an_unoffered_capability(self) -> None:
        from services.orchestrator.request_router import capability_statement

        with patch.dict(os.environ, {"ATLAS_CHAT_WORK": "0"}):
            text = capability_statement([], "standard")
        self.assertNotIn("read a web page", text)
        self.assertNotIn("connectors", text)
        self.assertNotIn("create and deliver real files", text)

    def test_entity_context_lesson_is_present_for_research_tools(self) -> None:
        from services.orchestrator.request_router import capability_statement

        text = capability_statement(["web_search", "web_fetch"], "standard")
        self.assertIn("A name can belong to several entities", text)
        self.assertIn("Results about a namesake are not facts", text)

    def test_entity_context_lesson_can_be_disabled_for_measurement_accounts(
        self,
    ) -> None:
        from services.orchestrator.request_router import capability_statement
        from services.orchestrator import experiments

        with patch.dict(
            os.environ, {"ATLAS_EXPERIMENT_ACCOUNTS": "measure@example.invalid"}
        ):
            experiments.bind("ATLAS_ENTITY_CONTEXT=off", ("measure@example.invalid",))
            try:
                text = capability_statement(["web_search"], "standard")
            finally:
                experiments.reset()
        self.assertIn("read a web page", text)
        self.assertNotIn("A name can belong to several entities", text)

    def test_entity_context_header_is_ignored_for_normal_accounts(self) -> None:
        from services.orchestrator.request_router import capability_statement
        from services.orchestrator import experiments

        with patch.dict(
            os.environ, {"ATLAS_EXPERIMENT_ACCOUNTS": "measure@example.invalid"}
        ):
            experiments.bind("ATLAS_ENTITY_CONTEXT=off", ("person@example.invalid",))
            try:
                text = capability_statement(["web_search"], "standard")
            finally:
                experiments.reset()
        self.assertIn("A name can belong to several entities", text)


class DeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_extend_moves_the_current_deadline(self) -> None:
        from services.orchestrator.deadline import extend, request_deadline

        async with request_deadline(0.2):
            extend(1.0)
            await asyncio.sleep(0.4)


if __name__ == "__main__":
    unittest.main()


class OwnedRouterDeadlineTests(unittest.TestCase):
    """On owned inference only, the routing bound follows the owned server (staging
    2026-12-08: the shared 2 s ran out on every strict request of an owner-hosted server)."""

    def test_strict_uses_the_owned_bound_and_standard_keeps_its_own(self) -> None:
        from packages import privacy
        from services.orchestrator import request_router

        with patch.dict(os.environ, {"ATLAS_MODEL_ROUTER_TIMEOUT": "2"}, clear=False):
            os.environ.pop("ATLAS_OWNED_ROUTER_SECONDS", None)
            self.assertEqual(request_router.timeout(), 2.0)
            token = privacy.elevate(privacy.STRICT)
            try:
                self.assertEqual(request_router.timeout(), 15.0)
                with patch.dict(os.environ, {"ATLAS_OWNED_ROUTER_SECONDS": "8"}):
                    self.assertEqual(request_router.timeout(), 8.0)
                with patch.dict(os.environ, {"ATLAS_OWNED_ROUTER_SECONDS": "90"}):
                    with self.assertRaises(ValueError):
                        request_router.timeout()
            finally:
                privacy.reset(token)


class OwnedServerAnswerEndsRouting(unittest.IsolatedAsyncioTestCase):
    """A named answer of the owned server is never a routing failure (staging
    2026-12-08: the local fallback sent a strict turn to a failing file turn)."""

    async def test_the_owned_answer_is_raised_not_classified(self) -> None:
        from packages.owned_server import UNAVAILABLE, OwnedServerUnavailable
        from services.orchestrator import request_router
        from services.orchestrator.loop import OwnedServerAnswer

        async def refused(payload: object, seconds: float) -> dict[str, object]:
            raise OwnedServerAnswer(
                OwnedServerUnavailable(
                    UNAVAILABLE, retry_after=60, reason="unreachable"
                )
            )

        async def broken(payload: object, seconds: float) -> dict[str, object]:
            raise RuntimeError("provider_error")

        with self.assertRaises(OwnedServerAnswer):
            await request_router._attempt("Rephrase this.", [], "p", 5.0, refused)
        decision, _, reason = await request_router._attempt(
            "Rephrase this.", [], "p", 5.0, broken
        )
        self.assertIsNone(decision)
        self.assertEqual(reason, "error_RuntimeError")


class DocumentWorkTests(unittest.IsolatedAsyncioTestCase):
    """A complete document the person wants to keep is made as a document when
    ATLAS_DOCUMENT_WORK is on (private replay 2026-12-09: reference assistants
    delivered documents about four times longer than the chat answer). Fictional
    requests."""

    async def routed_with(
        self, model_json: str, text: str, switch: str
    ) -> Decision | None:
        async def gateway(payload: dict[str, Any], seconds: float) -> dict[str, object]:
            if payload["max_tokens"] == 32:
                return reply('{"confirmed": true}')
            return reply(model_json)

        history = [
            {"role": "user", "content": "we are preparing the harbour festival"},
            {"role": "assistant", "content": "Glad to help with the festival."},
        ]
        req = request(text, history)
        with (
            router_on(),
            patch.dict(os.environ, {"ATLAS_DOCUMENT_WORK": switch}),
            patch("services.orchestrator.request_router._gateway", gateway),
            self.assertLogs("services.orchestrator.request_router", "WARNING"),
        ):
            return await request_router.route(req)

    async def test_a_wanted_document_becomes_a_markdown_file_when_on(self) -> None:
        for text in (
            "write the volunteer brief for the harbour festival",
            "rédige le compte rendu de la réunion des bénévoles",
            "add the parking section to the brief",
        ):
            with self.subTest(text=text):
                routed = await self.routed_with(
                    '{"kind": "answer", "wants_document": true}', text, "on"
                )
                assert routed is not None
                self.assertEqual(routed.kind, "file")
                self.assertEqual(routed.file_format, "md")

    async def test_off_a_question_and_a_named_format_are_unchanged(self) -> None:
        routed = await self.routed_with(
            '{"kind": "answer", "wants_document": true}', "write the brief", "off"
        )
        assert routed is not None
        self.assertEqual(routed.kind, "answer")
        routed = await self.routed_with(
            '{"kind": "answer", "wants_document": false}',
            "what time does the festival start?",
            "on",
        )
        assert routed is not None
        self.assertEqual(routed.kind, "answer")
        routed = await self.routed_with(
            '{"kind": "file", "file_format": "docx", "wants_document": true}',
            "put the brief in a Word document",
            "on",
        )
        assert routed is not None
        self.assertEqual((routed.kind, routed.file_format), ("file", "docx"))

    def test_the_switch_can_be_set_per_request(self) -> None:
        from services.orchestrator import experiments

        self.assertIn(
            "ATLAS_DOCUMENT_WORK", experiments._parse("ATLAS_DOCUMENT_WORK=on")[0]
        )


class SkillRoutingTests(unittest.IsolatedAsyncioTestCase):
    """The router sees the enabled skills and routes a matching request to the
    path that can follow the skill (Work runs code and publishes files).
    Fictional requests, stubbed router replies."""

    ICON_REQUEST = (
        "Je lance une petite appli fictive de suivi de randonnée appelée "
        "Sentier. Propose-moi des pistes d'icône d'application, montre-les-moi "
        "aux différentes tailles, avec les couleurs."
    )
    SCENE_REQUEST = (
        "Dessine-moi une scène de forêt au lever du soleil, avec un cerf "
        "au bord d'une rivière."
    )

    async def routed_with(
        self, model_json: str, text: str, env: dict[str, str] | None = None
    ) -> tuple[Decision | None, list[dict[str, Any]]]:
        seen: list[dict[str, Any]] = []

        async def gateway(payload: dict[str, Any], seconds: float) -> dict[str, object]:
            if payload["max_tokens"] == 32:
                return reply('{"confirmed": true}')
            seen.append(payload)
            return reply(model_json)

        req = request(text)
        with (
            router_on(),
            patch.dict(os.environ, {"ATLAS_SKILLS_ENABLED": "1", **(env or {})}),
            patch("services.orchestrator.request_router._gateway", gateway),
            self.assertLogs("services.orchestrator.request_router", "WARNING"),
        ):
            routed = await request_router.route(req)
        return routed, seen

    async def test_an_app_icon_exploration_goes_to_work_with_the_skill(self) -> None:
        routed, seen = await self.routed_with(
            '{"kind": "drawing", "skill": "graphic-exploration"}', self.ICON_REQUEST
        )
        assert routed is not None
        self.assertEqual(routed.skill, "graphic-exploration")
        # The Work path: the decision's work property is what escalates the turn.
        self.assertTrue(routed.work)
        # The skill body reaches the turn: the router saw the skill in its prompt.
        system = seen[0]["messages"][0]["content"]
        self.assertIn("graphic-exploration", system)
        self.assertIn("Enabled skills", system)

    async def test_the_skill_is_absent_from_the_router_view_when_off(self) -> None:
        _, seen = await self.routed_with(
            '{"kind": "drawing", "skill": "graphic-exploration"}',
            self.ICON_REQUEST,
            env={"ATLAS_SKILL_GRAPHIC": "off"},
        )
        system = seen[0]["messages"][0]["content"]
        self.assertNotIn("graphic-exploration", system)
        # The model's choice of a hidden skill is dropped, not trusted.
        routed, _ = await self.routed_with(
            '{"kind": "drawing", "skill": "graphic-exploration"}',
            self.ICON_REQUEST,
            env={"ATLAS_SKILL_GRAPHIC": "off"},
        )
        assert routed is not None
        self.assertIsNone(routed.skill)
        self.assertFalse(routed.work)

    async def test_a_scene_illustration_stays_on_the_picture_path(self) -> None:
        routed, seen = await self.routed_with(
            '{"kind": "drawing", "skill": null}', self.SCENE_REQUEST
        )
        assert routed is not None
        self.assertIsNone(routed.skill)
        self.assertEqual(routed.kind, "drawing")
        self.assertFalse(routed.work)
        system = seen[0]["messages"][0]["content"]
        self.assertIn("graphic-exploration", system)

    def test_the_skill_view_lists_name_and_description(self) -> None:
        with patch.dict(os.environ, {"ATLAS_SKILLS_ENABLED": "1"}):
            view = request_router.skill_view()
        names = [skill["name"] for skill in view]
        self.assertIn("graphic-exploration", names)
        graphic = next(s for s in view if s["name"] == "graphic-exploration")
        self.assertIn("app icon", graphic["description"])
        with patch.dict(
            os.environ, {"ATLAS_SKILLS_ENABLED": "1", "ATLAS_SKILL_GRAPHIC": "off"}
        ):
            self.assertNotIn(
                "graphic-exploration", [s["name"] for s in request_router.skill_view()]
            )
        with patch.dict(os.environ, {"ATLAS_SKILLS_ENABLED": "0"}):
            self.assertEqual(request_router.skill_view(), [])

    def test_an_unknown_skill_name_is_dropped(self) -> None:
        with patch.dict(os.environ, {"ATLAS_SKILLS_ENABLED": "1"}):
            decision = request_router.parse(
                '{"kind": "drawing", "skill": "not-a-real-skill"}'
            )
        self.assertIsNone(decision.skill)

    async def test_a_chat_skill_stays_on_the_chat_path(self) -> None:
        routed, seen = await self.routed_with(
            '{"kind": "answer", "skill": "structured-summary"}',
            "Résume ce texte en trois points structurés : le texte fictif.",
        )
        assert routed is not None
        self.assertEqual(routed.skill, "structured-summary")
        # A chat skill needs no sandbox: the turn stays on the chat path.
        self.assertFalse(routed.work)
        system = seen[0]["messages"][0]["content"]
        self.assertIn("structured-summary", system)
        self.assertIn("runs: chat", system)

    def test_the_skill_view_carries_the_runs_field(self) -> None:
        with patch.dict(os.environ, {"ATLAS_SKILLS_ENABLED": "1"}):
            view = {s["name"]: s for s in request_router.skill_view()}
        self.assertEqual(view["graphic-exploration"]["runs"], "work")
        self.assertEqual(view["structured-summary"]["runs"], "chat")
