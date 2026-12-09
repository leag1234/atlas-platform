"""A research turn is held for the unsourced check when ATLAS_HOLD_RESEARCH is on (2026-12-09)."""

import os
import unittest
from unittest.mock import patch

from services.orchestrator import chat_pipeline
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.request_router import DECISION_KEY, Decision


def request(kind: str, needs_research: bool = False) -> ChatRequest:
    req = ChatRequest.model_validate(
        {
            "messages": [
                {
                    "role": "user",
                    "content": "What changed at the harbour museum this week?",
                }
            ]
        }
    )
    req.__dict__[DECISION_KEY] = Decision.model_validate(
        {"kind": kind, "needs_research": needs_research}
    )
    return req


class HoldResearchTests(unittest.TestCase):
    def test_on_holds_research_and_research_needing_turns_only(self) -> None:
        with patch.dict(
            os.environ, {"ATLAS_HOLD_RESEARCH": "on", "ATLAS_MODEL_ROUTER": "1"}
        ):
            self.assertTrue(chat_pipeline._routed_research(request("research")))
            self.assertTrue(
                chat_pipeline._routed_research(request("file", needs_research=True))
            )
            self.assertFalse(chat_pipeline._routed_research(request("answer")))

    def test_off_holds_nothing(self) -> None:
        with patch.dict(os.environ, {"ATLAS_HOLD_RESEARCH": "off"}):
            self.assertFalse(chat_pipeline._routed_research(request("research")))

    def test_a_turn_without_a_decision_is_not_held(self) -> None:
        req = ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": "Hello"}]}
        )
        with patch.dict(
            os.environ, {"ATLAS_HOLD_RESEARCH": "on", "ATLAS_MODEL_ROUTER": "1"}
        ):
            self.assertFalse(chat_pipeline._routed_research(req))


if __name__ == "__main__":
    unittest.main()
