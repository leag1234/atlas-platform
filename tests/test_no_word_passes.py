"""No side pass is started by words; service-written blocks stay well-formed.

Production 383: a request for a JSON schema started the diagram pass (the word
"schema"), which repeated the JSON and added a failure sentence nobody asked
for; the calendar note turned a weekday of a meeting of unknown date into an
invented absolute date; a stored answer ended with a sources fold's opening
and summary and nothing after, shown as raw markup. All cases are invented.
"""

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

from services.orchestrator import request_router
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.chat_stream import response
from services.orchestrator.diagram import DeliveryBuffer, complete_diagram
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import Result
from services.orchestrator.relative_dates import calendar, note
from services.orchestrator.request_router import Decision
from services.orchestrator.source_truth import (
    closed_folds,
    fold_closing,
    source_footer,
    unclosed_folds,
)
from services.orchestrator.stream_client import sink_context

VALID = '```mermaid\nflowchart LR\nA["Intake"] --> B["Filter"]\n```'
URLS = ["https://example.org/orvane-bridge", "https://example.net/tannwald"]


def diagram_request(text: str) -> ChatRequest:
    return ChatRequest.model_validate({"messages": [{"role": "user", "content": text}]})


class DiagramCompletionTests(unittest.IsolatedAsyncioTestCase):
    async def completed(
        self, answer: str, reply: str, *, decided: bool, lang: str = "en"
    ) -> tuple[Result, Interaction, AsyncMock]:
        item = Interaction()
        result = Result(text=answer, state="done", cost=Decimal(0))
        completion = Result(text=reply, state="done", cost=Decimal(0))
        request = diagram_request("Explain the Velarta filter").model_copy(
            update={"lang": lang}
        )
        with patch(
            "services.orchestrator.diagram.run", AsyncMock(return_value=completion)
        ) as run:
            await complete_diagram(
                request,
                item,
                result,
                Mock(),
                Mock(),
                time.monotonic(),
                Decimal("0.10"),
                120,
                [],
                decided=decided,
            )
        return result, item, run

    async def test_decided_diagram_gets_only_the_checked_block(self) -> None:
        for lang, answer in (
            ("en", "The Velarta filter has two stages."),
            ("fr", "Le filtre Velarta a deux étages."),
            ("de", "Der Filter Velarta hat zwei Stufen."),
        ):
            with self.subTest(lang=lang):
                result, item, run = await self.completed(
                    answer,
                    answer + "\n\n" + VALID + "\n\nDone.",
                    decided=True,
                    lang=lang,
                )
                run.assert_awaited_once()
                self.assertEqual(result.text, answer + "\n\n" + VALID)
                self.assertEqual(item.erreurs, [])

    async def test_no_decision_and_no_block_starts_no_pass(self) -> None:
        answer = '{"type": "object", "properties": {"sku": {"type": "string"}}}'
        result, item, run = await self.completed(answer, answer, decided=False)
        run.assert_not_awaited()
        self.assertEqual(result.text, answer)
        self.assertEqual(item.erreurs, [])

    async def test_failed_repair_without_decision_adds_nothing(self) -> None:
        answer = "The Quillmere relay has three parts."
        broken = answer + "\n\n```mermaid\nnot a diagram ((\n```"
        for reply in ("The relay has three parts.", "```mermaid\nstill (( wrong\n```"):
            with self.subTest(reply=reply):
                result, item, run = await self.completed(broken, reply, decided=False)
                run.assert_awaited_once()
                self.assertEqual(result.text.strip(), answer)
                self.assertEqual(item.erreurs, [])

    async def test_a_decided_diagram_that_fails_says_so_once(self) -> None:
        answer = "Le relais Quillmere a trois parties."
        result, item, _ = await self.completed(
            answer, "Le relais a trois parties.", decided=True, lang="fr"
        )
        self.assertTrue(result.text.startswith(answer))
        self.assertNotIn("Le relais a trois parties.", result.text)
        self.assertEqual(item.erreurs, ["diagram_not_produced"])


class RouterDecisionTests(unittest.TestCase):
    def test_the_router_decides_a_diagram(self) -> None:
        self.assertTrue(
            request_router.parse('{"kind": "drawing", "diagram": true}').diagram
        )
        self.assertFalse(request_router.parse('{"kind": "answer"}').diagram)
        self.assertIn('"diagram": false', request_router.SYSTEM)
        self.assertIn("\ndiagram: true when", request_router.SYSTEM)

    def test_a_decided_diagram_is_not_an_svg_drawing(self) -> None:
        request = diagram_request("Map the Halden pump stages")
        with patch.dict(os.environ, {"ATLAS_STABLE": "0"}):
            self.assertFalse(
                request_router.svg_drawing(
                    request, Decision(kind="drawing", diagram=True)
                )
            )

    def test_diagram_words_alone_decide_nothing(self) -> None:
        from services.orchestrator import diagram

        self.assertFalse(hasattr(diagram, "requested"))
        self.assertFalse(hasattr(diagram, "_DIAGRAM"))


