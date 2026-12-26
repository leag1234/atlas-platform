"""What may run is what was declared (ATLAS_DELIVERY_TOOLS_DECLARED, default
on); switched off, a tool of the current group runs even when its declaration
was cut (staging 365)."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from services.orchestrator.work_tool_selection import WorkToolSelection


class GroupToolsAllowed(unittest.TestCase):
    def selection(self) -> WorkToolSelection:
        chosen = WorkToolSelection("spreadsheets")
        # Extras take declaration slots.
        chosen.memory_enabled = True
        chosen.reopen_enabled = True
        chosen.skills_enabled = True
        return chosen

    def test_a_script_tool_of_an_office_group_is_declared_and_may_run(self) -> None:
        chosen = self.selection()
        self.assertIn("write_file", chosen.names)
        self.assertTrue(chosen.allows("write_file"))

    def test_switched_off_a_group_tool_left_out_of_the_declarations_may_run(
        self,
    ) -> None:
        with patch.dict(os.environ, {"ATLAS_DELIVERY_TOOLS_DECLARED": "0"}):
            chosen = self.selection()
            self.assertNotIn("write_file", chosen.names)
            self.assertTrue(chosen.allows("write_file"))

    def test_a_tool_of_another_group_still_needs_the_switch(self) -> None:
        for flag in ("1", "0"):
            with patch.dict(os.environ, {"ATLAS_DELIVERY_TOOLS_DECLARED": flag}):
                chosen = self.selection()
                self.assertFalse(chosen.allows("web_search"))
                self.assertFalse(chosen.allows("remote_run"))


if __name__ == "__main__":
    unittest.main()
