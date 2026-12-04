"""A model call sent without its own cost ceiling gets one from its size.

A turn cut while such a call was in flight (client gone, time limit) used to keep its
whole reservation as the charge, because nothing bounded the call. The gateway client
now bounds it from the request bytes and output room at the configured prices, so the
turn pays at most that, never the reservation held for an answer it did not produce.
"""

import asyncio
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

from packages.provider_calls import settle_unknown, track
from services.orchestrator import model
from services.orchestrator.model import Configuration, GatewayModel, default_bound

PRICES = Configuration(
    input_eur_per_mtok=Decimal("1.19"),
    output_eur_per_mtok=Decimal("3.74"),
    max_tokens=1024,
    reasoning_output_tokens=500,
)
PAYLOAD = {
    "messages": [
        {"role": "user", "content": "Fictional question about a garden. " * 40}
    ],
    "max_tokens": 64,
}


def expected(payload: dict[str, object], room: int) -> Decimal:
    size = len(json.dumps(payload, ensure_ascii=False).encode()) + 256
    return 2 * (size * Decimal("1.19") + room * Decimal("3.74")) / 1_000_000


class DefaultBoundTest(unittest.TestCase):
    def setUp(self) -> None:
        self.saved = model._prices
        self.addCleanup(setattr, model, "_prices", self.saved)

    def test_unknown_before_any_configuration(self) -> None:
        model._prices = None
        self.assertIsNone(default_bound("http://gw/agent/complete", PAYLOAD))

    def test_model_call_bound_from_size_and_output_room(self) -> None:
        model._prices = PRICES
        self.assertEqual(
            default_bound("http://gw/agent/complete", PAYLOAD),
            expected(PAYLOAD, 64 + 500),
        )

    def test_configured_output_room_without_max_tokens(self) -> None:
        model._prices = PRICES
        payload = {"messages": PAYLOAD["messages"]}
        self.assertEqual(
            default_bound("http://gw/agent/stream", payload),
            expected(payload, 1024 + 500),
        )

    def test_non_model_paths_stay_unbounded(self) -> None:
        model._prices = PRICES
        for path in ("/search", "/images/generate", "/projects"):
            self.assertIsNone(default_bound("http://gw" + path, PAYLOAD))


class CutCallTest(unittest.IsolatedAsyncioTestCase):
    async def test_cut_call_pays_its_bound_not_the_reservation(self) -> None:
        saved = model._prices
        self.addCleanup(setattr, model, "_prices", saved)
        model._prices = PRICES
        calls = track()
        with patch("aiohttp.ClientSession.post", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await GatewayModel.send("http://gw/agent/complete", PAYLOAD, 5)
        self.assertTrue(calls.unmeasured)
        bound = calls.pending_bound
        assert bound is not None
        self.assertEqual(bound, expected(PAYLOAD, 64 + 500))
        reservation = Decimal("0.42")
        self.assertEqual(settle_unknown(Decimal(0), bound, reservation), bound)
        self.assertLess(bound, reservation / 10)


if __name__ == "__main__":
    unittest.main()
