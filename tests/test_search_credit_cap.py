"""The local monthly search-credit ceiling follows the operator's allowance."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from packages.limits import LimitError
from services.orchestrator.cache import DEFAULT_MONTHLY_CREDITS, Cache


class CreditCapTests(unittest.TestCase):
    def test_default_ceiling_without_a_setting(self) -> None:
        with patch.dict(os.environ, {}, clear=False) as env:
            env.pop("ATLAS_TAVILY_GLOBAL_MONTHLY_SEARCHES", None)
            self.assertEqual(Cache.credit_cap("tavily"), DEFAULT_MONTHLY_CREDITS)

    def test_the_configured_allowance_is_the_ceiling(self) -> None:
        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(os.environ, {"ATLAS_TAVILY_GLOBAL_MONTHLY_SEARCHES": "1000"}),
        ):
            cache = Cache(Path(root) / "cache.sqlite")
            for _ in range(460):
                cache.reserve_search("tavily", credits=2)
            self.assertTrue(cache.search_credits_left("tavily", credits=2))
            for _ in range(40):
                cache.reserve_search("tavily", credits=2)
            self.assertFalse(cache.search_credits_left("tavily", credits=2))
            with self.assertRaises(LimitError):
                cache.reserve_search("tavily", credits=2)

    def test_an_invalid_setting_keeps_the_default(self) -> None:
        with patch.dict(os.environ, {"ATLAS_SERPAPI_GLOBAL_MONTHLY_SEARCHES": "many"}):
            self.assertEqual(Cache.credit_cap("serpapi"), DEFAULT_MONTHLY_CREDITS)


if __name__ == "__main__":
    unittest.main()
