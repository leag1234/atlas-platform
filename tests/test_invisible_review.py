"""Invisible review keeps findings out of answers (fictional data)."""

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

from services.orchestrator import document_quotes, unsourced_details
from services.orchestrator import travel_claims
from services.orchestrator.code_verification import VerificationStatus, annotate
from services.orchestrator.computation_claims import Verdict, note as computation_note
from services.orchestrator.document_stats import correction
from services.orchestrator.latest_version import note as version_note
from services.orchestrator.shopping_prices import verified_prices
from services.orchestrator.source_truth import without_unretrieved


DOCUMENT_FR = (
    "Rapport fictif de la coopérative de Brumeval\n"
    "Le réservoir de Colline-Sud a une capacité de 4 800 mètres cubes."
)
DOCUMENT_EN = (
    "Fictional Northfield Harbor report\n"
    "The ferry terminal reopened on 12 May 2024 and serves 940 passengers daily."
)


class InvisibleReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["ATLAS_INVISIBLE_REVIEW"] = "on"

    def test_unsourced_revision_is_silent_and_failed_revision_is_unchanged(
        self,
    ) -> None:
        answer = "L'ingénieure du réservoir est Mira Varnol, à Brumeval."
        revised = "L'ingénieure du réservoir n'est pas identifiée dans le rapport."
        with patch.object(
            unsourced_details,
            "_complete",
            AsyncMock(return_value={"text": '{"1": ""}', "cost_eur": "0"}),
        ):
            final, report = asyncio.run(
                unsourced_details.review(
                    answer,
                    [DOCUMENT_FR],
                    [],
                    profile="atlas-test",
                    language="fr",
                    setting="revise",
                    reference=False,
                )
            )
        self.assertEqual(final, answer)
        self.assertEqual(report.revised, "rejected:length")
        self.assertNotIn("source non vérifiée", final)

        with patch.object(
            unsourced_details,
            "_complete",
            AsyncMock(
                return_value={"text": '{"1": "' + revised + '"}', "cost_eur": "0"}
            ),
        ):
            final, report = asyncio.run(
                unsourced_details.review(
                    answer,
                    [DOCUMENT_FR],
                    [],
                    profile="atlas-test",
                    language="fr",
                    setting="revise",
                    reference=False,
                )
            )
        self.assertEqual(final, revised)
        self.assertNotIn("source non vérifiée", final)

    def test_document_quote_not_found_stays_unmarked(self) -> None:
        answer = 'The report says: "the terminal serves 940 passengers daily".'
        sources = document_quotes.Sources()
        sources.add_document(DOCUMENT_EN, "report.txt")
        text, counts = document_quotes.checked(
            sources, answer, "en", "What does the report say?"
        )
        self.assertEqual(text, answer)
        self.assertEqual(counts["not_found"], 1)
        self.assertNotIn("Checked against", text)

    def test_travel_finding_is_removed_without_note(self) -> None:
        turn = travel_claims.Turn(asked=["How do I travel?"])
        turn.activate()
        turn.collect({"title": "", "snippet": "The ferry takes 25 minutes."})
        answer = "The ferry takes 30 minutes and leaves from Pier 4."
        self.assertEqual(turn.check(answer, "en"), "")
        self.assertEqual(turn.metadata()["suppressed"], 1)

    def test_deterministic_checks_keep_true_values_visible(self) -> None:
        status = VerificationStatus(
            status="failed", command="make check", exit_code=1, reason="fictional"
        )
        text, marked = annotate("The code works.", status)
        self.assertTrue(marked)
        self.assertIn("Verification: failed", text)
        self.assertEqual(
            computation_note(Verdict(computation=("12 + 3",), check=()), "fr"), ""
        )
        self.assertEqual(
            correction(
                "The report has 12 pages.",
                {
                    "documents": [{"filename": "report.txt", "pages": 14}],
                    "asked": {"pages": True},
                },
                "fr",
            ),
            "Comptage fait par code sur le texte complet : report.txt : 14 pages.",
        )
        self.assertEqual(
            version_note(
                "Quillmark 4.2 is current.",
                "What is the latest version of Quillmark?",
                {"https://example.org": ["Quillmark 4.3 released"]},
                "en",
            ),
            "Note: a page read for this answer gives a newer version of "
            "Quillmark: 4.3 ([example.org](https://example.org)).",
        )
        self.assertEqual(
            verified_prices(
                "- [Shop](https://shop.example/lamp) — $20",
                {"https://shop.example/lamp": "The lamp costs 19 dollars."},
                "en",
            ),
            "- [Shop](https://shop.example/lamp) — $20",
        )
        self.assertEqual(
            without_unretrieved(
                "See https://example.org/a.", {"https://example.org/b"}
            ),
            "",
        )

    def test_an_unmatched_price_leaves_the_sentence_whole(self) -> None:
        text = "Expect 45–60 € for a quiet model, or under 50 € in France."
        self.assertEqual(verified_prices(text, {}, "fr"), text)

    def test_invisible_review_still_removes_unsupported_content(self) -> None:
        self.assertEqual(
            without_unretrieved(
                "- [Known](https://example.org/page)\n- [Unknown](https://example.org/page-fake)",
                {"https://example.org/page"},
            ),
            "- [Known](https://example.org/page)",
        )
        self.assertNotIn(
            "unverified source",
            without_unretrieved(
                "See https://example.org/a.", {"https://example.org/b"}
            ),
        )
        self.assertEqual(
            verified_prices(
                "- [Shop](https://shop.example/lamp) — $20",
                {"https://shop.example/lamp": "The lamp costs 19 dollars."},
                "en",
            ),
            "- [Shop](https://shop.example/lamp) — $20",
        )
        self.assertNotIn(
            "price not verified",
            verified_prices("- [Shop](https://shop.example/lamp) — $20", {}, "en"),
        )

    def test_off_restores_visible_notes(self) -> None:
        with patch.dict(os.environ, {"ATLAS_INVISIBLE_REVIEW": "off"}):
            status = VerificationStatus(
                status="failed", command="make check", exit_code=1, reason="fictional"
            )
            text, marked = annotate("The code works.", status)
            self.assertTrue(marked)
            self.assertIn("Verification: failed", text)
            self.assertIn(
                "price not verified",
                verified_prices(
                    "The lamp costs $20 at https://shop.example/lamp.",
                    {},
                    "en",
                ),
            )


if __name__ == "__main__":
    unittest.main()
