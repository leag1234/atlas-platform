"""Measurement accounts have their own daily search cap; people keep theirs (2026-12-09)."""

import os
import unittest
from typing import Any, cast
from unittest.mock import patch

from services.orchestrator import search_guard


class MeasurementCapTests(unittest.TestCase):
    def test_the_measurement_flag_follows_the_measurement_accounts(self) -> None:
        env = {
            "ATLAS_EXPERIMENT_ACCOUNTS": "replay-",
            "ATLAS_SEARCH_USER_DAILY": "150",
            "ATLAS_SEARCH_MEASUREMENT_DAILY": "5000",
        }
        with patch.dict(os.environ, env):
            measured = search_guard.scope("replay-1@example.test", "", ())
            person = search_guard.scope("ana@example.test", "", ())
        self.assertTrue(measured.measurement)
        self.assertFalse(person.measurement)

    def test_the_cap_used_for_each(self) -> None:
        seen: list[tuple[str, int]] = []

        class Ledger:
            def reserve_counted_searches(self, checks, lang, refusal) -> None:  # type: ignore[no-untyped-def]
                seen.extend((c[0], c[3]) for c in checks)

        env = {
            "ATLAS_SEARCH_USER_DAILY": "150",
            "ATLAS_SEARCH_MEASUREMENT_DAILY": "5000",
        }
        with patch.dict(os.environ, env):
            search_guard.admit(
                cast(Any, Ledger()),
                search_guard.Scope(user="u1", measurement=True),
                "en",
            )
            search_guard.admit(cast(Any, Ledger()), search_guard.Scope(user="u2"), "en")
        self.assertEqual(seen, [("daily_search", 5000), ("daily_search", 150)])


if __name__ == "__main__":
    unittest.main()
