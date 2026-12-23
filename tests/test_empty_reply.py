"""An empty reply from the model is asked again once (staging 2026-12-23)."""

from __future__ import annotations

import asyncio
import unittest
from decimal import Decimal

from packages.profiles import PROFILES
from services.orchestrator.loop import GatewayError, Limits, Query, Turn, run
from test_search_limit_closing import ANSWER, QUESTION, Research, Scripted, search


class EmptyThen(Scripted):
    """Raises the gateway's empty reply as many times as asked, then plays its turns."""

    def __init__(self, turns: list[Turn], empties: int) -> None:
        super().__init__(turns)
        self.empties = empties

    async def complete(self, messages, timeout):  # type: ignore[no-untyped-def]
        if self.empties:
            self.empties -= 1
            self.seen.append(list(messages))
            raise GatewayError("empty_completion", 502)
        return await super().complete(messages, timeout)


class EmptyReply(unittest.TestCase):
    def play(self, empties: int) -> object:
        model = EmptyThen([Turn("", (search("s1"),)), Turn(ANSWER)], empties)
        return asyncio.run(
            run(
                Query(question=QUESTION, lang="fr"),
                model,
                Research(),
                "",
                Limits(profile=PROFILES[0], cost=Decimal("0.05")),
                final_only=True,
            )
        )

    def test_one_empty_reply_is_asked_again_and_answered(self) -> None:
        result = self.play(1)
        self.assertEqual(getattr(result, "text"), ANSWER)

    def test_a_second_empty_reply_ends_as_before(self) -> None:
        with self.assertRaises(GatewayError):
            self.play(2)


if __name__ == "__main__":
    unittest.main()
