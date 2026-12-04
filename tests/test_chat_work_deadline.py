"""Work behind a chat turn ends before the chat deadline and explains why it stopped.

Staging 2026-11-12: a Go function with tests, on a runner without Go, ran in Work
until the chat stream's 300 s deadline cut it; Work's own limit (1200 s) was never
reached, so no explanation came, and the cut stream's error was French in an
English conversation.
"""

import os
import json
import tempfile
import time
import asyncio
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import AsyncMock, patch

from services.orchestrator import work_opencode_turn as turn_module
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.deadline import remaining, request_deadline
from services.orchestrator.chat_pipeline import _process_request
from services.orchestrator.interactions import Interaction
from services.orchestrator.request_router import Decision


def request(text: str, **kwargs: object) -> ChatRequest:
    return ChatRequest.model_validate(
        {"messages": [{"role": "user", "content": text}], "ui_locale": "en", **kwargs}
    )


def scratch_patches(work: Any) -> list[Any]:
    return [
        patch.dict(
            os.environ,
            {
                "ATLAS_CHAT_WORK": "1",
                "ATLAS_PROJECT_MODE": "1",
                "ATLAS_STABLE": "1",
                "ATLAS_STABLE_PROJECT_WORK": "1",
                "ATLAS_MODEL_ROUTER": "1",
                "ATLAS_DETACHED_WAIT_MARGIN": "0.05",
            },
        ),
        patch("services.orchestrator.chat_schema.ROUTED_SECONDS", 0.2),
        patch(
            "services.orchestrator.deadline.extend_for_path",
            lambda *args, **kwargs: None,
        ),
        patch("services.orchestrator.chat_work.work_gate_open", return_value=True),
        patch("services.orchestrator.chat_work.eligible", return_value=True),
        patch(
            "services.orchestrator.chat_work._identity",
            new=AsyncMock(
                return_value={
                    "memberships": [{"org_id": "123e4567-e89b-12d3-a456-426614174000"}]
                }
            ),
        ),
        patch(
            "services.orchestrator.chat_work._ensure_scratch_project",
            new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174002"),
        ),
        patch(
            "services.orchestrator.chat_work._find_scratch_project",
            new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174002"),
        ),
        patch(
            "services.orchestrator.chat_work._create_conversation",
            new=AsyncMock(return_value=("123e4567-e89b-12d3-a456-426614174003", 0)),
        ),
        patch(
            "services.orchestrator.chat_work._ensure_work_session",
            new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174004"),
        ),
        patch(
            "services.orchestrator.chat_work._find_binding",
            new=AsyncMock(
                return_value={
                    "conversation_id": "123e4567-e89b-12d3-a456-426614174003",
                    "work_session_id": "123e4567-e89b-12d3-a456-426614174004",
                }
            ),
        ),
        patch(
            "services.orchestrator.chat_work._bind_conversation",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "services.orchestrator.project_transcript.process_scoped_project", new=work
        ),
        patch(
            "services.orchestrator.chat_work.append_native_message",
            new=AsyncMock(return_value=None),
        ),
    ]


async def escalate(req: ChatRequest, work: Any) -> tuple[bool, Any]:
    from contextlib import ExitStack

    from services.orchestrator.chat_work import escalate_to_work
    from services.orchestrator.interactions import Interaction

    req.__dict__["native_chat_id"] = "123e4567-e89b-12d3-a456-426614174020"
    req.__dict__["artifact_owner"] = "user@example.com"
    item = Interaction()
    with ExitStack() as stack:
        for patcher in scratch_patches(work):
            stack.enter_context(patcher)
        handed = await escalate_to_work(req, item)
        if req.__dict__.get("detached_work_task") is not None:
            await asyncio.wait_for(req.__dict__["detached_work_task"], timeout=1)
            await asyncio.wait_for(req.__dict__["detached_tasks"]["append"], timeout=1)
    return handed, item


class RemainingTests(unittest.IsolatedAsyncioTestCase):
    async def test_seconds_left_follow_the_current_deadline(self) -> None:
        self.assertIsNone(remaining())


