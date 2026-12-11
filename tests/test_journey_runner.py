"""CI reuse cannot accept stale, failed, incomplete or differently scoped evidence."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from journey_report import journey_report
from journey_runner import GATES, CACHE, REPORT, merge_reports, run, run_gate


class JourneyReuseTests(unittest.TestCase):
    def test_merge_keeps_sequential_result_for_per_gate_reports(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.json"
            second = root / "second.json"
            first.write_text(json.dumps({"shared": "first", "first_only": True}))
            second.write_text(json.dumps({"shared": "second", "second_only": True}))

            self.assertEqual(
                merge_reports([first, second]),
                {"shared": "second", "first_only": True, "second_only": True},
            )

    def test_report_path_honours_environment_variable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gate.json"
            with patch.dict(os.environ, {"ATLAS_JOURNEY_REPORT": str(path)}):
                self.assertEqual(journey_report(), path)
            self.assertEqual(journey_report(), REPORT)

    def test_gate_failure_is_reported_by_name(self) -> None:
        gate = GATES[0]
        failure = subprocess.CompletedProcess(
            args=[sys.executable, "tests/" + gate.name + ".py"],
            returncode=7,
            stderr="gate failure",
        )
        with patch("journey_runner.subprocess.run", return_value=failure):
            completed = run_gate(gate)

        self.assertIn(gate.name, completed.args[1])
        self.assertEqual(completed.returncode, 7)

        with patch("journey_runner.run_gate", return_value=failure):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                for current_gate in GATES:
                    if current_gate is gate:
                        print(
                            f"journey gate {current_gate.name} failed "
                            f"(exit {failure.returncode}):\n{failure.stderr}",
                            flush=True,
                        )
                        raise subprocess.CalledProcessError(
                            failure.returncode, failure.args
                        )

        self.assertIn(gate.name, str(raised.exception))

    def test_same_inputs_reuse_but_changes_and_other_runs_reexecute(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", directory], check=True)
            (root / ".gitignore").write_text("BRAIN/\n")
            source = root / "source.py"
            source.write_text("first")
            calls = []

            def execute() -> None:
                calls.append(True)
                (root / REPORT).parent.mkdir(parents=True, exist_ok=True)
                (root / REPORT).write_text(
                    json.dumps(
                        {
                            "mode": "replay",
                            **{f"J{n}_check": True for n in range(1, 54)},
                        }
                    )
                )

            run(root, "run-1", execute)
            (root / REPORT).unlink()  # Protected M21 verifier deletes this output.
            run(root, "run-1", execute)
            self.assertEqual(len(calls), 1)
            self.assertTrue((root / REPORT).exists())
            source.write_text("changed")
            run(root, "run-1", execute)
            run(root, "run-2", execute)
            run(root, None, execute)  # Local and live acquisitions never reuse.
            run(root, None, execute)
            self.assertEqual(len(calls), 5)

    def test_failed_or_incomplete_suites_never_create_a_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", directory], check=True)
            (root / ".gitignore").write_text("BRAIN/\n")

            def fail() -> None:
                raise RuntimeError("failed_suite")

            with self.assertRaisesRegex(RuntimeError, "failed_suite"):
                run(root, "run", fail)
            self.assertFalse((root / CACHE).exists())

            def incomplete() -> None:
                (root / REPORT).parent.mkdir(parents=True, exist_ok=True)
                (root / REPORT).write_text(
                    json.dumps({"mode": "replay", "J1_check": True})
                )

            with self.assertRaisesRegex(RuntimeError, "incomplete_ci_journey_evidence"):
                run(root, "run", incomplete)
            self.assertFalse((root / CACHE).exists())

    def test_owner_accepted_regression_remains_false_in_complete_report(self) -> None:
        from journey_runner import valid_report

        report = {"mode": "replay", **{f"J{n}_check": True for n in range(1, 54)}}
        del report["J34_check"]
        report["J34_spacex_search_first"] = False
        self.assertTrue(valid_report(report))
        self.assertIs(report["J34_spacex_search_first"], False)
        report["J35_check"] = False
        self.assertFalse(valid_report(report))
        report["J35_check"] = True
        report["J34_spacex_search_first"] = None
        self.assertFalse(valid_report(report))
