"""Commands at the start of a message: what is one, what it stands for, and
answers read from the stored state. Invented people, projects and figures."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

from packages.images import ImagePart
from services.orchestrator import slash_commands
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.interactions import Interaction

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
ORG = "10000000-0000-4000-8000-000000000001"
PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def asked(text: Any, *before: tuple[str, str], **fields: Any) -> ChatRequest:
    messages = [dict(role=role, content=words) for role, words in before]
    return ChatRequest.model_validate(
        dict(messages=[*messages, dict(role="user", content=text)], **fields)
    )


def row(**changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = dict(
        project_id="20000000-0000-4000-8000-000000000001",
        project_name="Harbour",
        conversation_id="30000000-0000-4000-8000-000000000001",
        title="Tide [tables]",
        situation="moving",
        steps_done=3,
        steps_total=7,
        progress_at="2026-12-31T11:58:00Z",
        cost_eur=0.12,
    )
    return {**value, **changes}


def task(**changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = dict(
        name="Weekly orchard note",
        project_name="Harbour",
        enabled=True,
        proposal=False,
        next_run="2027-01-04T08:00:00+00:00",
    )
    return {**value, **changes}


class ParseTests(unittest.TestCase):
    def test_a_command_is_the_exact_first_word(self) -> None:
        for name in slash_commands.NAMES:
            found = slash_commands.parse(f"  /{name}\n a tide table ")
            self.assertEqual(found, slash_commands.Command(name, "a tide table"))
        for text in (
            "",
            "/",
            "/unknown",
            "/Status",
            "/statuses",
            "/status, please",
            "status",
            "what does /status do?",
            "/ status",
            "//status",
            "/usr/bin/status",
        ):
            self.assertIsNone(slash_commands.parse(text), text)

    def test_only_three_forms_need_no_model(self) -> None:
        stored = {
            text
            for text in ("/status", "/connections x", "/schedule", "/schedule x")
            + ("/plan", "/verify")
            if (found := slash_commands.parse(text)) and found.stored
        }
        self.assertEqual(stored, {"/status", "/connections x", "/schedule"})

    def test_an_api_client_and_a_scheduled_run_have_no_commands(self) -> None:
        for private in ("_api_key_request", "_scheduled_run"):
            request = asked("/status")
            self.assertIsNotNone(slash_commands.command_of(request))
            setattr(request, private, True)
            self.assertIsNone(slash_commands.command_of(request))

    def test_every_language_has_every_word(self) -> None:
        names = set(slash_commands.WORDS["en"])
        for lang in slash_commands.LANGUAGES:
            self.assertEqual(set(slash_commands.WORDS[lang]), names, lang)
            self.assertTrue(all(slash_commands.WORDS[lang].values()), lang)


class SentenceTests(unittest.TestCase):
    def test_the_request_is_put_in_the_words_of_the_conversation(self) -> None:
        request = asked("/plan Classer les relevés du port par date", ui_locale="en")
        words = slash_commands.expanded(request)[-1].text
        self.assertTrue(words.startswith("Classer les relevés du port par date\n\n"))
        self.assertIn(slash_commands.WORDS["fr"]["ask_plan"], words)
        # What was typed is untouched until the caller replaces it.
        self.assertTrue(request.messages[-1].text.startswith("/plan"))

    def test_a_bare_command_follows_the_conversation(self) -> None:
        before = (
            ("user", "Zeichne bitte die Gezeiten des Hafens für die nächste Woche auf"),
            ("assistant", "Hier ist die Tabelle."),
        )
        request = asked("/verify", *before, ui_locale="en")
        messages = slash_commands.expanded(request)
        self.assertEqual(messages[-1].text, slash_commands.WORDS["de"]["ask_verify"])
        self.assertEqual(len(messages), 3)
        first = asked("/verify", ui_locale="it")
        self.assertEqual(
            slash_commands.expanded(first)[-1].text,
            slash_commands.WORDS["it"]["ask_verify"],
        )

    def test_attachments_stay_with_the_message(self) -> None:
        request = asked(
            [
                dict(type="text", text="/plan Redraw this map of the harbour"),
                dict(type="image_url", image_url=dict(url=PNG)),
            ],
            ui_locale="en",
        )
        (message,) = slash_commands.expanded(request)
        self.assertIsInstance(message.content[1], ImagePart)
        self.assertIn("Propose a plan first", message.text)

    def test_ordinary_text_and_stored_commands_are_left_alone(self) -> None:
        for text in ("/unknown thing", "Draw a plan", "/status"):
            request = asked(text)
            self.assertIs(slash_commands.expanded(request), request.messages)


class AnswerTests(unittest.TestCase):
    def test_status(self) -> None:
        place = dict(
            activity=[
                row(),
                row(situation="waiting", title="Lamp list", steps_total=0),
                row(situation="finished"),
                row(situation="failed", title="Buoys"),
            ],
            tasks=[task(), task(enabled=False)],
        )
        text = slash_commands.status_text(
            [(ORG, place)], (Decimal("0.42"), Decimal(10)), "en", NOW
        )
        self.assertIn("In progress\n\n- [Tide \\[tables\\]](/?org=" + ORG, text)
        self.assertIn("steps 3 of 7 · last step 2 min ago", text)
        self.assertLess(text.index("Waiting for you"), text.index("In progress"))
        self.assertIn("Stopped by a failure\n\n- [Buoys]", text)
        self.assertIn("Finished in the last 24 hours: 1", text)
        self.assertIn("Scheduled tasks: 1 on, 1 paused", text)
        self.assertIn("Spent today: €0.42 of €10.00", text)
        french = slash_commands.status_text([(ORG, place)], None, "fr", NOW)
        self.assertIn("Attend votre réponse", french)
        self.assertNotIn("Dépensé", french)

    def test_nothing_going_on_and_many_things(self) -> None:
        quiet: dict[str, Any] = dict(activity=[], tasks=[])
        text = slash_commands.status_text([(ORG, quiet)], None, "de", NOW)
        self.assertIn("Nichts läuft", text)
        many = dict(activity=[row() for _ in range(11)], tasks=[])
        text = slash_commands.status_text([(ORG, many)], None, "en", NOW)
        self.assertEqual(text.count("[Tide"), slash_commands.SHOWN)
        self.assertIn("- and 3 more", text)

    def test_schedule(self) -> None:
        place = dict(activity=[], tasks=[task(), task(name="Draft", proposal=True)])
        text = slash_commands.schedule_text([(ORG, place)], "en")
        self.assertIn(
            "- Weekly orchard note (project Harbour) · on · next run 2027-01-04 08:00 UTC",
            text,
        )
        self.assertIn("Draft (project Harbour) · waiting for your confirmation", text)
        self.assertIn("`/schedule`", text)

    def test_connections(self) -> None:
        connectors: list[dict[str, Any]] = [
            dict(name="Ledger", kind="organization", auth="oauth"),
            dict(
                name="Mail | desk",
                state="connected",
                computer="Attic",
                policy=dict(allow=None, rules=[]),
            ),
            dict(
                name="Notes",
                state="computer_offline",
                policy=dict(allow=["read", "find"], rules=[]),
            ),
        ]
        machines: list[dict[str, Any]] = [
            dict(name="Attic", transport="relay", connected=True),
            dict(name="Cellar", status="verified"),
        ]
        text = slash_commands.connections_text(connectors, machines, "en")
        self.assertIn("- Ledger · set up\n", text)
        self.assertIn("- Mail \\| desk · connected · reading only · Attic", text)
        self.assertIn("computer off or not reachable · 2 tools allowed", text)
        self.assertIn("- Attic · connected\n- Cellar · checked", text)
        self.assertIn("Nessun servizio", slash_commands.connections_text([], [], "it"))


class ServeTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_stored_command_is_answered_without_the_pipeline(self) -> None:
        from services.orchestrator import chat_api

        request, item = asked("/status", ui_locale="es"), Interaction()
        request.__dict__["command_subject"] = "iris@example.test"
        pipeline = AsyncMock()
        with (
            patch.object(chat_api, "process", pipeline),
            patch.object(
                slash_commands,
                "member_activity",
                AsyncMock(return_value=[(ORG, dict(activity=[], tasks=[]))]),
            ),
            patch.object(
                slash_commands, "spending", AsyncMock(return_value=(Decimal(0), None))
            ),
        ):
            await chat_api.process_request(request, item)
        pipeline.assert_not_awaited()
        self.assertEqual((item.state, item.cout_eur), ("done", 0))
        self.assertIn("Nada está en curso", item.reponse)

    async def test_a_model_command_runs_on_its_sentence(self) -> None:
        from services.orchestrator import chat_api

        request, item = asked("/plan Move the buoys", ui_locale="en"), Interaction()
        with patch.object(chat_api, "process", AsyncMock()) as pipeline:
            await chat_api.process_request(request, item)
        (ran, _), _ = pipeline.await_args_list[0]
        self.assertIs(ran, request)
        self.assertIn("Propose a plan first", ran.messages[-1].text)

    async def test_unknown_person_and_failure_say_so(self) -> None:
        request, item = asked("/status", ui_locale="en"), Interaction()
        self.assertTrue(await slash_commands.serve(request, item))
        self.assertIn("could not be read", item.reponse)
        request.__dict__["command_subject"] = "iris@example.test"
        with patch.object(
            slash_commands, "member_activity", AsyncMock(side_effect=TimeoutError)
        ):
            self.assertTrue(await slash_commands.serve(request, item))
        self.assertIn("could not be read", item.reponse)

    async def test_over_http_the_answer_costs_nothing(self) -> None:
        import json
        import os
        import tempfile

        from fastapi.testclient import TestClient

        from packages.profiles import PROFILES
        from services.orchestrator import chat_api

        places = AsyncMock(return_value=[(ORG, dict(activity=[row()], tasks=[]))])
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                os.environ,
                dict(ATLAS_DATA_DIR=directory, ATLAS_USER_DAILY_EUR="1"),
            ),
            patch.object(slash_commands, "member_activity", places),
            patch.object(chat_api, "process", AsyncMock(side_effect=AssertionError)),
            TestClient(chat_api.app) as client,
        ):
            for stream in (False, True):
                reply = client.post(
                    "/v1/chat/completions",
                    headers={"x-openwebui-user-email": "iris@example.test"},
                    json=dict(
                        model=PROFILES[0],
                        stream=stream,
                        ui_locale="en",
                        messages=[dict(role="user", content="/status")],
                    ),
                )
                self.assertEqual(reply.status_code, 200, reply.text)
                text = (
                    "".join(
                        choice["delta"].get("content") or ""
                        for line in reply.text.splitlines()
                        if line.startswith("data: {")
                        for choice in json.loads(line[6:]).get("choices", [])
                    )
                    if stream
                    else reply.json()["choices"][0]["message"]["content"]
                )
                self.assertIn("**Status**", text)
                self.assertIn("In progress", text)
                self.assertIn("Spent today: €0.00 of €1.00", text)
        places.assert_awaited_with("iris@example.test")

    async def test_a_task_in_an_ordinary_conversation_says_where(self) -> None:
        request, item = asked("/schedule a weekly note", ui_locale="en"), Interaction()
        self.assertTrue(await slash_commands.serve(request, item))
        self.assertIn("belongs to a project", item.reponse)


if __name__ == "__main__":
    unittest.main()
