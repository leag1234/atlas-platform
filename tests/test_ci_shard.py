"""The unit-test parts of the CI cover every module exactly once, deterministically."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import ci_shard  # noqa: E402


class CiShardTests(unittest.TestCase):
    def test_parts_cover_every_module_exactly_once(self) -> None:
        names = ci_shard.modules()
        for parts in (1, 2, 6, 8):
            groups = [ci_shard.part(f"{i}/{parts}") for i in range(1, parts + 1)]
            flat = [name for group in groups for name in group]
            self.assertEqual(sorted(flat), names)
            self.assertEqual(len(flat), len(set(flat)))

    def test_split_balances_and_is_deterministic(self) -> None:
        names = ["a", "b", "c", "d", "e"]
        durations = {"a": 10.0, "b": 9.0, "c": 2.0, "d": 1.0}
        first = ci_shard.split(names, durations, 2)
        self.assertEqual(first, ci_shard.split(names, durations, 2))
        loads = [sum(durations.get(n, 2.0) for n in group) for group in first]
        self.assertLessEqual(max(loads) - min(loads), 10.0)

    def test_an_invalid_part_is_refused(self) -> None:
        with self.assertRaises(SystemExit):
            ci_shard.part("7/6")


if __name__ == "__main__":
    unittest.main()
