"""A search is never refused because of the language it is asked in."""

from __future__ import annotations

import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

from services.orchestrator.cache import Cache
from services.orchestrator.tools import Runtime, Search


class FakeContent:
    async def iter_chunked(self, size: int) -> Any:
        yield b'{"organic_results": []}'


class FakeResponse:
    status = 200
    headers: dict[str, str] = {}
    content = FakeContent()

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *error: object) -> None:
        return None


class FakeSession(FakeResponse):
    asked: list[dict[str, str]] = []

    def __init__(self, **options: object) -> None:
        pass

    async def __aenter__(self) -> FakeSession:
        return self

    def get(self, url: str, *, params: dict[str, str], **options: object) -> Any:
        self.asked.append(params)
        return FakeResponse()


class SearchAnyLanguageTests(unittest.IsolatedAsyncioTestCase):
    def test_every_language_is_accepted(self) -> None:
        for given, expected in {
            "fr": "fr",
            "pt": "pt",
            "pl-PL": "pl",
            "zh_Hans": "zh",
            "FIL": "fil",
            "Indonesian": "en",
            "": "en",
        }.items():
            with self.subTest(given=given):
                self.assertEqual(
                    Search(query="river levels", lang=given).lang, expected
                )

    async def asked(self, language: str) -> dict[str, str]:
        FakeSession.asked = []
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"SERPAPI_KEY": "fixture"}),
            patch("services.orchestrator.tools.aiohttp.ClientSession", FakeSession),
        ):
            runtime = Runtime(Cache(Path(directory) / "cache.sqlite"), Decimal("1"))
            await runtime._serpapi_upstream(
                Search(query="river levels", lang=language), 5, "key"
            )
        return FakeSession.asked[0]

    async def test_a_paid_search_names_a_country_only_when_it_is_known(self) -> None:
        known = await self.asked("de")
        self.assertEqual((known["hl"], known["gl"]), ("de", "de"))
        other = await self.asked("sv")
        self.assertEqual(other["google_domain"], "google.com")
        self.assertNotIn("gl", other)


if __name__ == "__main__":
    unittest.main()
