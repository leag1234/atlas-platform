"""Fewer web pictures than asked: the tool says to try another wording (owner 2026-12-22)."""

from __future__ import annotations

import asyncio
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from services.orchestrator import visual_tools


class _Cache:
    def key(self, parts: list[str]) -> str:
        return "|".join(parts)

    def get(self, key: str) -> Any:
        return None

    def put(self, key: str, value: Any, seconds: int) -> None:
        pass


class _Web:
    async def fetch_image(self, url: str, timeout: float) -> tuple[str, bytes]:
        raise ValueError("download_refused")

    async def fetch(self, url: str, timeout: float) -> tuple[str, str]:
        raise ValueError("unused")


class WebImagesRetry(unittest.TestCase):
    def run_tool(self) -> dict[str, Any]:
        candidates = {
            "candidates": [
                {
                    "url": "https://shop.example/a.png",
                    "source_url": "https://shop.example/a",
                }
            ]
        }
        with patch.object(
            visual_tools, "search_images", AsyncMock(return_value=candidates)
        ):
            return asyncio.run(
                visual_tools.web_images(
                    visual_tools.WebImages(query="Trailfox Nova 2 headlamp", count=2),
                    _Web(),  # type: ignore[arg-type]
                    _Cache(),  # type: ignore[arg-type]
                    lambda provider: None,
                    "serpapi",
                    5.0,
                )
            )

    def test_missing_pictures_ask_the_model_for_another_wording(self) -> None:
        result = self.run_tool()
        self.assertEqual(result["found"], 0)
        self.assertIn("another wording", str(result["next"]))
        self.assertIn("without asking", str(result["next"]))


if __name__ == "__main__":
    unittest.main()
