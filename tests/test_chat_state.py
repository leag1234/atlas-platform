"""Fictional tests for verified chat-state compaction."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from packages.chat_state import (
    ChatState,
    ChatStateEntry,
    ChatStateUpdate,
    extract_verifiable_tokens,
    merge,
)
from packages.images import VisionMessage
from packages.evidence import estimated_tokens
from packages import privacy
from services.orchestrator.model import GatewayCallError, GatewayModel
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator import chat_state


def entry(identifier: str, text: str, position: int = 0) -> ChatStateEntry:
    return ChatStateEntry(id=identifier, text=text, source_position=position)


def update(**fields: list[ChatStateEntry]) -> ChatStateUpdate:
    values: dict[str, list[ChatStateEntry]] = {
        name: [] for name in ChatState.model_fields
    }
    values.update(fields)
    return ChatStateUpdate(**values, resolved_questions=[], replace_plan=False)


class ChatStateVerificationTests(unittest.TestCase):
    def test_drops_an_entry_with_an_absent_code(self) -> None:
        previous = ChatState.empty()
        incoming = update(
            established_facts=[
                entry("valid", "The code is AB12.", position=0),
                entry("invalid", "The code is XY99.", position=0),
            ]
        )
        state, counts = merge(
            previous,
            incoming,
            {0},
            extract_verifiable_tokens("The code is AB12."),
        )
        self.assertEqual(
            [item.text for item in state.established_facts], ["The code is AB12."]
        )
        self.assertEqual(counts["entries_dropped"], 1)

    def test_merge_keeps_older_entries(self) -> None:
        previous = update(
            established_facts=[entry("old", "The code is AB12.", position=0)]
        )
        incoming = update(
            established_facts=[entry("new", "The code is CD34.", position=1)]
        )
        state, _ = merge(
            previous,
            incoming,
            {1},
            extract_verifiable_tokens("The code is AB12. The code is CD34."),
        )
        self.assertEqual([item.id for item in state.established_facts], ["old", "new"])


class ChatStateCallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        environment = {
            "ATLAS_DATA_DIR": self.directory.name,
            "ATLAS_CHAT_STATE_RETENTION_DAYS": "30",
        }
        for name in ("ATLAS_CHAT_STATE_INPUT_TOKENS", "ATLAS_CHAT_STATE_MAX_CALLS"):
            os.environ.pop(name, None)
        patcher = patch.dict("os.environ", environment)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_failure_keeps_previous_state(self) -> None:
        dropped = [{"role": "user", "content": "fictional code AB12"}]
        with patch.object(chat_state, "fast_profile", return_value="fictional-fast"):
            with patch.object(
                GatewayModel,
                "post",
                side_effect=RuntimeError("fictional failure"),
            ) as call:
                state, event = await chat_state.generate(dropped)
        call.assert_awaited_once()
        self.assertEqual(state, ChatState.empty())
        self.assertEqual(event["event"], "chat_state_update_failed")
        self.assertEqual(event["reason"], "update_failed")

    async def test_failure_reason_is_content_free_for_gateway_refusal(self) -> None:
        dropped = [{"role": "user", "content": "fictional code AB12"}]
        with patch.object(chat_state, "fast_profile", return_value="fictional-fast"):
            with patch.object(
                GatewayModel,
                "post",
                side_effect=GatewayCallError("context_limit", 413),
            ):
                _, event = await chat_state.generate(dropped)
        self.assertEqual(event["reason"], "gateway_context_limit")

    async def test_failure_reason_is_content_free_for_timeout(self) -> None:
        dropped = [{"role": "user", "content": "fictional code AB12"}]
        with patch.object(chat_state, "fast_profile", return_value="fictional-fast"):
            with patch.object(
                GatewayModel, "post", side_effect=TimeoutError("timeout")
            ):
                _, event = await chat_state.generate(dropped)
        self.assertEqual(event["reason"], "timeout")

    async def test_invalid_output_is_isolated_and_logged(self) -> None:
        dropped = [{"role": "user", "content": "fictional code AB12"}]
        with patch.object(chat_state, "fast_profile", return_value="fictional-fast"):
            with patch.object(GatewayModel, "post", return_value={"text": "not-json"}):
                state, event = await chat_state.generate(dropped)
        self.assertEqual(state, ChatState.empty())
        self.assertEqual(event["reason"], "chat_state_json_object_required")

    async def test_cache_read_failure_continues_with_a_model_call(self) -> None:
        dropped = [{"role": "user", "content": "fictional code AB12"}]
        result = {"text": json.dumps(update().model_dump()), "cost_eur": "0"}
        with patch.object(chat_state, "fast_profile", return_value="fictional-fast"):
            with patch.object(chat_state, "_read", side_effect=OSError("cache")):
                with patch.object(GatewayModel, "post", return_value=result) as call:
                    state, event = await chat_state.generate(dropped)
        call.assert_awaited_once()
        self.assertEqual(event["event"], "chat_state_updated")
        self.assertEqual(state, ChatState.empty())

    async def test_cache_read_failure_is_treated_as_a_miss(self) -> None:
        dropped = [
            {"role": "user", "content": "fictional code AB12"},
            {"role": "user", "content": "fictional code CD34"},
        ]
        first = {
            "text": json.dumps(
                update(
                    established_facts=[entry("first", "fictional code AB12", 0)]
                ).model_dump()
            ),
            "cost_eur": "0.01",
        }
        second = {
            "text": json.dumps(
                update(
                    established_facts=[entry("second", "fictional code CD34", 0)]
                ).model_dump()
            ),
            "cost_eur": "0.01",
        }
        with patch.dict(os.environ, {"ATLAS_CHAT_STATE_INPUT_TOKENS": "13"}):
            with patch.object(
                chat_state, "fast_profile", return_value="fictional-fast"
            ):
                with patch.object(GatewayModel, "post", return_value=first):
                    await chat_state.generate(dropped)
                with patch.object(
                    chat_state, "_read", side_effect=OSError("cache")
                ) as reads:
                    with patch.object(
                        GatewayModel, "post", return_value=second
                    ) as call:
                        state, event = await chat_state.generate(dropped)
        self.assertEqual(reads.call_count, 3)
        self.assertEqual(call.await_count, 2)
        self.assertEqual(
            [item.text for item in state.established_facts],
            ["fictional code CD34"],
        )
        self.assertEqual(event["event"], "chat_state_updated")

    async def test_cache_write_failure_keeps_the_merged_state(self) -> None:
        dropped = [{"role": "user", "content": "fictional code AB12"}]
        result = {
            "text": json.dumps(
                update(
                    established_facts=[entry("fact", "fictional code AB12", 0)]
                ).model_dump()
            ),
            "cost_eur": "0",
        }
        with patch.object(chat_state, "fast_profile", return_value="fictional-fast"):
            with patch.object(chat_state, "_write", side_effect=OSError("cache")):
                with patch.object(GatewayModel, "post", return_value=result):
                    state, event = await chat_state.generate(dropped)
        self.assertEqual(
            [item.text for item in state.established_facts], ["fictional code AB12"]
        )
        self.assertEqual(event["event"], "chat_state_updated")

    async def test_apply_continues_when_the_state_writer_fails(self) -> None:
        payload = ChatRequest(
            messages=[
                VisionMessage(role="user", content="fictional first task"),
                VisionMessage(role="user", content="fictional recent turn"),
            ]
        )
        payload.__dict__["chat_state_dropped"] = [
            {"role": "user", "content": "fictional dropped code AB12"}
        ]
        with patch.object(
            chat_state, "generate", side_effect=RuntimeError("fictional failure")
        ):
            await chat_state.apply(payload)
        self.assertEqual(len(payload.messages), 2)

    async def test_apply_continues_when_rendering_fails(self) -> None:
        payload = ChatRequest(
            messages=[
                VisionMessage(role="user", content="fictional first task"),
                VisionMessage(role="user", content="fictional recent turn"),
            ]
        )
        payload.__dict__["chat_state_dropped"] = [
            {"role": "user", "content": "fictional dropped code AB12"}
        ]
        with patch.object(chat_state, "generate", return_value=(ChatState.empty(), {})):
            with patch.object(chat_state, "render", side_effect=RuntimeError("render")):
                with self.assertLogs("atlas.chat_state", level="WARNING") as logs:
                    await chat_state.apply(payload)
        event = json.loads(logs.output[0].split(":", 2)[2])
        self.assertEqual(event["event"], "chat_state_update_failed")
        self.assertEqual(event["reason"], "update_failed")
        self.assertEqual(len(payload.messages), 2)

    async def test_apply_continues_when_message_insertion_fails(self) -> None:
        payload = ChatRequest(
            messages=[
                VisionMessage(role="user", content="fictional first task"),
                VisionMessage(role="user", content="fictional recent turn"),
            ]
        )
        payload.__dict__["chat_state_dropped"] = [
            {"role": "user", "content": "fictional dropped code AB12"}
        ]
        state = update(
            established_facts=[entry("fact", "fictional dropped code AB12", 0)]
        )
        with patch.object(chat_state, "generate", return_value=(state, {})):
            with patch.object(
                VisionMessage,
                "model_validate",
                side_effect=RuntimeError("validation"),
            ):
                with self.assertLogs("atlas.chat_state", level="WARNING") as logs:
                    await chat_state.apply(payload)
        event = json.loads(logs.output[0].split(":", 2)[2])
        self.assertEqual(event["event"], "chat_state_update_failed")
        self.assertEqual(event["reason"], "update_failed")
        self.assertEqual(len(payload.messages), 2)

    async def test_failure_after_one_piece_keeps_progress_and_previous_state(
        self,
    ) -> None:
        dropped = [
            {"role": "user", "content": "fictional code AB12"},
            {"role": "user", "content": "fictional code CD34 EF56 GH78 IJ90 KL12"},
        ]
        first = {
            "text": json.dumps(
                update(
                    established_facts=[entry("first", "fictional code AB12", 0)]
                ).model_dump()
            ),
            "cost_eur": "0.01",
        }
        with patch.dict(
            os.environ,
            {"ATLAS_CHAT_STATE_INPUT_TOKENS": "13", "ATLAS_CHAT_STATE_MAX_CALLS": "4"},
        ):
            with patch.object(
                chat_state, "fast_profile", return_value="fictional-fast"
            ):
                with patch.object(
                    GatewayModel,
                    "post",
                    side_effect=[first, RuntimeError("fictional failure")],
                ) as call:
                    state, event = await chat_state.generate(dropped)
        self.assertEqual(call.await_count, 2)
        self.assertEqual(
            [item.text for item in state.established_facts], ["fictional code AB12"]
        )
        self.assertEqual(event["event"], "chat_state_update_failed")
        self.assertEqual(event["pieces_processed"], 1)
        self.assertEqual(event["pieces_pending"], 1)

    async def test_call_cap_leaves_pending_pieces_for_the_next_turn(self) -> None:
        dropped = [
            {"role": "user", "content": f"fictional code {code}"}
            for code in ("AB12", "CD34", "EF56", "GH78", "IJ90")
        ]
        result = {"text": json.dumps(update().model_dump()), "cost_eur": "0"}
        with patch.dict(
            os.environ,
            {"ATLAS_CHAT_STATE_INPUT_TOKENS": "13", "ATLAS_CHAT_STATE_MAX_CALLS": "2"},
        ):
            with patch.object(
                chat_state, "fast_profile", return_value="fictional-fast"
            ):
                with patch.object(GatewayModel, "post", return_value=result) as call:
                    _, event = await chat_state.generate(dropped)
        self.assertEqual(call.await_count, 2)
        self.assertEqual(event["event"], "chat_state_updated")
        self.assertEqual(event["pieces_processed"], 2)
        self.assertEqual(event["pieces_pending"], 3)

    async def test_cache_keeps_piece_progress_and_skips_processed_calls(self) -> None:
        dropped = [
            {"role": "user", "content": "fictional code AB12"},
            {"role": "user", "content": "fictional code CD34"},
        ]
        first = {
            "text": json.dumps(
                update(
                    established_facts=[entry("first", "fictional code AB12", 0)]
                ).model_dump()
            ),
            "cost_eur": "0.01",
        }
        second = {
            "text": json.dumps(
                update(
                    established_facts=[entry("second", "fictional code CD34", 0)]
                ).model_dump()
            ),
            "cost_eur": "0.01",
        }
        with patch.dict(os.environ, {"ATLAS_CHAT_STATE_INPUT_TOKENS": "13"}):
            with patch.object(
                chat_state, "fast_profile", return_value="fictional-fast"
            ):
                with patch.object(
                    GatewayModel, "post", side_effect=[first, second]
                ) as first_run:
                    first_state, first_event = await chat_state.generate(dropped)
                with patch.object(GatewayModel, "post") as second_run:
                    second_state, second_event = await chat_state.generate(dropped)
        self.assertEqual(first_run.await_count, 2)
        second_run.assert_not_awaited()
        self.assertEqual(first_state, second_state)
        self.assertEqual(first_event["pieces_pending"], 0)
        self.assertEqual(second_event["cache"], "hit")

    async def test_cache_hit_makes_no_model_call(self) -> None:
        dropped = [{"role": "user", "content": "fictional code AB12"}]
        result = {
            "text": json.dumps(
                update(
                    established_facts=[entry("fact", "fictional code AB12", 0)]
                ).model_dump()
            ),
            "cost_eur": "0.01",
        }
        with patch.object(chat_state, "fast_profile", return_value="fictional-fast"):
            with patch.object(GatewayModel, "post", return_value=result) as first:
                first_state, first_event = await chat_state.generate(dropped)
            with patch.object(GatewayModel, "post") as second:
                second_state, second_event = await chat_state.generate(dropped)
        first.assert_awaited_once()
        second.assert_not_awaited()
        self.assertEqual(first_state, second_state)
        self.assertEqual(first_event["cache"], "miss")
        self.assertEqual(second_event["cache"], "hit")

    async def test_strict_privacy_uses_owned_profile_only(self) -> None:
        dropped = [{"role": "user", "content": "fictional code AB12"}]
        result = {"text": json.dumps(update().model_dump()), "cost_eur": "0"}
        with patch.object(privacy, "owned_only", return_value=True):
            with patch.object(
                chat_state, "fast_profile", return_value="fictional-fast"
            ):
                with patch.object(GatewayModel, "post", return_value=result) as call:
                    await chat_state.generate(dropped)
        assert call.await_args is not None
        payload = call.await_args.args[1]
        self.assertEqual(payload["privacy"], "strict")
        self.assertFalse(payload["start_owned"])


class ChatStateSwitchTests(unittest.TestCase):
    def test_switch_off_leaves_compaction_unchanged(self) -> None:
        from packages.chat_context import compact_messages

        messages = [
            {"role": "user", "content": "fictional first task"},
            *[
                {"role": "user", "content": f"fictional turn {index}"}
                for index in range(100)
            ],
        ]
        with patch.dict(os.environ, {"ATLAS_CHAT_STATE": "off"}):
            result, metadata = compact_messages(messages, 100_000)
        self.assertEqual(result[0], messages[0])
        self.assertEqual(metadata["dropped_indices"], list(range(1, 10)))

    def test_compaction_event_logs_only_the_dropped_count(self) -> None:
        from packages.chat_context import compact_messages

        messages = [
            {"role": "user", "content": "fictional first task"},
            {"role": "assistant", "content": "fictional answer"},
            {"role": "user", "content": "fictional recent turn"},
        ]
        with patch.dict(
            "os.environ",
            {"ATLAS_CONTEXT_RECENT_TURNS": "1", "ATLAS_CONTEXT_RECENT_TOKENS": "1"},
        ):
            with self.assertLogs("atlas.chat_context", level="WARNING") as logs:
                compact_messages(messages, 100_000, downstream_max_messages=1)
        event = json.loads(logs.output[0].split(":", 2)[2])
        self.assertEqual(event["dropped_indices"], 2)
        self.assertIsInstance(event["dropped_indices"], int)

    def test_bounded_pieces_are_oldest_first_and_split_long_messages(self) -> None:
        dropped = [
            {"role": "user", "content": "fictional code AB12"},
            {"role": "user", "content": "fictional record 12345 67890"},
            {"role": "user", "content": "fictional code CD34"},
        ]
        pieces = chat_state.bounded_pieces(dropped, maximum=20)
        self.assertEqual(pieces[0][0]["content"], dropped[0]["content"])
        self.assertEqual(len(pieces), 3)
        self.assertLessEqual(estimated_tokens(pieces[1][0]["content"]), 20)
        self.assertEqual(pieces[2][0]["content"], dropped[2]["content"])

    def test_state_switch_is_available_for_measurement_accounts(self) -> None:
        from services.orchestrator import experiments

        with patch.dict(
            os.environ,
            {"ATLAS_EXPERIMENT_ACCOUNTS": "measure-fictional@example.invalid"},
        ):
            applied = experiments.bind(
                "ATLAS_CHAT_STATE=on", ("measure-fictional@example.invalid",)
            )
            self.assertEqual(experiments.switch("ATLAS_CHAT_STATE", "off"), "on")
            self.assertIn("ATLAS_CHAT_STATE=on", applied)
            experiments.reset()

    def test_recall_switch_is_available_for_measurement_accounts(self) -> None:
        from services.orchestrator import experiments

        with patch.dict(
            os.environ,
            {"ATLAS_EXPERIMENT_ACCOUNTS": "measure-fictional@example.invalid"},
        ):
            applied = experiments.bind(
                "ATLAS_CHAT_RECALL=on", ("measure-fictional@example.invalid",)
            )
            self.assertEqual(experiments.switch("ATLAS_CHAT_RECALL", "off"), "on")
            self.assertIn("ATLAS_CHAT_RECALL=on", applied)
            experiments.reset()

    def test_state_message_is_inserted_after_first_user_message(self) -> None:
        payload = ChatRequest(
            messages=[
                VisionMessage(role="user", content="fictional first task"),
                VisionMessage(role="user", content="fictional recent turn"),
            ]
        )
        payload.__dict__["chat_state_dropped"] = [
            {"role": "user", "content": "fictional dropped code AB12"}
        ]
        state = update(
            established_facts=[entry("fact", "fictional dropped code AB12", 0)]
        )
        with patch.object(chat_state, "generate", return_value=(state, {})):
            asyncio.run(chat_state.apply(payload))
        self.assertEqual(payload.messages[0].role, "user")
        self.assertEqual(payload.messages[1].role, "system")
        self.assertIn("Condensed record of earlier turns", payload.messages[1].text)
        self.assertIn("fictional dropped code AB12", payload.messages[1].text)
        self.assertEqual(payload.messages[2].text, "fictional recent turn")

    def test_long_context_case_stays_within_the_downstream_message_bound(self) -> None:
        from packages.chat_context import compact_messages, token_budget
        from packages.profiles import context_window, default_profile
        from tools.long_context_bench.generate import generate_cases

        case = generate_cases([100000], 1, 11)[0]
        window = context_window(default_profile())
        messages, compaction = compact_messages(
            case.messages,
            window,
            token_budget_override=max(
                1, token_budget(window) - chat_state.STATE_TOKEN_BUDGET
            ),
            downstream_max_messages=91,
        )
        payload = ChatRequest.model_validate({"messages": messages})
        payload.__dict__["chat_state_dropped"] = [
            case.messages[index] for index in compaction["dropped_indices"]
        ]
        state = update(
            established_facts=[entry("fact", "fictional dropped code AB12", 0)]
        )
        with patch.object(chat_state, "generate", return_value=(state, {})):
            asyncio.run(chat_state.apply(payload))
        self.assertLessEqual(len(payload.messages), 92)

    def test_long_context_case_answers_with_state_enabled(self) -> None:
        from fastapi.testclient import TestClient
        from services.orchestrator.chat_api import app
        from tools.long_context_bench.generate import generate_cases

        case = generate_cases([100000], 1, 11)[0]
        with tempfile.TemporaryDirectory() as root:
            environment = {
                "ATLAS_CHAT_CONTEXT": "on",
                "ATLAS_CHAT_STATE": "on",
                "ATLAS_DATA_DIR": root,
                "ATLAS_INTERACTION_DIR": str(Path(root) / "journal"),
                "ATLAS_IMAGE_DIR": str(Path(root) / "images"),
                "ATLAS_PUBLIC_URL": "http://testserver",
                "ATLAS_PORT_BASE": "19001",
                "ATLAS_STABLE": "0",
                "ATLAS_TERMINAL_ENABLED": "0",
                "ATLAS_EXTENDED_ENABLED": "0",
            }
            with (
                patch.dict(os.environ, environment),
                patch.object(
                    chat_state,
                    "generate",
                    new=AsyncMock(
                        return_value=(
                            update(
                                established_facts=[
                                    entry("fact", "fictional dropped code AB12", 0)
                                ]
                            ),
                            {},
                        )
                    ),
                ) as state_call,
                patch(
                    "services.orchestrator.chat_api.process_request",
                    side_effect=self.answer,
                ) as turn_call,
                TestClient(app) as client,
            ):
                response = client.post(
                    "/v1/chat/completions",
                    json={"messages": case.messages, "stream": False},
                )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                response.json()["choices"][0]["message"]["content"],
                "fictional answer",
            )
            state_call.assert_awaited_once()
            sent = turn_call.call_args.args[0].messages
            self.assertLessEqual(len(sent), 92)
            # The recent turns are sent, never the dropped ones in their place.
            self.assertEqual(sent[-1].content, case.messages[-1]["content"])
            self.assertEqual(sent[0].content, case.messages[0]["content"])

    def test_ordinary_chat_with_both_switches_off_answers(self) -> None:
        from fastapi.testclient import TestClient
        from services.orchestrator.chat_api import app

        messages = [
            {"role": "user", "content": "fictional question about a garden shed"},
            {"role": "assistant", "content": "fictional answer"},
            {"role": "user", "content": "fictional follow-up"},
        ]
        with tempfile.TemporaryDirectory() as root:
            environment = {
                "ATLAS_CHAT_CONTEXT": "off",
                "ATLAS_CHAT_STATE": "off",
                "ATLAS_CHAT_RECALL": "off",
                "ATLAS_DATA_DIR": root,
                "ATLAS_INTERACTION_DIR": str(Path(root) / "journal"),
                "ATLAS_IMAGE_DIR": str(Path(root) / "images"),
                "ATLAS_PUBLIC_URL": "http://testserver",
                "ATLAS_PORT_BASE": "19001",
                "ATLAS_STABLE": "0",
                "ATLAS_TERMINAL_ENABLED": "0",
                "ATLAS_EXTENDED_ENABLED": "0",
            }
            with (
                patch.dict(os.environ, environment),
                patch(
                    "services.orchestrator.chat_api.process_request",
                    side_effect=self.answer,
                ) as turn_call,
                TestClient(app) as client,
            ):
                response = client.post(
                    "/v1/chat/completions", json={"messages": messages, "stream": False}
                )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(len(turn_call.call_args.args[0].messages), 3)
            self.assertIsNone(
                turn_call.call_args.args[0].__dict__.get("chat_state_dropped")
            )
            self.assertIsNone(
                turn_call.call_args.args[0].__dict__.get("chat_recall_messages")
            )

    def test_recall_keeps_original_messages_when_context_drops_turns(self) -> None:
        from fastapi.testclient import TestClient
        from services.orchestrator.chat_api import app
        from tools.long_context_bench.generate import generate_cases

        case = generate_cases([100000], 1, 11)[0]
        with tempfile.TemporaryDirectory() as root:
            environment = {
                "ATLAS_CHAT_CONTEXT": "on",
                "ATLAS_CHAT_STATE": "off",
                "ATLAS_CHAT_RECALL": "on",
                "ATLAS_DATA_DIR": root,
                "ATLAS_INTERACTION_DIR": str(Path(root) / "journal"),
                "ATLAS_IMAGE_DIR": str(Path(root) / "images"),
                "ATLAS_PUBLIC_URL": "http://testserver",
                "ATLAS_PORT_BASE": "19001",
                "ATLAS_STABLE": "0",
                "ATLAS_TERMINAL_ENABLED": "0",
                "ATLAS_EXTENDED_ENABLED": "0",
            }
            with (
                patch.dict(os.environ, environment),
                patch(
                    "services.orchestrator.chat_api.process_request",
                    side_effect=self.answer,
                ) as turn_call,
                TestClient(app) as client,
            ):
                response = client.post(
                    "/v1/chat/completions",
                    json={"messages": case.messages, "stream": False},
                )
            self.assertEqual(response.status_code, 200, response.text)
            payload = turn_call.call_args.args[0]
            self.assertEqual(
                payload.__dict__.get("chat_recall_messages"), case.messages
            )
            self.assertLess(len(payload.messages), len(case.messages))

    def test_recall_off_leaves_compacted_payload_unchanged(self) -> None:
        from fastapi.testclient import TestClient
        from services.orchestrator.chat_api import app
        from tools.long_context_bench.generate import generate_cases

        case = generate_cases([100000], 1, 11)[0]
        with tempfile.TemporaryDirectory() as root:
            environment = {
                "ATLAS_CHAT_CONTEXT": "on",
                "ATLAS_CHAT_STATE": "off",
                "ATLAS_CHAT_RECALL": "off",
                "ATLAS_DATA_DIR": root,
                "ATLAS_INTERACTION_DIR": str(Path(root) / "journal"),
                "ATLAS_IMAGE_DIR": str(Path(root) / "images"),
                "ATLAS_PUBLIC_URL": "http://testserver",
                "ATLAS_PORT_BASE": "19001",
                "ATLAS_STABLE": "0",
                "ATLAS_TERMINAL_ENABLED": "0",
                "ATLAS_EXTENDED_ENABLED": "0",
            }
            with (
                patch.dict(os.environ, environment),
                patch(
                    "services.orchestrator.chat_api.process_request",
                    side_effect=self.answer,
                ) as turn_call,
                TestClient(app) as client,
            ):
                response = client.post(
                    "/v1/chat/completions",
                    json={"messages": case.messages, "stream": False},
                )
            self.assertEqual(response.status_code, 200, response.text)
            payload = turn_call.call_args.args[0]
            self.assertIsNone(payload.__dict__.get("chat_recall_messages"))
            self.assertLess(len(payload.messages), len(case.messages))

    def test_recall_is_not_offered_without_compaction(self) -> None:
        from fastapi.testclient import TestClient
        from services.orchestrator.chat_api import app

        messages = [
            {"role": "user", "content": "fictional question about a garden shed"},
            {"role": "assistant", "content": "fictional answer"},
            {"role": "user", "content": "fictional follow-up"},
        ]
        with tempfile.TemporaryDirectory() as root:
            environment = {
                "ATLAS_CHAT_CONTEXT": "on",
                "ATLAS_CHAT_STATE": "off",
                "ATLAS_CHAT_RECALL": "on",
                "ATLAS_DATA_DIR": root,
                "ATLAS_INTERACTION_DIR": str(Path(root) / "journal"),
                "ATLAS_IMAGE_DIR": str(Path(root) / "images"),
                "ATLAS_PUBLIC_URL": "http://testserver",
                "ATLAS_PORT_BASE": "19001",
                "ATLAS_STABLE": "0",
                "ATLAS_TERMINAL_ENABLED": "0",
                "ATLAS_EXTENDED_ENABLED": "0",
            }
            with (
                patch.dict(os.environ, environment),
                patch(
                    "services.orchestrator.chat_api.process_request",
                    side_effect=self.answer,
                ) as turn_call,
                TestClient(app) as client,
            ):
                response = client.post(
                    "/v1/chat/completions", json={"messages": messages, "stream": False}
                )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIsNone(
                turn_call.call_args.args[0].__dict__.get("chat_recall_messages")
            )

    @staticmethod
    def answer(payload: ChatRequest, item: Any) -> None:
        item.reponse = "fictional answer"
        item.state = "done"


if __name__ == "__main__":
    unittest.main()
