"""Addresses the person is told to open are kept (production 2026-12-22)."""

from __future__ import annotations

import unittest

from services.orchestrator.source_truth import address_to_open, without_unretrieved


class AddressesToOpen(unittest.TestCase):
    def test_local_and_home_page_addresses_in_inline_code_stay(self) -> None:
        for address in (
            "http://10.4.0.20",
            "http://192.168.7.1/admin",
            "https://lanterngear.example",
            "http://printer-hall.example/",
        ):
            with self.subTest(address=address):
                text = f"Ouvre `{address}` dans ton navigateur."
                self.assertEqual(without_unretrieved(text, set()), text)

    def test_a_page_in_inline_code_or_in_prose_is_still_checked(self) -> None:
        for text in (
            "Voir `https://lanterngear.example/specs/nova-2` pour les détails.",
            "Source : https://lanterngear.example/specs/nova-2",
        ):
            with self.subTest(text=text):
                self.assertNotIn(
                    "lanterngear.example/specs", without_unretrieved(text, set())
                )

    def test_address_kinds(self) -> None:
        self.assertTrue(address_to_open("http://172.20.3.4:8080/setup"))
        self.assertTrue(address_to_open("https://lanterngear.example"))
        self.assertFalse(address_to_open("https://lanterngear.example/news?id=3"))
        self.assertFalse(address_to_open("https://8.8.4.4/report"))


if __name__ == "__main__":
    unittest.main()
