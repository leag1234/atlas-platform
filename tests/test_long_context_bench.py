"""Tests for the deterministic long-context benchmark."""

from __future__ import annotations

import unittest

from tools.long_context_bench.checks import all_passed, check_answer
from tools.long_context_bench.generate import (
    estimate_tokens,
    generate_case,
    generate_cases,
)


class LongContextBenchTests(unittest.TestCase):
    def test_generation_is_deterministic(self) -> None:
        first = generate_case("same", 20_000, 20, 7)
        second = generate_case("same", 20_000, 20, 7)
        self.assertEqual(first, second)

    def test_token_size_is_within_ten_percent(self) -> None:
        for target in (20_000, 100_000, 300_000):
            case = generate_case(f"size-{target}", target, 100, 11)
            estimate = sum(
                estimate_tokens(message["content"]) for message in case.messages
            )
            self.assertGreaterEqual(estimate, target * 0.9)
            self.assertLessEqual(estimate, target * 1.1)

    def test_correct_answer_passes_and_wrong_answer_fails(self) -> None:
        case = generate_case("checks", 20_000, 20, 3)
        checker = case.checker
        correct = (
            f"Values: {checker['exact_values'][0]}, {checker['exact_values'][1]}, "
            f"{checker['exact_values'][2]}, {checker['exact_values'][3]}.\n"
            f"Sum: {checker['computed_values'][0]}.\n"
            f"The start record came first.\n"
            f"Updated {checker['document_edit'][0]} to {checker['document_edit'][1]} "
            f"using {checker['language_marker']}.\n{checker['closing_token']}"
        )
        self.assertTrue(all_passed(check_answer(correct, checker)))
        self.assertFalse(all_passed(check_answer("wrong", checker)))

    def test_case_counts_and_bounds(self) -> None:
        cases = generate_cases([20_000, 300_000], 2, 5)
        self.assertEqual(len(cases), 4)
        self.assertEqual(
            [case.target_tokens for case in cases],
            [20_000, 20_000, 300_000, 300_000],
        )


if __name__ == "__main__":
    unittest.main()
