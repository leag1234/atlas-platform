import os
import unittest
from decimal import Decimal
from typing import Literal
from unittest.mock import AsyncMock, Mock, patch

from services.orchestrator.link_requests import fallback_terms, unavailable
from services.orchestrator.capability_strategy import finish
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import (
    Call,
    Limits,
    Query,
    Reservation,
    Turn,
    run,
)
from services.orchestrator.tool_failures import SAME_FAILURE_STOP
from services.orchestrator.visual_copy import copy

Language = Literal["fr", "en"]


class LinkDegradedAnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_link_recovery_answers_without_echoing_the_request(
        self,
    ) -> None:
        question = "Trouve les liens de la page officielle du festival de Brume-l’Étang"
        model = Mock(
            estimate=Mock(return_value=Reservation(100, Decimal("0.001"))),
            complete=AsyncMock(),
        )
        tools = Mock(
            estimate=Mock(return_value=Reservation(0, Decimal(0))),
            execute=AsyncMock(
                return_value={"data": {"results": [], "outcome": "search_unavailable"}}
            ),
        )
        model.complete.side_effect = [
            Turn("Hollow answer without a source."),
            Turn("Hollow answer after the failed recovery."),
            Turn(
                "Le festival de Brume-l’Étang a lieu chaque juillet. "
                "Je n’ai pas pu récupérer de liens vérifiés. "
                "Vous pouvez reformuler la demande ou fournir une source."
            ),
        ]
        result = await run(
            Query(question=question, lang="fr"),
            model,
            tools,
            "",
            Limits(),
        )
        self.assertEqual(result.state, "done")
        # Owner decision 2026-12-08: a failed link search stops with an
        # honest sentence; it never answers from memory and never echoes.
        self.assertNotIn("festival de Brume-l’Étang", result.text)
        self.assertIn("Je n’ai pas pu récupérer de liens vérifiés.", result.text)
        self.assertIn("Vous pouvez reformuler la demande", result.text)
        self.assertNotIn("Termes à rechercher", result.text)

    async def test_off_keeps_the_previous_link_fallback(self) -> None:
        question = "Find links to the official page for the Lorient lantern parade"
        model = Mock(
            estimate=Mock(return_value=Reservation(100, Decimal("0.001"))),
            complete=AsyncMock(return_value=Turn("Hollow answer without a source.")),
        )
        tools = Mock(
            estimate=Mock(return_value=Reservation(0, Decimal(0))),
            execute=AsyncMock(
                return_value={"data": {"results": [], "outcome": "search_unavailable"}}
            ),
        )
        with patch.dict(os.environ, {"ATLAS_DEGRADED_ANSWERS": "off"}):
            result = await run(
                Query(question=question, lang="en"),
                model,
                tools,
                "",
                Limits(model_calls=4),
            )
        self.assertEqual(result.state, "done")
        self.assertIn("I could not retrieve verified links", result.text)
        self.assertIn("Lorient lantern parade", result.text)

    def test_unavailable_does_not_echo_when_on_and_echoes_when_off(self) -> None:
        question = "Where is the fictional Vellmar observatory?"
        on = unavailable(fallback_terms(question), "en")
        self.assertNotIn(question, on)
        self.assertIn("You can rephrase the request", on)
        with patch.dict(os.environ, {"ATLAS_DEGRADED_ANSWERS": "off"}):
            self.assertIn(question, unavailable(fallback_terms(question), "en"))


class VisualDegradedAnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_arguments_do_not_finalize_a_whole_answer(self) -> None:
        for language, question in (
            ("fr", "Trouve des photos web pour le marché de Brume-l’Étang"),
            ("en", "Find online pictures of the Vellmar lantern parade"),
        ):
            with self.subTest(lang=language):
                request = ChatRequest.model_validate(
                    {
                        "messages": [{"role": "user", "content": question}],
                        "lang": language,
                    }
                )
                item = Interaction()
                with patch(
                    "services.orchestrator.chat_pipeline.ChatTools.execute",
                    new=AsyncMock(
                        return_value={
                            "error": "invalid_arguments",
                            "message": "count must be positive",
                        }
                    ),
                ):
                    await finish(
                        request,
                        item,
                        (Call("test", "web_images", '{"query":"example","count":0}'),),
                    )
                self.assertEqual(item.reponse, "")
                self.assertEqual(item.state, "received")

    async def test_off_keeps_the_invalid_arguments_visual_answer(self) -> None:
        request = ChatRequest.model_validate(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "Find online pictures of the Vellmar observatory",
                    }
                ],
                "lang": "en",
            }
        )
        item = Interaction()
        with (
            patch.dict(os.environ, {"ATLAS_DEGRADED_ANSWERS": "off"}),
            patch(
                "services.orchestrator.chat_pipeline.ChatTools.execute",
                new=AsyncMock(
                    return_value={
                        "error": "invalid_arguments",
                        "message": "count must be positive",
                    }
                ),
            ),
        ):
            await finish(
                request,
                item,
                (Call("test", "web_images", '{"query":"example","count":0}'),),
            )
        self.assertEqual(item.reponse, copy("en", "invalid"))


class RepeatedWorkFailureDegradedAnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_failure_answers_from_what_was_found(self) -> None:
        cases: list[tuple[Language, str, str]] = [
            (
                "fr",
                "Prépare un résumé du dossier Brume-l’Étang",
                "Le dossier Brume-l’Étang décrit un phare. "
                "A step kept failing, so the requested file could not be completed.",
            ),
            (
                "en",
                "Summarize the Vellmar observatory case file",
                "The Vellmar observatory file describes a lens. "
                "A step kept failing, so the requested file could not be completed.",
            ),
        ]
        for language, question, expected in cases:
            with self.subTest(lang=language):
                model = Mock(
                    estimate=Mock(return_value=Reservation(100, Decimal("0.001"))),
                    complete=AsyncMock(
                        side_effect=[
                            Turn("", (Call("call-1", "write_file", "{}"),)),
                            Turn(expected),
                        ]
                    ),
                )
                tools = Mock(
                    estimate=Mock(return_value=Reservation(0, Decimal(0))),
                    execute=AsyncMock(
                        return_value={"error": "invalid_arguments", "message": "bad"}
                    ),
                )
                with patch.dict(os.environ, {"ATLAS_PROJECT_MODE": "1"}):
                    result = await run(
                        Query(question=question, lang=language),
                        model,
                        tools,
                        "",
                        Limits(
                            tokens=None,
                            profile="atlas-qwen",
                            code_mode=True,
                            tool_calls=40,
                            cost=Decimal("1"),
                            model_calls=2,
                        ),
                    )
                self.assertEqual(result.state, "done")
                self.assertIn("A step kept failing", result.text)

    async def test_off_keeps_the_stopped_work_result(self) -> None:
        model = Mock(
            estimate=Mock(return_value=Reservation(100, Decimal("0.001"))),
            complete=AsyncMock(
                side_effect=[
                    Turn(
                        "",
                        (
                            Call(
                                f"call-{index}",
                                "write_file",
                                f'{{"attempt":{index}}}',
                            ),
                        ),
                    )
                    for index in range(1, SAME_FAILURE_STOP + 1)
                ]
            ),
        )
        tools = Mock(
            estimate=Mock(return_value=Reservation(0, Decimal("0"))),
            execute=AsyncMock(
                return_value={"error": "invalid_arguments", "message": "bad"}
            ),
        )
        with patch.dict(os.environ, {"ATLAS_DEGRADED_ANSWERS": "off"}):
            with patch.dict(os.environ, {"ATLAS_PROJECT_MODE": "1"}):
                result = await run(
                    Query(
                        question="Summarize the Vellmar observatory case file",
                        lang="en",
                    ),
                    model,
                    tools,
                    "",
                    Limits(
                        tokens=None,
                        profile="atlas-qwen",
                        code_mode=True,
                        tool_calls=40,
                        cost=Decimal("1"),
                        model_calls=6,
                    ),
                )
        self.assertEqual(result.state, "stopped")
        self.assertEqual(result.reason, "repeated_tool_failure")


if __name__ == "__main__":
    unittest.main()