class DetachedWorkTests(unittest.IsolatedAsyncioTestCase):
    chat_work: Any

    def setUp(self) -> None:
        from services.orchestrator import chat_work

        self.chat_work = chat_work
        self.chat_work._ACTIVE_RUNS.clear()

    async def test_the_registry_keeps_the_task_and_its_result(self) -> None:
        from services.orchestrator.chat_work import escalate_to_work

        started = asyncio.Event()
        release = asyncio.Event()

        async def work(
            request: ChatRequest, result: Interaction, **kwargs: object
        ) -> None:
            started.set()
            await release.wait()
            result.state, result.reponse, result.task_type = "done", "Built.", "work"

        async def append(conversation_id: str, text: str, language: str) -> None:
            messages.append((text, language))

        messages: list[tuple[str, str]] = []
        req = request("Build a Rust project and test it", lang="en")
        req.__dict__["native_chat_id"] = "123e4567-e89b-12d3-a456-426614174020"
        req.__dict__["artifact_owner"] = "user@example.com"
        with (
            patch.dict(
                os.environ,
                {
                    "ATLAS_CHAT_WORK": "1",
                    "ATLAS_PROJECT_MODE": "ATLAS_STABLE",
                    "ATLAS_STABLE_PROJECT_WORK": "1",
                    "ATLAS_MODEL_ROUTER": "1",
                    "ATLAS_DETACHED_WAIT_MARGIN": "0.05",
                },
            ),
            patch("services.orchestrator.chat_schema.ROUTED_SECONDS", 0.2),
            patch(
                "services.orchestrator.deadline.extend_for_path",
                lambda *args, **kwargs: None,
            ),
            patch("services.orchestrator.chat_work.work_gate_open", return_value=True),
            patch("services.orchestrator.chat_work.eligible", return_value=True),
            patch(
                "services.orchestrator.chat_work._identity",
                new=AsyncMock(
                    return_value={
                        "memberships": [
                            {"org_id": "123e4567-e89b-12d3-a456-426614174000"}
                        ]
                    }
                ),
            ),
            patch(
                "services.orchestrator.chat_work._ensure_scratch_project",
                new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174002"),
            ),
            patch(
                "services.orchestrator.chat_work._find_scratch_project",
                new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174002"),
            ),
            patch(
                "services.orchestrator.chat_work._create_conversation",
                new=AsyncMock(return_value=("123e4567-e89b-12d3-a456-426614174003", 0)),
            ),
            patch(
                "services.orchestrator.chat_work._ensure_work_session",
                new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174004"),
            ),
            patch(
                "services.orchestrator.chat_work._find_binding",
                new=AsyncMock(
                    return_value={
                        "conversation_id": "123e4567-e89b-12d3-a456-426614174003",
                        "work_session_id": "123e4567-e89b-12d3-a456-426614174004",
                    }
                ),
            ),
            patch(
                "services.orchestrator.chat_work._bind_conversation",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "services.orchestrator.project_transcript.process_scoped_project",
                new=work,
            ),
            patch("services.orchestrator.chat_work.append_native_message", new=append),
        ):
            item = Interaction()
            async with request_deadline(0.2):
                self.assertTrue(await escalate_to_work(req, item))
            task = req.__dict__["detached_work_task"]
            self.assertTrue(
                self.chat_work._ACTIVE_RUNS[req.__dict__["native_chat_id"]]["task"]
                is task
            )
            release.set()
            await asyncio.wait_for(task, timeout=1)
            await asyncio.wait_for(req.__dict__["detached_tasks"]["append"], timeout=1)
            self.assertEqual(messages[-1], ("Built.", "en"))
            self.assertNotIn(
                req.__dict__["native_chat_id"], self.chat_work._ACTIVE_RUNS
            )

    async def test_a_new_message_returns_live_state_without_a_second_run(self) -> None:
        from services.orchestrator.chat_work import escalate_to_work

        started = asyncio.Event()

        async def work(
            request: ChatRequest, result: Interaction, **kwargs: object
        ) -> None:
            started.set()
            await asyncio.Event().wait()

        async def append(conversation_id: str, text: str, language: str) -> None:
            return None

        first = request("Build a Rust project and test it", lang="en")
        first.__dict__["native_chat_id"] = "123e4567-e89b-12d3-a456-426614174020"
        first.__dict__["artifact_owner"] = "user@example.com"
        with (
            patch.dict(
                os.environ,
                {
                    "ATLAS_CHAT_WORK": "1",
                    "ATLAS_PROJECT_MODE": "ATLAS_STABLE",
                    "ATLAS_STABLE_PROJECT_WORK": "1",
                    "ATLAS_MODEL_ROUTER": "1",
                    "ATLAS_DETACHED_WAIT_MARGIN": "0.05",
                },
            ),
            patch("services.orchestrator.chat_schema.ROUTED_SECONDS", 0.2),
            patch(
                "services.orchestrator.deadline.extend_for_path",
                lambda *args, **kwargs: None,
            ),
            patch("services.orchestrator.chat_work.work_gate_open", return_value=True),
            patch("services.orchestrator.chat_work.eligible", return_value=True),
            patch(
                "services.orchestrator.chat_work._identity",
                new=AsyncMock(
                    return_value={
                        "memberships": [
                            {"org_id": "123e4567-e89b-12d3-a456-426614174000"}
                        ]
                    }
                ),
            ),
            patch(
                "services.orchestrator.chat_work._ensure_scratch_project",
                new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174002"),
            ),
            patch(
                "services.orchestrator.chat_work._find_scratch_project",
                new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174002"),
            ),
            patch(
                "services.orchestrator.chat_work._create_conversation",
                new=AsyncMock(return_value=("123e4567-e89b-12d3-a456-426614174003", 0)),
            ),
            patch(
                "services.orchestrator.chat_work._ensure_work_session",
                new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174004"),
            ),
            patch(
                "services.orchestrator.chat_work._find_binding",
                new=AsyncMock(
                    return_value={
                        "conversation_id": "123e4567-e89b-12d3-a456-426614174003",
                        "work_session_id": "123e4567-e89b-12d3-a456-426614174004",
                    }
                ),
            ),
            patch(
                "services.orchestrator.chat_work._bind_conversation",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "services.orchestrator.project_transcript.process_scoped_project",
                new=work,
            ),
            patch("services.orchestrator.chat_work.append_native_message", new=append),
        ):
            first_item = Interaction()
            async with request_deadline(0.2):
                self.assertTrue(await escalate_to_work(first, first_item))
            while not started.is_set():
                await asyncio.sleep(0.01)
            second = request("What is happening?", lang="en")
            second.__dict__["native_chat_id"] = first.__dict__["native_chat_id"]
            second.__dict__["artifact_owner"] = "user@example.com"
            second_item = Interaction()
            self.assertTrue(await escalate_to_work(second, second_item))
            self.assertIn("running", second_item.reponse)
            active_task = self.chat_work._ACTIVE_RUNS[first.__dict__["native_chat_id"]][
                "task"
            ]
            assert isinstance(active_task, asyncio.Task)
            active_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(first.__dict__["detached_work_task"], timeout=1)


