"""The prepush runner must preserve class and module teardown ordering."""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "tools")


def load_runner() -> str:
    spec = importlib.util.spec_from_file_location(
        "prepush_under_test", "tools/prepush.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return str(module.RUNNER)


class PrepushRunnerTest(unittest.TestCase):
    def test_runs_modules_as_one_suite_and_reports_module_times(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            (root / "tests" / "first.py").write_text(
                "import unittest\n"
                "class FirstTest(unittest.TestCase):\n"
                "    @classmethod\n"
                "    def setUpClass(cls):\n"
                "        print('first setup', flush=True)\n"
                "    @classmethod\n"
                "    def tearDownClass(cls):\n"
                "        print('first teardown', flush=True)\n"
                "    def test_passes(self):\n"
                "        pass\n"
            )
            (root / "tests" / "second.py").write_text(
                "import unittest\n"
                "class SecondTest(unittest.TestCase):\n"
                "    def test_passes(self):\n"
                "        pass\n"
            )
            process = subprocess.run(
                [sys.executable, "-c", load_runner(), "first", "second"],
                cwd=root,
                env={**os.environ, "PYTHONPATH": ""},
                text=True,
                capture_output=True,
                check=False,
            )
        self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
        self.assertIn("first setup\nfirst teardown", process.stdout)
        self.assertIn("##prepush-time first ", process.stdout)
        self.assertIn("##prepush-time second ", process.stdout)
        self.assertLess(
            process.stdout.index("first teardown"),
            process.stdout.index("##prepush-time first "),
        )
        self.assertIn("Ran 2 tests", process.stdout)
        self.assertIn("\nOK\n", process.stdout)
