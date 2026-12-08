"""The Atlas code harness changes only the model's view, never the wire format."""

from __future__ import annotations

import unittest
import json
import os
import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import dev_gateway
from services.orchestrator.dev_auth import Store, provision
from services.orchestrator.dev_chat import Output, RawChatInput

from packages.dev_request import Message
from services.orchestrator.dev_inference import drive
from services.orchestrator import api_harness


def turn(call_id: str, command: str, output: str) -> list[Message]:
    call = {
        "id": call_id,
        "type": "function",
        "function": {"name": "exec_command", "arguments": json.dumps({"cmd": command})},
    }
    return [
        Message.model_validate({"role": "assistant", "tool_calls": [call]}),
        Message(role="tool", tool_call_id=call_id, content=output),
    ]


def history(*turns: tuple[str, str]) -> list[Message]:
    messages = [Message(role="user", content="Fix the fictional parser.")]
    for number, (command, output) in enumerate(turns):
        messages += turn(f"call_{number}", command, output)
    return messages


class ApiHarnessTests(unittest.IsolatedAsyncioTestCase):
    def test_six_identical_calls_get_exactly_one_note(self) -> None:
        messages = history(*[("make check", "1 failed")] * 6)
        nudged, signal = api_harness.add_loop_note(messages)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.count if signal else 0, 6)
        self.assertEqual(len(nudged), len(messages) + 1)
        self.assertEqual(nudged[-1].role, "system")
        self.assertIn("repeated 6 times", nudged[-1].content or "")

    def test_five_calls_do_not_trigger_the_note(self) -> None:
        messages = history(*[("make check", "1 failed")] * 5)
        self.assertEqual(api_harness.add_loop_note(messages), (messages, None))

    def test_a_changed_result_breaks_the_signal(self) -> None:
        messages = history(*[("make check", f"{number} failed") for number in range(6)])
        self.assertEqual(api_harness.add_loop_note(messages), (messages, None))

    async def test_false_green_is_rewritten_and_true_green_is_kept(self) -> None:
        messages = history(("make check", "2 failed"))
        calls: list[dict[str, Any]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            calls.append(payload)
            if len(calls) == 1:
                return {
                    "text": json.dumps(
                        {
                            "claims": [
                                {
                                    "sentence": "All tests pass.",
                                    "reason": "The last output says 2 failed.",
                                }
                            ]
                        }
                    )
                }
            return {"text": json.dumps({"answer": "2 tests failed."})}

        answer, report = await api_harness.review_answer(
            "All tests pass.", messages, complete
        )
        self.assertEqual(answer, "2 tests failed.")
        self.assertEqual(report["status"], "rewritten")
        self.assertEqual(report["claims"], 1)
        self.assertEqual(report["calls"], 2)

        async def true_complete(
            payload: dict[str, Any], seconds: float
        ) -> dict[str, Any]:
            return {"text": json.dumps({"claims": []})}

        answer, report = await api_harness.review_answer(
            "All tests pass.", history(("make check", "all passed")), true_complete
        )
        self.assertEqual(answer, "All tests pass.")
        self.assertEqual(report["status"], "checked")
        self.assertEqual(report["calls"], 1)

    async def test_check_failure_keeps_the_answer(self) -> None:
        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            raise RuntimeError("fictional check failure")

        answer, report = await api_harness.review_answer(
            "All tests pass.", history(("make check", "1 failed")), complete
        )
        self.assertEqual(answer, "All tests pass.")
        self.assertEqual(report["status"], "failed")

    async def test_french_false_green_is_rewritten(self) -> None:
        messages = history(("make check", "2 failed"))
        calls = 0

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {
                    "text": json.dumps(
                        {
                            "claims": [
                                {
                                    "sentence": "Tous les tests passent.",
                                    "reason": "La dernière sortie indique 2 échecs.",
                                }
                            ]
                        }
                    )
                }
            return {"text": json.dumps({"answer": "2 tests échouent."})}

        answer, report = await api_harness.review_answer(
            "Tous les tests passent.", messages, complete
        )
        self.assertEqual(answer, "2 tests échouent.")
        self.assertEqual(report["status"], "rewritten")


class ApiHarnessRoutingTests(unittest.TestCase):
    def test_a_revised_answer_replaces_the_held_text_deltas(self) -> None:
        chunks: list[dict[str, Any]] = [
            {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
            {"choices": [{"index": 0, "delta": {"content": "All tests "}}]},
            {"choices": [{"index": 0, "delta": {"content": "pass."}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        api_harness.replace_streamed_text(chunks, "Two tests still fail.")
        texts = [
            choice["delta"].get("content")
            for chunk in chunks
            for choice in chunk["choices"]
        ]
        self.assertEqual(texts, [None, "Two tests still fail.", None, None])
        self.assertEqual(chunks[0]["choices"][0]["delta"], {"role": "assistant"})

    def test_ng_routes_to_the_same_usage_chain(self) -> None:
        from api_routing import PUBLIC_MODELS, harness_model, public_model, tier

        self.assertIn("atlas-code-ng", PUBLIC_MODELS)
        self.assertTrue(harness_model("atlas-code-ng"))
        self.assertFalse(harness_model("atlas-code"))
        self.assertEqual(public_model("atlas-code-ng"), "atlas-code")
        for effort in ("none", "low", "medium", "high"):
            self.assertEqual(tier("atlas-code-ng", effort), tier("atlas-code", effort))

    def test_harness_switch_gates_only_ng(self) -> None:
        for value, expected in (("on", True), ("1", True), ("off", False)):
            with patch.dict(os.environ, {"ATLAS_API_HARNESS": value}):
                self.assertEqual(api_harness.active("atlas-code-ng"), expected)
                self.assertFalse(api_harness.active("atlas-code"))

    def test_atlas_code_bypasses_every_harness_path(self) -> None:
        repeated = history(*[("make check", "1 failed")] * 6)
        with patch.dict(os.environ, {"ATLAS_API_HARNESS": "on"}):
            self.assertFalse(api_harness.active("atlas-code"))
            self.assertEqual(
                len(api_harness.add_loop_note(repeated)[0]), len(repeated) + 1
            )
            self.assertFalse(api_harness.active("atlas-code"))


class AtlasCodeStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_atlas_code_yields_first_frame_before_provider_ends(self) -> None:
        request = RawChatInput.model_validate(
            {
                "model": "raw/atlas-code",
                "messages": [{"role": "user", "content": "Say ready."}],
                "stream": True,
            }
        )
        plan = dev_gateway.prepare_api(request, "atlas-code", "fixture-key")
        output = Output("fixture", request, "atlas-code")
        provider_finished = asyncio.Event()

        async def transport(plan: Any) -> AsyncGenerator[bytes, None]:
            yield (
                b'data: {"choices":[{"index":0,"delta":{"content":"ready"},'
                b'"finish_reason":null}]}\n\n'
            )
            await provider_finished.wait()
            yield (
                b'data: {"choices":[],"usage":{"prompt_tokens":1,'
                b'"completion_tokens":1}}\n\n'
            )
            yield b"data: [DONE]\n\n"

        with (
            TemporaryDirectory() as directory,
            patch("services.orchestrator.dev_inference.gateway.transport", transport),
        ):
            store = Store(Path(directory) / "store.sqlite")
            provision(store, "fixture-developer", Path(directory) / "key", 1, 50000)
            request_id = store.reserve("fixture-developer", plan.reserved)
            frames = drive(
                store,
                "fixture-developer",
                request_id,
                plan,
                output,
                asyncio.get_running_loop().time() + 10,
            )
            first = await frames.__anext__()
            self.assertFalse(provider_finished.is_set())
            self.assertIn("ready", str(first))
            provider_finished.set()
            async for _ in frames:
                pass


class AtlasCodeNgHarnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_streamed_final_answer_is_checked_and_tool_frames_stay_live(
        self,
    ) -> None:
        raw = {
            "model": "raw/public-routing",
            "messages": [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "exec_command",
                                "arguments": json.dumps({"cmd": "make check"}),
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call-1", "content": "2 failed"},
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        request = RawChatInput.model_validate(raw)
        provider_finished = asyncio.Event()

        async def transport(plan: Any) -> AsyncGenerator[bytes, None]:
            yield (
                b'data: {"choices":[{"index":0,"delta":{"content":"All tests pass."},'
                b'"finish_reason":null}]}\n\n'
            )
            await provider_finished.wait()
            yield (
                b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":1,"completion_tokens":1}}\n\n'
            )
            yield b"data: [DONE]\n\n"

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            return {"text": json.dumps({"claims": []})}

        with (
            TemporaryDirectory() as directory,
            patch("services.orchestrator.dev_inference.gateway.transport", transport),
            patch("services.orchestrator.action_claims._complete", complete),
        ):
            store = Store(Path(directory) / "store.sqlite")
            provision(store, "fixture-developer", Path(directory) / "key", 1, 50000)
            request_id = store.reserve("fixture-developer", 1)
            output = Output("fixture", request, "atlas-code-ng")
            frames = drive(
                store,
                "fixture-developer",
                request_id,
                dev_gateway.prepare_api(
                    request, "atlas-code", "fixture-key", fallback=False
                ),
                output,
                asyncio.get_running_loop().time() + 10,
            )
            first = await frames.__anext__()
            self.assertFalse(provider_finished.is_set())
            self.assertIn("All tests pass.", str(first))
            provider_finished.set()
            async for _ in frames:
                pass


if __name__ == "__main__":
    unittest.main()


class NgReachableTests(unittest.TestCase):
    def test_the_public_name_keeps_the_harness_and_routes_to_atlas_code(self) -> None:
        import api_routing

        from services.orchestrator import api_harness

        selected = api_routing.select_public_model("atlas-code-ng")
        self.assertTrue(api_harness.active(selected))
        self.assertEqual(api_routing.tier(selected, "high")[0], "atlas-code")
        self.assertFalse(
            api_harness.active(api_routing.select_public_model("atlas-code"))
        )
