from __future__ import annotations

import os
import subprocess
import unittest

from disposable_containers import owner_labels, process_identity, reap_orphans


class DisposableContainersTests(unittest.TestCase):
    def reap(self, listing: str, alive: dict[int, str], failing: str = "") -> list[str]:
        self.removed: list[str] = []

        def docker(arguments: list[str]) -> str:
            if arguments[0] == "ps":
                return listing
            if arguments[-1] == failing:
                raise subprocess.CalledProcessError(1, arguments)
            self.removed.append(arguments[-1])
            return ""

        return reap_orphans(docker, alive.get)

    def test_only_containers_of_dead_processes_are_removed(self) -> None:
        result = self.reap("aaa 10-500\nbbb 11-600\n", {10: "10-500"})
        self.assertEqual(result, ["bbb"])
        self.assertEqual(self.removed, ["bbb"])

    def test_reused_pid_does_not_protect_an_orphan(self) -> None:
        self.assertEqual(self.reap("aaa 10-500\n", {10: "10-900"}), ["aaa"])

    def test_container_without_identity_is_left_alone(self) -> None:
        self.assertEqual(self.reap("aaa \nbbb unknown\n", {}), [])

    def test_concurrent_removal_does_not_stop_the_sweep(self) -> None:
        self.assertEqual(self.reap("aaa 1-5\nbbb 2-6\n", {}, failing="aaa"), ["bbb"])

    @unittest.skipUnless(os.path.exists("/proc/self/stat"), "needs /proc")
    def test_current_process_is_labelled_and_alive(self) -> None:
        identity = process_identity(os.getpid())
        self.assertIsNotNone(identity)
        self.assertIn(f"atlas.test.process={identity}", owner_labels())


if __name__ == "__main__":
    unittest.main()
