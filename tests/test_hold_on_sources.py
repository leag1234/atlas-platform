"""Hold an answer from the first source its turn reads (ATLAS_HOLD_ON_SOURCES, 2026-12-09)."""

import os
import unittest
from unittest.mock import patch

from services.orchestrator import chat_pipeline
from services.orchestrator.grounding import Grounding


class HoldOnSourcesTests(unittest.TestCase):
    def test_the_first_source_text_holds_once(self) -> None:
        calls: list[int] = []

        def hold() -> bool:
            calls.append(1)
            return True

        anchors = Grounding(hold=hold)
        anchors.collect({"error": "unavailable"})
        self.assertFalse(anchors.held)
        anchors.collect({"title": "Harbour museum", "snippet": "Opened a new wing."})
        anchors.collect({"title": "Ferry timetable", "snippet": "Noon departure."})
        self.assertTrue(anchors.held)
        self.assertEqual(len(calls), 1)

    def test_a_turn_already_streaming_is_not_held(self) -> None:
        anchors = Grounding(hold=lambda: False)
        anchors.collect({"snippet": "A page the turn read."})
        self.assertFalse(anchors.held)

    def test_without_a_hold_nothing_changes(self) -> None:
        anchors = Grounding()
        anchors.collect({"snippet": "A page the turn read."})
        self.assertFalse(anchors.held)
        self.assertEqual(len(anchors.evidence), 1)

    def test_the_switch(self) -> None:
        with patch.dict(os.environ, {"ATLAS_HOLD_ON_SOURCES": "on"}):
            self.assertTrue(chat_pipeline._hold_on_sources())
        with patch.dict(os.environ, {"ATLAS_HOLD_ON_SOURCES": "off"}):
            self.assertFalse(chat_pipeline._hold_on_sources())


if __name__ == "__main__":
    unittest.main()
