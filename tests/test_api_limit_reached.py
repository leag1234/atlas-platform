"""A key or instance limit is reported in words and in a type coding clients stop on."""

from __future__ import annotations

import json
import unittest
from decimal import Decimal
from typing import Any

from fastapi.responses import JSONResponse

from services.orchestrator.api_key_edge import (
    LIMIT_TYPE,
    budget_limit,
    key_limit_message,
    limit_reached,
)
from services.orchestrator.daily_budget import BudgetRefusal


def body(response: JSONResponse) -> dict[str, Any]:
    error: dict[str, Any] = json.loads(bytes(response.body))["error"]
    return error


class LimitReachedTests(unittest.TestCase):
    def test_daily_budget_of_a_key(self) -> None:
        values = {
            "requests": 812,
            "charged_micro_eur": 39_890_000,
            "reserved_micro_eur": 400_000,
            "daily_micro_eur": 40_000_000,
            "week": "2026-W49",
            "weekly_charged_micro_eur": 61_840_000,
            "weekly_micro_eur": 140_000_000,
        }
        response = limit_reached("quota_exceeded", key_limit_message(values), **values)
        error = body(response)
        # A spent budget is 402: no client retries it (owner decision 2026-12-07).
        self.assertEqual(response.status_code, 402)
        # Codex stops on this type ("You've hit your usage limit") instead of
        # reporting "exceeded retry limit" (ElixirOffice report 2026-12-01).
        self.assertEqual(error["type"], LIMIT_TYPE)
        self.assertEqual(error["code"], "quota_exceeded")
        self.assertIn("daily budget is used up (39.89 of 40.00 EUR)", error["message"])
        self.assertIn("00:00 UTC", error["message"])

    def test_weekly_budget_and_request_limit(self) -> None:
        weekly = key_limit_message(
            {
                "charged_micro_eur": 1_000_000,
                "reserved_micro_eur": 0,
                "daily_micro_eur": 40_000_000,
                "weekly_charged_micro_eur": 139_900_000,
                "weekly_micro_eur": 140_000_000,
            }
        )
        self.assertIn("weekly budget is used up (139.90 of 140.00 EUR)", weekly)
        self.assertIn("Monday", weekly)
        requests = key_limit_message({"requests": 500, "daily_requests": 500})
        self.assertIn("daily request limit (500 of 500)", requests)
        # A request count is not a budget: it stays 429.
        counted = limit_reached(
            "quota_exceeded", requests, requests=500, daily_requests=500
        )
        self.assertEqual(counted.status_code, 429)
        self.assertEqual(body(counted)["type"], LIMIT_TYPE)

    def test_instance_budget_keeps_its_message(self) -> None:
        refusal = BudgetRefusal("monthly", Decimal("1200"), Decimal("1200"), "en")
        response = budget_limit(refusal)
        self.assertEqual(response.status_code, 402)
        error = body(response)
        self.assertEqual(error["type"], LIMIT_TYPE)
        self.assertEqual(error["code"], "budget_limit")
        self.assertEqual(error["message"], refusal.message)


if __name__ == "__main__":
    unittest.main()
