"""Work handed back to the person goes back to the model once (owner 2026-12-21)."""

from __future__ import annotations

import asyncio
import json
import unittest
from decimal import Decimal
from typing import Any

from services.orchestrator import handoff_review

SEEN: dict[str, Any] = {}


def reply(value: object) -> Any:
    async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
        SEEN["payload"] = payload
        text = value if isinstance(value, str) else json.dumps(value)
        return {"text": text, "cost_eur": "0.0004"}

    return complete


class HandoffReview(unittest.TestCase):
    def run_review(self, value: object) -> tuple[str | None, Decimal]:
        return asyncio.run(
            handoff_review.handed_back(
                "Le scanner du bureau ne répond plus, tu regardes ?",
                "Lance `ping 10.9.0.40` et dis-moi ce que tu vois.",
                ["remote_run", "remote_status"],
                complete=reply(value),
            )
        )

    def test_a_handed_back_step_becomes_the_task(self) -> None:
        task, cost = self.run_review(
            {"handed_back": True, "task": "Ping 10.9.0.40 from the connected machine."}
        )
        self.assertEqual(task, "Ping 10.9.0.40 from the connected machine.")
        self.assertEqual(cost, Decimal("0.0004"))
        prompt = SEEN["payload"]["messages"][0]["content"]
        self.assertIn("remote_run", prompt)
        self.assertIn("password", prompt)
        self.assertIn("leaves out something the person asked for", prompt)

    def test_a_complete_answer_or_a_failed_review_keeps_the_answer(self) -> None:
        for value in (
            {"handed_back": False, "task": ""},
            "not json",
            {"handed_back": "yes"},
        ):
            with self.subTest(value=value):
                self.assertIsNone(self.run_review(value)[0])

    def test_the_review_reads_what_the_tools_did(self) -> None:
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": "Invite Paule on Thursday."},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "a",
                        "function": {
                            "name": "createEvent",
                            "arguments": '{"title": "Budget"}',
                        },
                    },
                    {"id": "b", "function": {"name": "lost", "arguments": "{}"}},
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "a",
                "content": "window open, waits for the user " + "x" * 2000,
            },
        ]
        done = handoff_review.calls(messages)
        self.assertEqual([call["tool"] for call in done], ["createEvent"])
        self.assertLess(len(done[0]["answer"]), handoff_review.CALL_CHARACTERS + 10)
        asyncio.run(
            handoff_review.handed_back(
                "Invite Paule on Thursday.",
                "The window is open: click Save.",
                ["createEvent"],
                complete=reply({"handed_back": False, "task": ""}),
                done=done,
            )
        )
        prompt = SEEN["payload"]["messages"][0]["content"]
        self.assertIn("window open, waits for the user", prompt)
        self.assertIn("would do it twice", prompt)

    def claims(self, value: Any, answer: str) -> str | None:
        done = [
            {
                "tool": "post_create",
                "asked": '{"title": "Fair"}',
                "answer": '{"state": "draft", "visible": false}',
            }
        ]
        return asyncio.run(
            handoff_review.overstated(
                "Publish the fair.", answer, done, complete=reply(value)
            )
        )[0]

    def test_an_answer_that_says_more_than_the_tools_goes_back(self) -> None:
        verdict = {
            "claim": "The fair is published",
            "shown": '"state": "draft"',
            "claim_state": "done",
            "shown_state": "waiting",
        }
        answer = "The fair is  published and visible."
        truth = self.claims(verdict, answer)
        assert truth is not None
        self.assertIn('"state": "draft"', truth)
        text = handoff_review.correction(truth)
        self.assertIn("what still waits", text)
        self.assertIn("nothing is to be done again", text)
        # Nothing to correct when both agree, and nothing without a real quote.
        for change in (
            {"claim_state": "waiting"},
            {"shown_state": "done"},
            {"claim": "The fair is cancelled"},
            {"shown": "server unreachable"},
            {"shown": ""},
        ):
            self.assertIsNone(self.claims({**verdict, **change}, answer), change)
        self.assertIsNone(self.claims("not an object", answer))

    def test_without_a_tool_call_nothing_is_compared(self) -> None:
        SEEN.clear()
        truth, cost = asyncio.run(
            handoff_review.overstated("Hello", "Done.", [], complete=reply({}))
        )
        self.assertEqual((truth, cost), (None, Decimal(0)))
        self.assertEqual(SEEN, {})

    def test_work_left_to_do_comes_before_the_wording(self) -> None:
        done = [{"tool": "t", "asked": "{}", "answer": "queued"}]
        both = {
            "handed_back": True,
            "task": "Print the poster.",
            "claim": "It is printed",
            "shown": "queued",
            "claim_state": "done",
            "shown_state": "waiting",
        }
        for value, expected in (
            (both, "Print the poster."),
            ({**both, "handed_back": False}, "nothing is to be done again"),
            ({**both, "handed_back": False, "shown_state": "done"}, None),
        ):
            asked, _ = asyncio.run(
                handoff_review.reviewed(
                    "Print it.", "It is printed.", ["t"], done, complete=reply(value)
                )
            )
            if expected is None:
                self.assertIsNone(asked)
            else:
                self.assertIn(expected, str(asked))

    def test_the_instruction_keeps_only_what_the_person_alone_can_give(self) -> None:
        text = handoff_review.instruction("Ping the scanner.")
        self.assertIn("Ping the scanner.", text)
        self.assertIn("password", text)


if __name__ == "__main__":
    unittest.main()
