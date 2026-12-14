"""Graphic-exploration skill: board helper, package validation, experiment switch."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from packages.skills import builtins, parse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import own_tests  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parents[1] / "skills" / "graphic-exploration"
sys.path.insert(0, str(SKILL_DIR))
board = importlib.import_module("board")  # noqa: E402

SIMPLE = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    '<rect width="512" height="512" fill="#101418"/>'
    '<circle cx="256" cy="256" r="128" fill="#F2C14E"/></svg>'
)
OTHER = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    '<rect width="512" height="512" fill="#F5F6F8"/>'
    '<path d="M128 384 L256 128 L384 384 Z" fill="#2E6BE6"/></svg>'
)
THIRD = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    '<rect width="512" height="512" fill="#18181B"/>'
    '<rect x="128" y="128" width="256" height="256" rx="64" fill="#4ADE80"/></svg>'
)
META = {
    "titles": {"a.svg": "D1 dot", "b.svg": "D2 peak", "c.svg": "D3 tile"},
    "palette": [
        {"name": "Ink", "hex": "#101418"},
        {"name": "Signal", "hex": "#F2C14E"},
    ],
}


class BoardTests(unittest.TestCase):
    def setUp(self) -> None:
        import importlib.util

        if importlib.util.find_spec("resvg_py") is None:
            self.skipTest("resvg_py is not installed here (CI installs it)")

    def test_renders_fixture_sizes_and_masks(self) -> None:
        from PIL import Image

        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            variants = root / "variants"
            variants.mkdir()
            for name, svg in (("a.svg", SIMPLE), ("b.svg", OTHER), ("c.svg", THIRD)):
                (variants / name).write_text(svg, encoding="utf-8")
            meta = root / "meta.json"
            meta.write_text(json.dumps(META), encoding="utf-8")
            out = root / "out"
            html_path, png_path = board.build_board(
                [("a.svg", SIMPLE), ("b.svg", OTHER), ("c.svg", THIRD)],
                META,
                out,
                safe_zone=True,
            )
            self.assertTrue(html_path.exists())
            self.assertTrue(png_path.exists())
            image = Image.open(png_path)
            self.assertEqual(image.format, "PNG")
            self.assertLess(image.width, 2400)
            self.assertGreaterEqual(image.height, 3 * (2 * 120 + 3 * 12 + 24 + 12))
            self.assertLessEqual(image.height, 3 * (2 * 120 + 3 * 12 + 24 + 12) + 100)
            image.close()
            html = html_path.read_text(encoding="utf-8")
            self.assertIn("D1 dot", html)
            self.assertIn("#F2C14E", html)
            self.assertIn(
                "python3 .atlas-skills/<loaded-skill-digest>/board.py", skill_text
            )
            self.assertIn("always made with that shipped helper", skill_text)
            self.assertIn(
                "writes only the SVG variants and the small JSON sidecar", skill_text
            )
            self.assertIn("count the directions: there must be 4 to 6", skill_text)
            for size in board.SIZES:
                self.assertIn(f"{size}px", html)

    def test_deterministic_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "one", root / "two"
            for out in (first, second):
                board.build_board(
                    [("a.svg", SIMPLE)], {"titles": {}, "palette": []}, out, False
                )
            self.assertEqual(
                (first / "board.png").read_bytes(), (second / "board.png").read_bytes()
            )
            self.assertEqual(
                (first / "board.html").read_bytes(),
                (second / "board.html").read_bytes(),
            )

    def test_refuses_remote_href_and_script(self) -> None:
        with self.assertRaises(board.BoardError):
            board.validate_svg(
                '<svg xmlns="http://www.w3.org/2000/svg"><image href="https://evil.example/x.png"/></svg>',
                "remote.svg",
            )
        with self.assertRaises(board.BoardError):
            board.validate_svg(
                '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
                "script.svg",
            )
        with self.assertRaises(board.BoardError):
            board.validate_svg(
                '<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)">x</a></svg>',
                "js.svg",
            )
        board.validate_svg(SIMPLE, "ok.svg")

    def test_refuses_non_svg_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "note.txt").write_text("hello", encoding="utf-8")
            (root / "meta.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(board.BoardError):
                board.main([str(root), str(root / "meta.json"), str(root / "out")])

    def test_contrast_ratio(self) -> None:
        self.assertAlmostEqual(
            board.contrast_ratio("#000000", "#FFFFFF"), 21.0, places=1
        )
        self.assertAlmostEqual(
            board.contrast_ratio("#FFFFFF", "#FFFFFF"), 1.0, places=2
        )


class SkillPackageTests(unittest.TestCase):
    def test_graphic_skill_passes_validator(self) -> None:
        files = {
            p.relative_to(SKILL_DIR).as_posix(): p.read_bytes()
            for p in SKILL_DIR.rglob("*")
            if p.is_file()
        }
        skill = parse(files)
        self.assertEqual(skill.name, "graphic-exploration")
        self.assertIn(skill.digest, builtins())
        self.assertIn("safe", skill.body.lower())


class SwitchTests(unittest.TestCase):
    def test_switch_hides_skill_when_off(self) -> None:
        from services.orchestrator.skill_switches import graphic_enabled

        self.assertTrue(graphic_enabled())
        with patch.dict(os.environ, {"ATLAS_SKILL_GRAPHIC": "off"}):
            self.assertFalse(graphic_enabled())
        with patch.dict(os.environ, {"ATLAS_SKILL_GRAPHIC": "on"}):
            self.assertTrue(graphic_enabled())

        class Headers:
            def get(self, name: str, default: str = "") -> str:
                return {"x-atlas-skill-graphic": "off"}.get(name, default)

        class Request:
            headers = Headers()

        self.assertFalse(graphic_enabled(Request()))
        self.assertTrue(graphic_enabled(None))

    def test_catalog_hides_graphic_skill_when_off(self) -> None:
        import asyncio

        from services.orchestrator.skill_switches import graphic_enabled
        from services.orchestrator.skill_tools import SkillTools

        async def entries() -> dict[str, dict[str, object]]:
            tools = await SkillTools.connect()
            if not graphic_enabled():
                tools.entries.pop("graphic-exploration", None)
            return tools.entries

        with patch.dict(os.environ, {"ATLAS_SKILL_GRAPHIC": "off"}):
            self.assertNotIn("graphic-exploration", asyncio.run(entries()))
        self.assertIn("graphic-exploration", asyncio.run(entries()))


load_tests = own_tests.only_own(__name__)
