"""A turn that needs research at a privacy level that forbids web search says so by
code, in the person's language (strict privacy POC, staging 2026-12-08: a small owned
model answered recent events from its own knowledge as if they had been checked).
Fictional questions."""

import unittest
from unittest.mock import AsyncMock, patch

from packages import privacy
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.interactions import Interaction
from services.orchestrator.request_router import Decision

ANSWER = "The lighthouse festival usually takes place in June."


class NoWebNoticeTests(unittest.IsolatedAsyncioTestCase):
    async def run_turn(
        self, level: str, kind: str, locale: str, question: str
    ) -> Interaction:
        from services.orchestrator import chat_pipeline

        async def fake_process(request: ChatRequest, item: Interaction) -> None:
            item.state, item.reponse = "done", ANSWER

        request = ChatRequest.model_validate(
            {"ui_locale": locale, "messages": [{"role": "user", "content": question}]}
        )
        item = Interaction()
        decision = Decision.model_validate(
            {"kind": kind, "needs_research": kind == "research"}
        )
        token = privacy.elevate(level)
        try:
            with (
                patch.object(
                    chat_pipeline, "dispatch_project", AsyncMock(return_value=False)
                ),
                patch(
                    "services.orchestrator.user_memory.prepare",
                    AsyncMock(return_value=False),
                ),
                patch(
                    "services.orchestrator.chat_work.escalate_to_work",
                    AsyncMock(return_value=False),
                ),
                patch(
                    "services.orchestrator.request_router.enabled", return_value=False
                ),
                patch(
                    "services.orchestrator.request_router.decision",
                    return_value=decision,
                ),
                patch.object(chat_pipeline, "_process", fake_process),
            ):
                await chat_pipeline._process_request(request, item)
        finally:
            privacy.reset(token)
        return item

    async def test_a_strict_research_turn_says_web_search_was_not_used(self) -> None:
        from services.orchestrator.chat_pipeline import search_failure_notice

        for locale, question in (
            ("fr", "Quelles nouvelles du festival des phares cette semaine ?"),
            ("en", "Any news from the lighthouse festival this week?"),
        ):
            with self.subTest(locale=locale):
                item = await self.run_turn(privacy.STRICT, "research", locale, question)
                self.assertTrue(item.reponse.startswith(ANSWER))
                self.assertIn(
                    search_failure_notice("privacy_no_web", locale), item.reponse
                )
                self.assertNotIn("privacy_no_web", item.reponse)

    async def test_standard_research_and_strict_non_research_are_unchanged(
        self,
    ) -> None:
        item = await self.run_turn(
            privacy.STANDARD, "research", "en", "Any news from the festival?"
        )
        self.assertEqual(item.reponse, ANSWER)
        item = await self.run_turn(
            privacy.STRICT, "answer", "en", "Rephrase: the ferry leaves at noon."
        )
        self.assertEqual(item.reponse, ANSWER)


if __name__ == "__main__":
    unittest.main()