class CalendarScopeTests(unittest.TestCase):
    NOW = datetime(2027, 3, 3, 9, 30, tzinfo=timezone.utc)  # a Wednesday

    def test_a_weekday_of_an_unknown_date_stays_unresolved(self) -> None:
        text = calendar("Europe/Paris", "fr", self.NOW)
        self.assertIn("leave its date unresolved", text)
        self.assertIn("not counted from now", text)
        self.assertNotIn("Read every relative date", text)

    def test_next_friday_still_gets_the_calendar(self) -> None:
        for question in (
            "Quelle date tombe vendredi prochain ?",
            "What date is next Friday?",
        ):
            with self.subTest(question=question):
                text = note(question, "", "Europe/Paris", "en", self.NOW)
                self.assertIn("Friday 2027-03-05", text)
                self.assertIn("next Friday", text)


class FoldTests(unittest.TestCase):
    def test_an_open_fold_with_content_is_closed(self) -> None:
        text = "Answer.\n\n<details>\n<summary>Sources</summary>\n\n- [a](https://example.org/a)"
        self.assertEqual(closed_folds(text), text + "\n</details>")

    def test_an_open_fold_with_nothing_under_its_summary_is_removed(self) -> None:
        for summary in (
            "Sources consultées dans cette conversation",
            "In diesem Gespräch konsultierte Quellen",
        ):
            with self.subTest(summary=summary):
                text = f"Answer.\n\n<details>\n<summary>{summary}</summary>\n"
                self.assertEqual(closed_folds(text), "Answer.")

    def test_a_cut_summary_is_closed_with_its_text(self) -> None:
        text = "Answer.\n\n<details>\n<summary>Sources"
        self.assertEqual(closed_folds(text), text + "</summary>\n</details>")

    def test_well_formed_and_code_folds_are_untouched(self) -> None:
        for text in (
            "Answer." + source_footer(URLS, "en"),
            "Use this:\n\n```html\n<details>\n<summary>Menu</summary>\n```\nDone.",
            "Write `<details>` to open a fold.",
            "<details open>\n<summary>A</summary>\n<details>\n<summary>B</summary>\nx\n</details>\n</details>",
        ):
            with self.subTest(text=text):
                self.assertEqual(unclosed_folds(text), [])
                self.assertEqual(closed_folds(text), text)

    def test_nested_open_folds_all_close(self) -> None:
        text = "<details>\n<summary>A</summary>\nx\n<details>\n<summary>B</summary>\ny"
        self.assertEqual(fold_closing(text), "\n</details>\n</details>")
        self.assertEqual(unclosed_folds(closed_folds(text)), [])


class StreamFoldTests(unittest.IsolatedAsyncioTestCase):
    ANSWER = "The fictional Orvane bridge opened in stages.\n\nIt has three spans."

    async def streamed(self, stored: str) -> tuple[str, Interaction]:
        async def process(payload: ChatRequest, item: Interaction) -> None:
            sink = sink_context.get()
            assert sink is not None
            buffer = DeliveryBuffer(sink)
            item.retrieved_urls = list(URLS)
            for start in range(0, len(self.ANSWER), 7):
                await buffer({"delta": {"content": self.ANSWER[start : start + 7]}})
            item.reponse, item.state = stored, "done"
            await buffer.finish(item.reponse)

        payload = ChatRequest.model_validate(
            {
                "atlas_ui": True,
                "stream": True,
                "ui_locale": "fr",
                "messages": [{"role": "user", "content": "Parle-moi du pont Orvane"}],
            }
        )
        item = Interaction()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"ATLAS_INTERACTION_DIR": directory}),
        ):
            rows = [
                json.loads(str(row).removeprefix("data: "))
                async for row in response(
                    payload, item, time.monotonic(), process
                ).body_iterator
                if str(row).startswith("data: {")
            ]
        text = "".join(
            str(choice.get("delta", {}).get("content", ""))
            for row in rows
            for choice in row.get("choices", [])
        )
        return text, item

    async def test_a_held_stream_ends_with_the_whole_sources_fold(self) -> None:
        # The stored answer was rewritten after streaming: its remainder could
        # not be sent from the streamed prefix, and the fold never arrived.
        stored = "Rewritten. " + self.ANSWER + source_footer(URLS, "fr")
        text, item = await self.streamed(stored)
        self.assertIn("<summary>Sources consultées dans cette conversation", text)
        self.assertTrue(text.rstrip().endswith("</details>"), text)
        self.assertEqual(unclosed_folds(text), [])
        for url in URLS:
            self.assertIn(url, text)
        self.assertEqual(item.reponse, stored)

    async def test_an_open_fold_is_closed_in_the_stream_and_the_store(self) -> None:
        stored = (
            self.ANSWER
            + "\n\n<details>\n<summary>Sources consultées dans cette conversation</summary>"
        )
        text, item = await self.streamed(stored)
        self.assertEqual(unclosed_folds(text), [])
        self.assertEqual(item.reponse, self.ANSWER)

    async def test_a_complete_answer_is_sent_once(self) -> None:
        stored = self.ANSWER + source_footer(URLS, "fr")
        text, _ = await self.streamed(stored)
        self.assertEqual(text.count("<details>"), 1)
        self.assertEqual(text.count("</details>"), 1)


if __name__ == "__main__":
    unittest.main()
