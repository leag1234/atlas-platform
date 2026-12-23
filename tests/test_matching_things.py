"""Only the things the person asked to see get a card (production 2026-12-23)."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

from services.orchestrator import request_router
from services.orchestrator.things import matching_things

NAMES = {
    "https://shop.example/teapot-a": "Cast iron teapot, 0.6 L",
    "https://shop.example/tv": "55-inch OLED television",
    "https://shop.example/teapot-b": "Enamelled cast iron teapot, 0.8 L",
}


def run(reply: object) -> set[str]:
    async def gateway(payload, seconds):  # type: ignore[no-untyped-def]
        if isinstance(reply, Exception):
            raise reply
        return {"text": json.dumps(reply)}

    with mock.patch.object(request_router, "_gateway", gateway):
        return asyncio.run(matching_things("find me two cast iron teapots", NAMES))


class MatchingThings(unittest.TestCase):
    def test_keeps_the_numbers_named(self) -> None:
        self.assertEqual(
            run({"matching": [1, 3]}),
            {"https://shop.example/teapot-a", "https://shop.example/teapot-b"},
        )

    def test_out_of_range_and_odd_values_are_ignored(self) -> None:
        self.assertEqual(run({"matching": [0, 9, True, "2"]}), set())

    def test_a_failed_call_keeps_none(self) -> None:
        self.assertEqual(run(RuntimeError("down")), set())

    def test_no_names_asks_nothing(self) -> None:
        self.assertEqual(asyncio.run(matching_things("anything", {})), set())


if __name__ == "__main__":
    unittest.main()
