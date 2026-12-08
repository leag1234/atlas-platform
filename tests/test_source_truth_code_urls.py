"""The source guard leaves URLs that are part of code intact (staging 2026-11-12:
an SVG logo's xmlns became "[unverified source]" and the copied file broke)."""

import unittest
from unittest.mock import patch

from services.orchestrator.source_truth import without_unretrieved

SVG = (
    "Here is the logo.\n\n```svg\n"
    '<svg width="400" height="400" xmlns="http://www.w3.org/2000/svg">\n'
    '  <circle cx="200" cy="200" r="190" fill="#FDF6E3" />\n'
    "</svg>\n```\n"
)


class CodeUrlTests(unittest.TestCase):
    def test_namespace_in_fenced_svg_is_kept(self) -> None:
        cleaned = without_unretrieved(SVG, set())
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', cleaned)
        self.assertNotIn("unverified source", cleaned)

    def test_endpoint_in_fenced_example_is_kept(self) -> None:
        text = "Try:\n\n```bash\ncurl https://api.example.test/v1/items\n```\n"
        self.assertIn(
            "https://api.example.test/v1/items", without_unretrieved(text, set())
        )

    def test_inline_svg_namespace_outside_fence_is_kept(self) -> None:
        text = 'Paste <svg xmlns="http://www.w3.org/2000/svg"></svg> in the page.'
        self.assertIn("http://www.w3.org/2000/svg", without_unretrieved(text, set()))

    def test_unretrieved_citation_in_prose_is_still_removed(self) -> None:
        with patch.dict("os.environ", {"ATLAS_INVISIBLE_REVIEW": "off"}):
            self.unretrieved_citation_in_prose_is_still_removed()

    def unretrieved_citation_in_prose_is_still_removed(self) -> None:
        text = SVG + "\nSource: https://invented.example/logo-history\n"
        cleaned = without_unretrieved(text, set())
        self.assertNotIn("https://invented.example/logo-history", cleaned)
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', cleaned)

    def test_inline_code_citation_stays_under_the_guard(self) -> None:
        with patch.dict("os.environ", {"ATLAS_INVISIBLE_REVIEW": "off"}):
            self.inline_code_citation_stays_under_the_guard()

    def inline_code_citation_stays_under_the_guard(self) -> None:
        cleaned = without_unretrieved(
            "See `https://invented.example/page` for details.", set()
        )
        self.assertNotIn("https://invented.example/page", cleaned)

    def test_mermaid_behaviour_is_unchanged(self) -> None:
        with patch.dict("os.environ", {"ATLAS_INVISIBLE_REVIEW": "off"}):
            self.mermaid_behaviour_is_unchanged()

    def mermaid_behaviour_is_unchanged(self) -> None:
        text = "```mermaid\nflowchart LR\n  A[https://invented.example/x] --> B\n```\n"
        cleaned = without_unretrieved(text, set())
        self.assertNotIn("https://invented.example/x", cleaned)
        self.assertIn("unverified source", cleaned)


class CanonicalUrlTests(unittest.TestCase):
    def test_a_retrieved_page_cited_with_a_final_slash_is_kept(self) -> None:
        text = "* **Source :** [Python.org](https://www.python.org/downloads/)\n"
        cleaned = without_unretrieved(text, {"https://www.python.org/downloads"})
        self.assertIn("https://www.python.org/downloads/", cleaned)

    def test_spelling_differences_are_the_same_page(self) -> None:
        for cited in (
            "https://python.org/downloads",
            "http://www.python.org/downloads#latest",
            "https://WWW.Python.org/downloads/",
        ):
            with self.subTest(cited=cited):
                self.assertIn(
                    cited,
                    without_unretrieved(
                        "See " + cited + " today.", {"https://www.python.org/downloads"}
                    ),
                )

    def test_another_page_of_the_same_site_is_still_removed(self) -> None:
        with patch.dict("os.environ", {"ATLAS_INVISIBLE_REVIEW": "off"}):
            self.another_page_of_the_same_site_is_still_removed()

    def another_page_of_the_same_site_is_still_removed(self) -> None:
        cleaned = without_unretrieved(
            "See https://www.python.org/downloads/release/python-3152/ today.",
            {"https://www.python.org/downloads"},
        )
        self.assertNotIn("release/python-3152", cleaned)


class InvalidAddressTests(unittest.TestCase):
    def test_addresses_the_parser_refuses_do_not_break_the_answer(self) -> None:
        with patch.dict("os.environ", {"ATLAS_INVISIBLE_REVIEW": "off"}):
            self.addresses_the_parser_refuses_do_not_break_the_answer()

    def addresses_the_parser_refuses_do_not_break_the_answer(self) -> None:
        for cited in (
            "https://[bad/x",
            "https://example.com:abc/x",
            "https://ex[ample.com/a",
        ):
            with self.subTest(cited=cited):
                cleaned = without_unretrieved(
                    "See " + cited + " for details.",
                    {"https://www.python.org/downloads"},
                )
                self.assertNotIn(cited, cleaned)


class BareLabelTests(unittest.TestCase):
    def test_a_source_label_left_empty_is_dropped(self) -> None:
        with patch.dict("os.environ", {"ATLAS_INVISIBLE_REVIEW": "off"}):
            self.a_source_label_left_empty_is_dropped()

    def a_source_label_left_empty_is_dropped(self) -> None:
        # Staging battery 2026-11-12: "**Source officielle :**" stayed empty
        # after its unretrieved link was removed.
        text = (
            "**Python 3.15.2**\n\n"
            "*   **Date de publication :** 25 octobre 2026\n"
            "*   **Source officielle :** [Python](https://www.python.org/downloads/release/x/)\n\n"
            "La branche 3.15 est en correction de bugs.\n"
        )
        cleaned = without_unretrieved(text, {"https://www.python.org/downloads"})
        self.assertNotIn("Source officielle", cleaned)
        self.assertIn("Date de publication", cleaned)
        self.assertIn("La branche 3.15", cleaned)

    def test_a_label_with_children_is_kept(self) -> None:
        text = "- Steps:\n  - first [x](https://invented.example/a)\n  - second\n"
        self.assertIn("Steps:", without_unretrieved(text, set()))


if __name__ == "__main__":
    unittest.main()