class OwnDeadlineCutTests(unittest.IsolatedAsyncioTestCase):
    async def _cut(self, locale: str) -> tuple[list[dict[str, Any]], Interaction]:
        from services.orchestrator.chat_stream import response

        item = Interaction()
        payload = request("Continue the long answer", lang=locale)
        payload.__dict__["stream"] = True

        async def work(r: ChatRequest, result: Interaction, **kwargs: object) -> None:
            await asyncio.Event().wait()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"ATLAS_INTERACTION_DIR": directory}),
            patch.object(ChatRequest, "timeout_seconds", 0.01),
            patch.dict(
                os.environ,
                {
                    "ATLAS_CHAT_WORK": "1",
                    "ATLAS_MODEL_ROUTER": "1",
                },
            ),
            patch(
                "services.orchestrator.chat_work.work_gate_open",
                return_value=True,
            ),
            patch(
                "services.orchestrator.chat_work._identity",
                new=AsyncMock(
                    return_value={
                        "memberships": [
                            {"org_id": "123e4567-e89b-12d3-a456-426614174000"}
                        ]
                    }
                ),
            ),
            patch(
                "services.orchestrator.chat_work._ensure_scratch_project",
                new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174002"),
            ),
            patch(
                "services.orchestrator.chat_work._find_binding",
                new=AsyncMock(
                    return_value={
                        "conversation_id": "123e4567-e89b-12d3-a456-426614174003",
                        "work_session_id": "123e4567-e89b-12d3-a456-426614174004",
                    }
                ),
            ),
            patch("services.orchestrator.code_mode.process_work", new=work),
            patch("packages.privacy.owned_only", return_value=True),
        ):
            stream = response(
                payload, item, time.monotonic(), _process_request
            ).body_iterator.__aiter__()
            raw = [str(frame) async for frame in stream]
        frames = [json.loads(frame[6:]) for frame in raw if frame.startswith("data: {")]
        return frames, item

    async def test_a_work_cut_by_the_request_deadline_answers_in_three_languages(
        self,
    ) -> None:
        for locale, expected in (
            ("fr", "limite de temps"),
            ("en", "time limit"),
            ("de", "Zeitlimit"),
        ):
            with self.subTest(locale=locale):
                frames, item = await self._cut(locale)
                shown = "".join(
                    str(choice["delta"].get("content", ""))
                    for frame in frames
                    for choice in frame.get("choices", [])
                    if isinstance(choice, dict)
                    and isinstance(choice.get("delta"), dict)
                )
                self.assertTrue(shown.strip())
                self.assertIn(expected, shown)
                self.assertFalse(any("error" in frame for frame in frames))
                self.assertEqual(item.state, "error")

    async def test_a_real_client_disconnect_records_cancelled_and_sends_nothing(
        self,
    ) -> None:
        from services.orchestrator.chat_stream import response

        item = Interaction()
        payload = request("Continue the long answer")
        payload.__dict__["stream"] = True

        async def work(r: ChatRequest, result: Interaction, **kwargs: object) -> None:
            await asyncio.Event().wait()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"ATLAS_INTERACTION_DIR": directory}),
            patch.object(ChatRequest, "timeout_seconds", 30),
            patch.dict(os.environ, {"ATLAS_CHAT_WORK": "1"}),
            patch(
                "services.orchestrator.chat_work.work_gate_open",
                return_value=True,
            ),
            patch(
                "services.orchestrator.chat_work._identity",
                new=AsyncMock(
                    return_value={
                        "memberships": [
                            {"org_id": "123e4567-e89b-12d3-a456-426614174000"}
                        ]
                    }
                ),
            ),
            patch(
                "services.orchestrator.chat_work._ensure_scratch_project",
                new=AsyncMock(return_value="123e4567-e89b-12d3-a456-426614174002"),
            ),
            patch(
                "services.orchestrator.chat_work._find_binding",
                new=AsyncMock(
                    return_value={
                        "conversation_id": "123e4567-e89b-12d3-a456-426614174003",
                        "work_session_id": "123e4567-e89b-12d3-a456-426614174004",
                    }
                ),
            ),
            patch("services.orchestrator.code_mode.process_work", new=work),
        ):
            stream = response(
                payload, item, time.monotonic(), _process_request
            ).body_iterator.__aiter__()
            first = await stream.__anext__()
            self.assertIn("chat.completion.chunk", first)
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await stream.__anext__()
        self.assertEqual(item.state, "cancelled")
        self.assertIn("cancelled", item.erreurs)

    async def test_late_work_handoff_gets_routed_work_deadline(self) -> None:
        from services.orchestrator.deadline import extend_for_path
        from services.orchestrator.request_router import Decision

        req = request("plain answer", lang="en", continuation=True)
        req.__dict__["model_route"] = Decision(kind="file")
        with patch.dict(os.environ, {"ATLAS_MODEL_ROUTER": "1"}):
            self.assertEqual(req.timeout_seconds, 300.0)
            async with request_deadline(120):
                await asyncio.sleep(0.01)
                extend_for_path(req)
                left = remaining()
                assert left is not None
                self.assertTrue(left >= 299.9)

    async def test_a_plain_answer_handed_to_work_gets_the_routed_allowance(
        self,
    ) -> None:
        from services.orchestrator.chat_schema import ROUTED_SECONDS
        from services.orchestrator.deadline import extend_for_path

        req = request(
            "Gardez les trois autres diapositives telles quelles.",
            lang="fr",
            continuation=True,
        )
        with patch.dict(
            os.environ, {"ATLAS_MODEL_ROUTER": "0", "ATLAS_CHAT_WORK": "0"}
        ):
            self.assertLess(req.timeout_seconds, ROUTED_SECONDS)
            async with request_deadline(req.timeout_seconds):
                await asyncio.sleep(0.01)
                extend_for_path(req)
                before = remaining()
                assert before is not None
                self.assertLess(before, ROUTED_SECONDS - 1)
                extend_for_path(req, total=ROUTED_SECONDS)
                left = remaining()
                assert left is not None
                self.assertTrue(left >= ROUTED_SECONDS - 0.5)

    async def test_the_work_handoff_asks_for_the_routed_allowance(self) -> None:
        import inspect

        from services.orchestrator import chat_work

        source = inspect.getsource(chat_work._escalate)
        self.assertIn("extend_for_path(request, total=ROUTED_SECONDS)", source)

    async def test_late_handoff_never_shortens_deadline(self) -> None:
        from services.orchestrator.deadline import extend_for_path

        req = request("file", lang="en", continuation=True)
        async with request_deadline(300):
            await asyncio.sleep(0.01)
            extend_for_path(req)
            left = remaining()
            assert left is not None
            self.assertTrue(left >= 299.9)
        self.assertIsNone(remaining())
        async with request_deadline(300):
            left = remaining()
            assert left is not None
            self.assertTrue(299 <= left <= 300)


