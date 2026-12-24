"""A weekday beside a yearless date follows the year the person named (production 355)."""

from __future__ import annotations

import unittest
from datetime import date

from services.orchestrator.relative_dates import named_year, repair

TODAY = date(2026, 12, 23)


class NamedYear(unittest.TestCase):
    def test_one_named_year_is_found_two_are_not(self) -> None:
        self.assertEqual(
            named_year(["Trois jours à Lisbonne du 9 au 11 avril 2027"]), 2027
        )
        self.assertIsNone(named_year(["Compare 2025 and 2027 prices"]))
        self.assertIsNone(named_year(["Trois jours à Lisbonne en avril"]))

    def test_a_far_yearless_date_is_checked_in_the_named_year(self) -> None:
        # 9 April 2027 is a Friday; far from today, so unchecked without the year.
        text = "Jeudi 9 avril : arrivée et quartier de l'Alfama."
        self.assertEqual(repair(text, "fr", TODAY), text)
        self.assertEqual(
            repair(text, "fr", TODAY, year=2027),
            "Vendredi 9 avril : arrivée et quartier de l'Alfama.",
        )

    def test_a_right_weekday_and_an_explicit_year_are_left_alone(self) -> None:
        right = "Friday 9 April: arrival."
        self.assertEqual(repair(right, "en", TODAY, year=2027), right)
        dated = "Thursday 9 April 2026: a past visit."
        self.assertEqual(repair(dated, "en", TODAY, year=2027), dated)


if __name__ == "__main__":
    unittest.main()
