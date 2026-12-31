"""A page is opened with the files of its folder: its scripts, styles and data."""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from services.orchestrator import app_render, code_worker, examiner_turn, use_tools
from services.orchestrator.app_render_worker import unpack

PAGE = '<link rel="stylesheet" href="look/a.css"><script src="a.js"></script>'


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root

    async def invoke(
        self, action: str, args: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        return code_worker.perform(self.root, action, args)


class Tools:
    def __init__(self, root: Path) -> None:
        self.workspace = Workspace(root)


class AppFiles(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name, text in {
            "site/index.html": PAGE,
            "site/a.js": "document.title = 'on'",
            "site/look/a.css": "b { color: red }",
            "site/node_modules/x/x.js": "x",
            "site/.git/config": "x",
            "secret.txt": "outside the page's folder",
        }.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def test_the_folder_of_the_page_is_read_and_nothing_else(self) -> None:
        (self.root / "site" / "link.txt").symlink_to(self.root / "secret.txt")
        read = code_worker.read_beside(self.root, "site/index.html")
        self.assertEqual(set(read["files"]), {"index.html", "a.js", "look/a.css"})
        self.assertEqual(read["left_out"], 0)

    def test_past_the_limit_the_nearest_files_are_kept_and_the_rest_counted(
        self,
    ) -> None:
        with patch.object(code_worker, "BESIDE_FILES", 2):
            read = code_worker.read_beside(self.root, "site/index.html")
        self.assertEqual(set(read["files"]), {"index.html", "a.js"})
        self.assertEqual(read["left_out"], 1)

    def test_the_browser_receives_the_page_then_its_files(self) -> None:
        sent: dict[str, Any] = {}

        async def run(
            document: bytes, seconds: float, config: Any = None, limit: float = 0
        ) -> tuple[list[str], dict[str, Any]]:
            sent.update(document=document, config=config)
            return ["launched", "loaded"], {"loaded": True}

        with (
            patch.object(app_render, "_run", run),
            patch.dict("os.environ", {"ATLAS_APP_RENDER": "docker"}),
        ):
            result = asyncio.run(
                use_tools.execute(
                    Tools(self.root),
                    "use_app",
                    json.dumps({"path": "site/index.html"}),
                    20,
                )
            )
        self.assertTrue(result["loaded"])
        document, files = unpack(sent["config"]["files"], sent["document"])
        self.assertEqual(document.decode(), PAGE)
        self.assertEqual(files["a.js"][1], b"document.title = 'on'")
        self.assertIn("javascript", files["a.js"][0])
        self.assertIn("text/css", files["look/a.css"][0])

    def test_a_page_whose_folder_cannot_be_read_is_opened_alone(self) -> None:
        class Broken:
            async def invoke(self, *args: Any) -> dict[str, Any]:
                raise OSError("gone")

        self.assertEqual(asyncio.run(use_tools.beside(Broken(), "a.html", 5)), {})
        self.assertEqual(unpack(None, b"alone"), (b"alone", {}))

    def test_the_examiner_opens_the_page_with_the_same_files(self) -> None:
        use = AsyncMock(return_value={"loaded": True, "steps": []})
        instruments = examiner_turn.ProductInstruments(Workspace(self.root))
        with patch.object(app_render, "use", use):
            asyncio.run(instruments.app("site/index.html", PAGE.encode(), [], 20))
        assert use.await_args is not None
        self.assertEqual(
            set(use.await_args.kwargs["beside"]), {"index.html", "a.js", "look/a.css"}
        )

    def test_a_binary_file_arrives_unchanged(self) -> None:
        raw = bytes(range(256))
        (self.root / "site" / "kick.wav").write_bytes(raw)
        read = code_worker.read_beside(self.root, "site/index.html")
        self.assertEqual(base64.b64decode(read["files"]["kick.wav"]), raw)


if __name__ == "__main__":
    unittest.main()