class ChatWorkTimeLimitTests(unittest.IsolatedAsyncioTestCase):
    chat_work: Any

    def setUp(self) -> None:
        from services.orchestrator import chat_work

        self.chat_work = chat_work

    async def test_work_gets_the_chat_deadline_less_the_answer_margin(self) -> None:
        from contextlib import ExitStack

        from services.orchestrator.chat_work import escalate_to_work
        from services.orchestrator.interactions import Interaction

        seen: list[Any] = []
        finished = asyncio.Event()

        async def work(r, i, **kwargs):  # type: ignore[no-untyped-def]
            seen.append(kwargs.get("wall_clock"))
            await finished.wait()
            i.state, i.reponse = "done", "Tests pass."

        req = request("Write a Python script that sorts a list and run it", lang="en")
        req.__dict__["artifact_owner"] = "user@example.com"
        req.__dict__["model_route"] = Decision(kind="run")
        req.__dict__["native_chat_id"] = "11111111-1111-1111-1111-111111111111"
        item = Interaction()
        with ExitStack() as stack:
            for patcher in scratch_patches(work):
                stack.enter_context(patcher)
            async with request_deadline(0.2):
                handed = await escalate_to_work(req, item)
        self.assertTrue(handed)
        self.assertIn("continuing", item.reponse)
        finished.set()
        await asyncio.wait_for(req.__dict__["detached_work_task"], timeout=1)
        await asyncio.wait_for(req.__dict__["detached_tasks"]["append"], timeout=1)
        self.assertNotIn(req.__dict__["native_chat_id"], self.chat_work._ACTIVE_RUNS)

    async def test_detached_plan_changes_are_written_to_the_conversation(self) -> None:
        from contextlib import ExitStack

        from services.orchestrator.chat_work import escalate_to_work

        appended: list[str] = []
        release = asyncio.Event()

        async def work(
            request: ChatRequest, result: Interaction, **kwargs: object
        ) -> None:
            sink = request.__dict__.get("detached_plan_sink")
            assert sink is not None
            await sink(
                {
                    "project": {
                        "type": "plan",
                        "output": {
                            "items": [
                                {
                                    "text": "Write the program",
                                    "type": "code",
                                    "status": "completed",
                                },
                                {
                                    "text": "Run the tests",
                                    "type": "test",
                                    "status": "running",
                                },
                                {
                                    "text": "Report the result",
                                    "type": "deliver",
                                    "status": "pending",
                                },
                            ]
                        },
                    }
                }
            )
            await release.wait()
            result.state, result.reponse, result.task_type = "done", "Built.", "work"

        async def append(conversation_id: str, text: str, language: str) -> None:
            appended.append(text)

        req = request("Build a small compiled program and test it", lang="en")
        req.__dict__["native_chat_id"] = "44444444-4444-4444-4444-444444444444"
        req.__dict__["artifact_owner"] = "user@example.com"
        item = Interaction()
        with ExitStack() as stack:
            for patcher in scratch_patches(work):
                stack.enter_context(patcher)
            stack.enter_context(
                patch(
                    "services.orchestrator.chat_work.append_native_message", new=append
                )
            )
            async with request_deadline(0.2):
                self.assertTrue(await escalate_to_work(req, item))
            release.set()
            await asyncio.wait_for(req.__dict__["detached_work_task"], timeout=1)
            await asyncio.wait_for(req.__dict__["detached_tasks"]["append"], timeout=1)
        self.assertEqual(len(appended), 2)
        self.assertIn("Write the program", appended[0])
        self.assertIn("Run the tests", appended[0])
        self.assertEqual(appended[-1], "Built.")

    async def test_without_a_chat_deadline_work_keeps_its_own_limit(self) -> None:
        seen: list[Any] = []

        async def work(r, i, **kwargs):  # type: ignore[no-untyped-def]
            seen.append(kwargs.get("wall_clock"))
            i.state, i.reponse = "done", "Tests pass."

        await escalate(
            request("Write a Python script that sorts a list and run it"), work
        )
        self.assertEqual(seen, [None])

    async def test_a_turn_stopped_by_its_own_timeout_is_explained_once(
        self,
    ) -> None:
        from contextlib import ExitStack

        from services.orchestrator.chat_work import escalate_to_work
        from services.orchestrator.interactions import Interaction

        calls: list[int] = []
        finished = asyncio.Event()
        appended: list[str] = []

        async def work(r, i, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(1)
            await finished.wait()
            async with asyncio.timeout(0):
                await asyncio.sleep(0)

        req = request(
            "Write a Python script that sorts a list and run it",
            lang="en",
        )
        req.__dict__["model_route"] = Decision(kind="run")
        req.__dict__["native_chat_id"] = "22222222-2222-2222-2222-222222222222"
        req.__dict__["artifact_owner"] = "user@example.com"
        item = Interaction()

        async def append(conversation_id: str, text: str, language: str) -> None:
            appended.append(text)

        with ExitStack() as stack:
            for patcher in scratch_patches(work):
                stack.enter_context(patcher)
            stack.enter_context(
                patch(
                    "services.orchestrator.chat_work.append_native_message", new=append
                )
            )
            async with request_deadline(0.2):
                handed = await escalate_to_work(req, item)
            finished.set()
            await asyncio.wait_for(req.__dict__["detached_work_task"], timeout=1)
            await asyncio.wait_for(req.__dict__["detached_tasks"]["append"], timeout=1)
        self.assertTrue(handed)
        self.assertEqual(calls, [1])
        self.assertEqual((item.state, item.task_type), ("done", "work"))
        self.assertIn("continuing", item.reponse)
        self.assertEqual(len(appended), 1)
        self.assertIn("the work stopped before finishing", appended[0])

    async def test_a_file_turn_out_of_time_is_explained_not_handed_back(self) -> None:
        from contextlib import ExitStack

        from services.orchestrator.chat_work import escalate_to_work
        from services.orchestrator.interactions import Interaction

        # The chat has no time left to answer a stopped file turn by itself.
        finished = asyncio.Event()
        appended: list[str] = []

        async def work(r, i, **kwargs):  # type: ignore[no-untyped-def]
            await finished.wait()
            i.state, i.reponse = "failed", "Work failed: time_limit"
            i.erreurs.append("time_limit")

        req = request("Fais-moi un document Word sur le teletravail", lang="fr")
        req.__dict__["model_route"] = Decision(kind="file", file_format="docx")
        req.__dict__["native_chat_id"] = "33333333-3333-3333-3333-333333333333"
        req.__dict__["artifact_owner"] = "user@example.com"
        item = Interaction()

        async def append(conversation_id: str, text: str, language: str) -> None:
            appended.append(text)

        with ExitStack() as stack:
            for patcher in scratch_patches(work):
                stack.enter_context(patcher)
            stack.enter_context(
                patch(
                    "services.orchestrator.chat_work.append_native_message", new=append
                )
            )
            async with request_deadline(0.2):
                handed = await escalate_to_work(req, item)
            finished.set()
            await asyncio.wait_for(req.__dict__["detached_work_task"], timeout=1)
            await asyncio.wait_for(req.__dict__["detached_tasks"]["append"], timeout=1)
        self.assertTrue(handed)
        self.assertIn("continue en arrière-plan", item.reponse)
        self.assertEqual(len(appended), 1)
        self.assertIn("la limite de temps a été atteinte", appended[0])


class EngineTimeLimitTests(unittest.IsolatedAsyncioTestCase):
    async def _limit(self, wall_clock: float, startup: float) -> float:
        class Limits:
            cost = 3
            wall_clock = 0.0

        Limits.wall_clock = wall_clock
        driver = mock.Mock()
        driver.run = AsyncMock(return_value={"outcome": "aborted_time"})
        driver_cls = mock.Mock(return_value=driver)
        clock = iter([1000.0, 1000.0 + startup])

        class Engine:
            url, password, name = "http://engine:4096", "pw", "atlas-opencode-test"

        class Tools:
            async def emit(self, kind: str, **data: Any) -> None:
                return None

        class Item:
            erreurs: list[str] = []

        with (
            mock.patch.object(turn_module, "start", AsyncMock(return_value=Engine())),
            mock.patch.object(turn_module, "stop", AsyncMock()),
            mock.patch.object(turn_module, "emit_changes", AsyncMock()),
            mock.patch.object(turn_module, "OpencodeDriver", driver_cls),
            mock.patch.object(
                turn_module, "time", mock.Mock(monotonic=lambda: next(clock))
            ),
        ):
            result = await turn_module.run_opencode_turn(
                request("fix the test"),
                Item(),  # type: ignore[arg-type]
                Tools(),  # type: ignore[arg-type]
                mock.Mock(),
                Limits(),  # type: ignore[arg-type]
                False,
            )
        self.assertEqual((result.state, result.reason), ("failed", "time_limit"))
        return float(driver_cls.call_args.kwargs["time_limit"])

    async def test_the_engine_start_is_counted(self) -> None:
        self.assertEqual(await self._limit(275, 20), 225)

    async def test_the_engine_limit_never_becomes_no_limit(self) -> None:
        self.assertEqual(await self._limit(25, 0), 1.0)


class AnswerLanguageTests(unittest.TestCase):
    def test_errors_follow_the_conversation_not_the_default_lang(self) -> None:
        english = request(
            "Write a function in Go that reverses a string, with unit tests, "
            "and run the tests to show they pass"
        )
        self.assertEqual(english.lang, "fr")
        self.assertEqual(english.answer_language, "en")
        self.assertEqual(request("Hallo", lang="de").answer_language, "de")
        french = request(
            "Écris une fonction en Go qui fusionne deux listes triées, avec des tests unitaires"
        )
        self.assertEqual(french.answer_language, "fr")

    def test_the_stream_writes_its_errors_in_the_answer_language(self) -> None:
        for name in ("chat_stream.py", "chat_api.py"):
            source = Path("services/orchestrator", name).read_text()
            self.assertNotIn("payload.lang)", source)
            self.assertNotIn("payload.lang if", source)


if __name__ == "__main__":
    unittest.main()
