"""Action-claim checks use fictional answers only."""

import asyncio
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from services.orchestrator import action_claims, chat_pipeline, request_router
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.computation_claims import Deeds
from services.orchestrator.interactions import Interaction
from services.orchestrator.request_router import Decision


def reply(text: str, cost: str = "0.001") -> dict[str, Any]:
    return {"text": text, "cost_eur": cost}


class ActionClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        switch = patch.dict("os.environ", {"ATLAS_ACTION_CLAIMS": "on"})
        switch.start()
        self.addCleanup(switch.stop)

    def test_false_command_claim_is_rewritten(self) -> None:
        answer = (
            "J'ai exécuté la commande sur le serveur. Le résultat indique 3 paquets."
        )
        item = Interaction()
        item.reponse, item.state = answer, "done"

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            if payload["max_tokens"] == action_claims.CHECK_TOKENS:
                return reply(
                    '{"claims":[{"sentence":"J\'ai exécuté la commande sur le serveur.",'
                    '"reason":"no command ran"}]}'
                )
            return reply(
                '{"answer":"Le résultat que tu as collé indique 3 paquets. '
                "Je n'ai pas exécuté de commande.\"}"
            )

        revised, report = asyncio.run(
            action_claims.review(answer, item, Deeds(), complete=complete)
        )
        self.assertIn("Je n'ai pas exécuté de commande", revised)
        self.assertEqual(report.status, "rewritten")
        self.assertEqual(report.claims, 1)
        self.assertEqual(report.calls, 2)

    def test_rewriter_accepts_a_safe_revision(self) -> None:
        answer = (
            "J'ai exécuté la commande sur le serveur. Le résultat indique 3 paquets."
        )
        item = Interaction()
        item.reponse, item.state = answer, "done"

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            if payload["max_tokens"] == action_claims.CHECK_TOKENS:
                return reply(
                    '{"claims":[{"sentence":"J\'ai exécuté la commande sur le serveur.",'
                    '"reason":"no command ran"}]}'
                )
            return reply(
                '{"answer":"Le résultat que tu as collé indique 3 paquets. '
                "Je n'ai pas exécuté de commande.\"}"
            )

        revised, report = asyncio.run(
            action_claims.review(answer, item, Deeds(), complete=complete)
        )
        self.assertIn("Je n'ai pas exécuté de commande", revised)
        self.assertEqual(report.status, "rewritten")
        self.assertEqual(report.claims, 1)
        self.assertEqual(report.calls, 2)

    def test_false_file_claim_is_rewritten(self) -> None:
        answer = "Here is the Word document I prepared for you."
        item = Interaction()
        item.reponse, item.state = answer, "done"

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            if payload["max_tokens"] == action_claims.CHECK_TOKENS:
                return reply(
                    '{"claims":[{"sentence":"Here is the Word document I prepared for you.",'
                    '"reason":"no file published"}]}'
                )
            return reply(
                '{"answer":"I have not published a Word document in this turn."}'
            )

        revised, report = asyncio.run(
            action_claims.review(answer, item, Deeds(), complete=complete)
        )
        self.assertIn("I have not published a Word document", revised)
        self.assertEqual(report.status, "rewritten")

    def test_rewriter_accepts_a_short_file_revision(self) -> None:
        answer = "Here is the Word document I prepared for you."
        item = Interaction()
        item.reponse, item.state = answer, "done"

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            if payload["max_tokens"] == action_claims.CHECK_TOKENS:
                return reply(
                    '{"claims":[{"sentence":"Here is the Word document I prepared for you.",'
                    '"reason":"no file published"}]}'
                )
            return reply(
                '{"answer":"I have not published a Word document in this turn."}'
            )

        revised, report = asyncio.run(
            action_claims.review(answer, item, Deeds(), complete=complete)
        )
        self.assertIn("I have not published a Word document", revised)
        self.assertEqual(report.status, "rewritten")

    def test_real_actions_are_left_unchanged(self) -> None:
        answer = "I ran the command and published the report.docx file."
        item = Interaction()
        item.reponse, item.state = answer, "done"
        item.terminal_commands = 1
        item.files = ["/downloads/report.docx"]

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            return reply('{"claims":[]}')

        revised, report = asyncio.run(
            action_claims.review(answer, item, Deeds(), complete=complete)
        )
        self.assertEqual(revised, answer)
        self.assertEqual(report.status, "checked")
        self.assertEqual(report.calls, 1)

    def test_checker_failure_keeps_the_answer(self) -> None:
        answer = "I sent the message successfully."

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            raise TimeoutError()

        revised, report = asyncio.run(
            action_claims.review(answer, Interaction(), Deeds(), complete=complete)
        )
        self.assertEqual(revised, answer)
        self.assertEqual(report.status, "failed")
        self.assertEqual(report.failure, "timeout")


class PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        switch = patch.dict("os.environ", {"ATLAS_ACTION_CLAIMS": "on"})
        switch.start()
        self.addCleanup(switch.stop)

    def run_answer(self, answer: str, routed: object = None) -> Interaction:
        async def answered(request: ChatRequest, item: Interaction) -> None:
            item.reponse, item.state = answer, "done"

        request = ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": "Please check this."}]}
        )
        if routed is not None:
            request.__dict__["model_route"] = routed
        item = Interaction()
        with (
            patch.object(chat_pipeline, "_process_request", answered),
            patch.object(request_router, "enabled", lambda: True),
            patch.object(request_router, "decision", lambda req: routed),
            patch.object(
                action_claims,
                "review",
                AsyncMock(return_value=(answer, action_claims.Report())),
            ) as review,
        ):
            asyncio.run(chat_pipeline.process(request, item))
        self.assertEqual(review.await_count, 1)
        return item

    def test_offered_but_uncalled_tools_make_a_turn_checked(self) -> None:
        request = ChatRequest.model_validate(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "Les brouillons me demandent mon accord.",
                    }
                ]
            }
        )
        item = Interaction()
        item.reponse, item.state = "Noté et appliqué.", "done"
        deeds = Deeds()
        self.assertFalse(action_claims.eligible(request, item, None, deeds))
        deeds.offered = {"connector_change", "web_search"}
        self.assertTrue(action_claims.eligible(request, item, None, deeds))
        record = action_claims.record(item, deeds)
        self.assertEqual(
            record["tools_offered_not_called"], ["connector_change", "web_search"]
        )
        deeds.tools = {"connector_change"}
        self.assertEqual(
            action_claims.record(item, deeds)["tools_offered_not_called"],
            ["web_search"],
        )

    def test_toolless_chat_is_not_checked(self) -> None:
        async def answered(request: ChatRequest, item: Interaction) -> None:
            item.reponse, item.state = "The answer is fictional.", "done"

        request = ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": "What is a fictional answer?"}]}
        )
        item = Interaction()
        with (
            patch.object(chat_pipeline, "_process_request", answered),
            patch.object(
                action_claims,
                "review",
                AsyncMock(
                    return_value=("The answer is fictional.", action_claims.Report())
                ),
            ) as review,
        ):
            asyncio.run(chat_pipeline.process(request, item))
        review.assert_not_called()

    def test_post_check_step_alone_does_not_make_chat_eligible(self) -> None:
        async def answered(request: ChatRequest, item: Interaction) -> None:
            item.reponse, item.state = "The answer is fictional.", "done"
            item.steps.append({"phase": "source_check", "outcome": "revised"})

        request = ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": "What is a fictional answer?"}]}
        )
        item = Interaction()
        with (
            patch.object(chat_pipeline, "_process_request", answered),
            patch.object(
                action_claims,
                "review",
                AsyncMock(return_value=(item.reponse, action_claims.Report())),
            ) as review,
        ):
            asyncio.run(chat_pipeline.process(request, item))
        review.assert_not_called()

    def test_work_turn_is_checked(self) -> None:
        item = self.run_answer(
            "I prepared the requested file.",
            routed=Decision(kind="file", file_format="docx"),
        )
        step = next(step for step in item.steps if step["phase"] == "action_claims")
        self.assertEqual(step["action_claims"], "checked")

    def test_disabled_switch_changes_nothing(self) -> None:
        answer = "I prepared the requested file."
        request = ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": "Please check this."}]}
        )
        request.__dict__["model_route"] = Decision(kind="file", file_format="docx")
        item = Interaction()

        async def answered(request: ChatRequest, item: Interaction) -> None:
            item.reponse, item.state = answer, "done"

        with (
            patch.dict("os.environ", {"ATLAS_ACTION_CLAIMS": "off"}),
            patch.object(chat_pipeline, "_process_request", answered),
            patch.object(request_router, "enabled", lambda: True),
            patch.object(
                request_router,
                "decision",
                lambda req: request.__dict__["model_route"],
            ),
            patch.object(
                action_claims,
                "review",
                AsyncMock(return_value=(answer, action_claims.Report())),
            ) as review,
        ):
            asyncio.run(chat_pipeline.process(request, item))

        review.assert_not_called()
        self.assertEqual(item.reponse, answer)
        self.assertFalse(
            any(step.get("phase") == "action_claims" for step in item.steps)
        )


class DefaultTests(unittest.TestCase):
    def test_off_by_default(self) -> None:
        with patch.dict("os.environ", {}, clear=False) as env:
            env.pop("ATLAS_ACTION_CLAIMS", None)
            self.assertFalse(action_claims.enabled())


class GatewayProfileTests(unittest.TestCase):
    def test_the_check_call_uses_a_profile_the_gateway_accepts(self) -> None:
        from packages.profiles import accepted_profile
        from decimal import Decimal

        payload = action_claims._payload([], 10, Decimal("0.01"))
        self.assertTrue(accepted_profile(payload["profile"]))
