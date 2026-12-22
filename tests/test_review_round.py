"""The round the review asks for never costs the person the answer (staging 341)."""

from __future__ import annotations

import asyncio
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from packages.profiles import PROFILES
from services.orchestrator.loop import Limits, Query, Turn, run
from test_search_limit_closing import ANSWER, QUESTION, Research, Scripted, search

TOOLS = [{"type": "function", "function": {"name": "web_search"}}]


class ReviewRound(unittest.TestCase):
    def play(
        self, turns: list[Turn], cost: str, task: str | None
    ) -> tuple[object, Scripted]:
        model = Scripted(turns)
        model.tools = TOOLS  # type: ignore[attr-defined]
        with (
            patch("services.orchestrator.handoff_review.enabled", return_value=True),
            patch(
                "services.orchestrator.handoff_review.handed_back",
                AsyncMock(return_value=(task, Decimal(0))),
            ),
        ):
            result = asyncio.run(
                run(
                    Query(question=QUESTION, lang="fr"),
                    model,
                    Research(),
                    "",
                    Limits(profile=PROFILES[0], cost=Decimal(cost)),
                    final_only=True,
                )
            )
        return result, model

    def test_a_sent_back_answer_is_completed_by_one_more_round(self) -> None:
        result, model = self.play(
            [Turn("", (search("s1"),)), Turn(ANSWER), Turn(ANSWER + " Complété.")],
            "0.05",
            "Show the pictures the person asked for.",
        )
        self.assertEqual(getattr(result, "text"), ANSWER + " Complété.")
        self.assertIn("Show the pictures", str(model.seen[-1][-1]["content"]))

    def test_the_reviewed_answer_stays_when_the_extra_round_has_no_budget(self) -> None:
        result, _ = self.play(
            [Turn("", (search("s1"),)), Turn(ANSWER), Turn("unused")],
            "0.0025",
            "Show the pictures the person asked for.",
        )
        self.assertEqual(
            (getattr(result, "state"), getattr(result, "text")), ("done", ANSWER)
        )

    def test_the_kept_answer_keeps_its_pictures_and_links(self) -> None:
        # Production 2026-12-22: the kept answer had gone through the link
        # filter, which removed the stored pictures and left a lone "!".
        shown = (
            "Deux modèles :\n\n![Vesta 2](https://atlas.example/images/"
            + "e" * 32
            + ")"
            "\n\n[Fiche](https://shop.example/vesta-2)"
        )
        result, _ = self.play(
            [Turn("", (search("s1"),)), Turn(shown), Turn("unused")],
            "0.0025",
            "Show the second model too.",
        )
        self.assertEqual(getattr(result, "text"), shown)

    def test_without_a_task_the_answer_is_kept_as_it_is(self) -> None:
        result, model = self.play(
            [Turn("", (search("s1"),)), Turn(ANSWER)], "0.05", None
        )
        self.assertEqual(getattr(result, "text"), ANSWER)
        self.assertEqual(len(model.seen), 2)


if __name__ == "__main__":
    unittest.main()
