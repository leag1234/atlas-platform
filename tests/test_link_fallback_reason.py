import os
import unittest
from unittest.mock import patch

from services.orchestrator.link_requests import (
    REASONS,
    fallback_terms,
    reason,
    unavailable,
)


class LinkFallbackTests(unittest.TestCase):
    def test_without_product_names_the_message_is_not_echoed(self) -> None:
        # Echoing the person's own message back as "search terms" was judged a
        # complete failure (2026-12-07); ATLAS_DEGRADED_ANSWERS=off keeps it.
        question = (
            "Trouve-moi la page officielle du festival de Lorient https://x.example"
        )
        self.assertEqual(fallback_terms(question), "")
        self.assertNotIn("festival", unavailable(fallback_terms(question), "fr"))
        with patch.dict(os.environ, {"ATLAS_DEGRADED_ANSWERS": "off"}):
            terms = fallback_terms(question)
            self.assertEqual(
                terms, "Trouve-moi la page officielle du festival de Lorient"
            )
            self.assertNotIn("requested product", unavailable(terms, "fr"))

    def test_product_names_are_still_extracted(self) -> None:
        self.assertEqual(fallback_terms("Where can I buy a Shure SM7B?"), "Shure SM7B")

    def test_every_cause_is_said_in_every_language(self) -> None:
        for code, texts in REASONS.items():
            self.assertEqual(set(texts), {"fr", "de", "en", "es", "it"}, code)
        self.assertIn("limite", reason("daily_search_limit", "fr"))
        self.assertEqual(
            reason("daily_search_limit", "pt"), REASONS["daily_search_limit"]["en"]
        )
        self.assertEqual(reason("unknown_code", "fr"), "")


if __name__ == "__main__":
    unittest.main()
