"""A file asked in a chat gets the Work time of a project (staging 2026-12-26).

Three defects of the same path, all about the time of a Work turn run behind a
chat:

- a routed skill that names no time of its own was given 0 s, and every
  spreadsheet asked in a chat stopped at once on the time limit;
- Work behind a chat had the chat's 300 s allowance less 25 s, where a project
  turn has its session ceiling: decks stopped with part of their plan done;
- a turn stopped after it had published a file lost the file's link.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from collections.abc import AsyncGenerator
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from services.orchestrator.chat_schema import ROUTED_SECONDS, ChatRequest
from services.orchestrator.deadline import remaining, request_deadline
from services.orchestrator.interactions import Interaction
from services.orchestrator.request_router import Decision
from services.orchestrator.stream_client import sink_context

ORG = "123e4567-e89b-12d3-a456-426614174000"
PROJECT = "123e4567-e89b-12d3-a456-426614174002"
# An invented skill: a Work procedure that names no time of its own.
UNTIMED = SimpleNamespace(name="ledger-drafting", runs="work", max_seconds=None)


def request(text: str, **kwargs: object) -> ChatRequest:
    return ChatRequest.model_validate(
        {
            "messages": [{"role": "user", "content": text}],
            "ui_locale": "en",
            "lang": "en",
            **kwargs,
        }
    )


def scratch_patches(work: Any) -> list[Any]:
    return [
        patch("services.orchestrator.chat_work.work_gate_open", return_value=True),
        patch(
            "services.orchestrator.chat_work._identity",
            new=AsyncMock(return_value={"memberships": [{"org_id": ORG}]}),
        ),
        patch(
            "services.orchestrator.chat_work._ensure_scratch_project",
            new=AsyncMock(return_value=PROJECT),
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
    ]


async def escalate(
    req: ChatRequest, work: Any, env: dict[str, str]
) -> tuple[bool, Interaction, list[str]]:
    from services.orchestrator.chat_work import escalate_to_work

    req.__dict__["native_chat_id"] = "123e4567-e89b-12d3-a456-426614174020"
    req.__dict__["artifact_owner"] = "user@example.com"
    item = Interaction()
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {"ATLAS_CHAT_WORK": "1", **env}))
        for patcher in scratch_patches(work):
            stack.enter_context(patcher)
        logs = stack.enter_context(
            unittest.TestCase().assertLogs("services.orchestrator.chat_work", "INFO")
        )
        handed = await escalate_to_work(req, item)
    return handed, item, logs.output


def file_request(text: str, skill: str | None = None) -> ChatRequest:
    req = request(text)
    req.__dict__["model_route"] = Decision(
        kind="file", skill=skill, skill_work=skill is not None
    )
    return req


def receipt(name: str) -> dict[str, object]:
    """A published file as the project service returns it (invented values)."""
    identifier = str(uuid4())
    prefix = f"/api/atlas/orgs/{ORG}/projects/{PROJECT}/deliverables/{identifier}"
    return {
        "id": identifier,
        "org_id": ORG,
        "project_id": PROJECT,
        "download_route": prefix + "/download",
        "relative_path": "deliverables/" + name,
        "name": name,
        "mime": "application/octet-stream",
        "sha256": "ab" * 32,
        "validation": {
            "status": "passed",
            "verifier_exit": 0,
            "artifact_sha256": "ab" * 32,
        },
    }


class SkillWithoutTimeTests(unittest.IsolatedAsyncioTestCase):
    def test_a_skill_that_names_no_time_sets_no_limit(self) -> None:
        from services.orchestrator.chat_work import work_allowance

        routed = Decision(kind="file", skill=UNTIMED.name, skill_work=True)
        with patch("packages.skills.builtin_by_name", return_value=UNTIMED):
            with patch.dict(
                os.environ,
                {"ATLAS_CODE_WALL_SECONDS": "900", "ATLAS_CHAT_WORK_FULL_TIME": "1"},
            ):
                self.assertEqual(work_allowance(routed), (925.0, None))
            with patch.dict(os.environ, {"ATLAS_CHAT_WORK_FULL_TIME": "0"}):
                self.assertEqual(work_allowance(routed), (ROUTED_SECONDS, None))

    async def test_the_routed_skill_turn_gets_the_normal_work_time(self) -> None:
        seen: list[dict[str, Any]] = []

        async def work(r: ChatRequest, i: Interaction, **kwargs: Any) -> None:
            seen.append(kwargs)
            i.state, i.reponse = "done", "Ledger ready."

        with patch("packages.skills.builtin_by_name", return_value=UNTIMED):
            async with request_deadline(300):
                handed, _, _ = await escalate(
                    file_request("A ledger of the club's dues, please", UNTIMED.name),
                    work,
                    {"ATLAS_MODEL_ROUTER": "1", "ATLAS_CODE_WALL_SECONDS": "900"},
                )
        self.assertTrue(handed)
        self.assertIsNone(seen[0]["skill_wall_clock"])
        self.assertGreater(seen[0]["wall_clock"], 890.0)
        self.assertLessEqual(seen[0]["wall_clock"], 900.0)

    async def test_the_loop_keeps_its_time_for_a_skill_without_time(self) -> None:
        for skill_wall_clock in (None, 0.0):
            granted, source, req = await granted_by_the_loop(
                wall_clock=600.0, skill_wall_clock=skill_wall_clock
            )
            self.assertEqual((granted, source), (600.0, "session ceiling"))
            # The chat reads the files the turn publishes from the same list.
            self.assertIsInstance(req.__dict__.get("work_deliverables"), list)

    async def test_a_skill_time_never_shortens_the_turn(self) -> None:
        granted, source, _ = await granted_by_the_loop(
            wall_clock=1000.0, skill_wall_clock=600.0
        )
        self.assertEqual((granted, source), (1000.0, "routed skill allowance"))


async def granted_by_the_loop(
    wall_clock: float, skill_wall_clock: float | None
) -> tuple[float, str, ChatRequest]:
    """The time process_work grants a turn routed to an untimed skill."""
    from services.orchestrator import code_mode

    session_id, conversation, org, project = (str(uuid4()) for _ in range(4))
    session = dict(
        id=session_id,
        conversation_id=conversation,
        project_id=project,
        revision=0,
        effective_limits=dict(
            expanded_bytes=100,
            tool_calls=10,
            model_calls=11,
            wall_seconds=1200,
            cost_eur=0.3,
            per_call_eur=0.1,
        ),
        base_file_versions=[],
        environment={},
    )
    broker = MagicMock(org=org, project=project)
    broker.public = AsyncMock(
        side_effect=[
            (200, session),
            (
                200,
                {
                    "items": [
                        {
                            "name": UNTIMED.name,
                            "description": "Draft a ledger",
                            "digest": "0" * 64,
                            "delivers": "files",
                        }
                    ]
                },
            ),
            (200, dict(body="Draft a ledger.", resources=[])),
            (200, {"privacy": "private"}),
        ]
    )
    broker.call = AsyncMock(return_value=dict(session=session, events=[]))
    workspace = MagicMock()
    workspace.prepare = AsyncMock()
    workspace.cleanup = AsyncMock()
    workspace.invoke = AsyncMock(return_value={"entries": []})
    execution = MagicMock(session=session)
    execution.broker = broker
    execution.fence = MagicMock(return_value={})
    execution.workspace.return_value = workspace
    execution.snapshot = AsyncMock()
    execution.turn = AsyncMock()
    req = ChatRequest.model_validate(
        dict(
            messages=[dict(role="user", content="A ledger of the club's dues")],
            conversation_id=conversation,
            project_id=project,
        )
    )
    req.__dict__["model_route"] = Decision(
        kind="file", skill=UNTIMED.name, skill_work=True
    )

    async def turn(*args: object, **kwargs: object) -> object:
        return MagicMock(state="done", text="done", trace=[])

    with (
        unittest.TestCase().assertLogs(
            "services.orchestrator.code_mode", "WARNING"
        ) as logs,
        patch.dict(
            os.environ,
            {
                "ATLAS_MODEL_ROUTER": "1",
                "ATLAS_PROJECT_MODE": "1",
                "ATLAS_SKILLS_ENABLED": "1",
                "ATLAS_STABLE": "0",
                "ATLAS_WORK_ENGINE": "",
            },
        ),
        patch("services.orchestrator.code_workspace.enabled", return_value=True),
        patch.object(code_mode, "execution_broker", return_value=broker),
        patch.object(code_mode, "WorkExecution", return_value=execution),
        patch.object(code_mode, "execute_turn", side_effect=turn),
        patch.object(
            code_mode.CodeModel,
            "connect",
            AsyncMock(
                return_value=MagicMock(
                    spec=code_mode.CodeModel,
                    spent=0.0,
                    input_tokens=0,
                    output_tokens=0,
                )
            ),
        ),
    ):
        await code_mode.process_work(
            req,
            Interaction(),
            subject="editor",
            org_id=org,
            project_id=project,
            session_id=session_id,
            wall_clock=wall_clock,
            skill_wall_clock=skill_wall_clock,
        )
    for line in logs.output:
        start = line.find("{")
        if start >= 0:
            event = json.loads(line[start:])
            if event.get("event") == "work_deadline":
                return float(event["granted_seconds"]), str(event["source"]), req
    raise AssertionError("no work_deadline event")


class FullWorkTimeTests(unittest.IsolatedAsyncioTestCase):
    async def run_file_turn(self, full_time: str) -> tuple[float, float]:
        seen: list[tuple[float, float]] = []

        async def work(r: ChatRequest, i: Interaction, **kwargs: Any) -> None:
            left = remaining()
            assert left is not None
            seen.append((kwargs["wall_clock"], left))
            i.state, i.reponse = "done", "Itinerary ready."

        async with request_deadline(300):
            handed, _, _ = await escalate(
                file_request("A printable itinerary for the choir's tour"),
                work,
                {
                    "ATLAS_MODEL_ROUTER": "1",
                    "ATLAS_CODE_WALL_SECONDS": "900",
                    "ATLAS_CHAT_WORK_FULL_TIME": full_time,
                },
            )
        self.assertTrue(handed)
        return seen[0]

    async def test_a_file_asked_in_a_chat_gets_the_work_time(self) -> None:
        wall_clock, left = await self.run_file_turn("1")
        self.assertGreater(wall_clock, 890.0)
        self.assertLessEqual(wall_clock, 900.0)
        # The chat stream's deadline holds the Work time and the closing margin.
        self.assertGreater(left, 915.0)

    async def test_without_the_switch_the_chat_allowance_applies(self) -> None:
        wall_clock, left = await self.run_file_turn("0")
        self.assertGreater(wall_clock, 265.0)
        self.assertLessEqual(wall_clock, 275.0)
        self.assertLessEqual(left, 300.0)


class FakeClock:
    """time for the stream, with a monotonic clock the test moves forward."""

    def __init__(self) -> None:
        self.offset = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.offset

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def chat_payload(cancel: bool) -> ChatRequest:
    body: dict[str, Any] = {
        "stream": True,
        "ui_locale": "en",
        "messages": [{"role": "user", "content": "A seating plan for the gala"}],
    }
    if cancel:
        body["cancel_id"] = str(uuid4())
    return ChatRequest.model_validate(body)


class StreamDuringWorkTests(unittest.IsolatedAsyncioTestCase):
    async def test_keep_alive_frames_go_on_past_the_chat_allowance(self) -> None:
        from services.orchestrator.chat_stream import response

        release = asyncio.Event()

        async def provider(payload: ChatRequest, item: Interaction) -> None:
            stream = sink_context.get()
            assert stream is not None
            await stream({"work_step": {"phase": "preparing"}})
            await release.wait()
            item.state, item.reponse = "done", "Plan ready."

        clock = FakeClock()
        original = asyncio.wait_for

        async def quick_wait(awaitable: Any, timeout: float | None = None) -> Any:
            return await original(awaitable, timeout=min(timeout or 0.01, 0.01))

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                os.environ,
                {
                    "ATLAS_INTERACTION_DIR": directory,
                    "ATLAS_STABLE": "0",
                    "ATLAS_CODE_WALL_SECONDS": "900",
                    "ATLAS_CHAT_WORK_FULL_TIME": "1",
                },
            ),
            patch("services.orchestrator.chat_stream.time", clock),
            patch("asyncio.wait_for", quick_wait),
        ):
            body: AsyncGenerator[Any, None] = response(  # type: ignore[assignment]
                chat_payload(cancel=False), Interaction(), clock.monotonic(), provider
            ).body_iterator
            frames: list[dict[str, Any]] = []
            while len(frames) < 12:
                chunk = await original(body.__anext__(), 5)
                self.assertNotIn("[DONE]", chunk)
                if chunk.startswith("data: "):
                    frames.append(json.loads(chunk[len("data: ") :]))
                    # Each frame comes a minute later on the stream's clock.
                    clock.offset += 60.0
            release.set()
            async for _ in body:
                pass
        heartbeats = [
            frame
            for frame in frames
            if frame.get("choices", [{}])[0].get("delta") == {}
            and "elapsed_seconds" in frame.get("atlas", {})
        ]
        self.assertGreaterEqual(len(heartbeats), 10)
        self.assertGreater(heartbeats[-1]["atlas"]["elapsed_seconds"], 600.0)
        # The status shows the Work allowance, not the chat's 300 s.
        self.assertEqual(heartbeats[-1]["event"]["data"]["deadline_seconds"], 925.0)


class ChatWorkOutlivesStreamTests(unittest.IsolatedAsyncioTestCase):
    async def leave_early(self, cancel: bool, phase: str) -> str:
        from services.orchestrator.chat_stream import response

        outcome = {"state": "running"}
        finished = asyncio.Event()

        async def provider(payload: ChatRequest, item: Interaction) -> None:
            stream = sink_context.get()
            assert stream is not None
            try:
                await stream({"work_step": {"phase": "preparing"}})
                if phase != "preparing":
                    await stream({"work_step": {"phase": phase}})
                for _ in range(30):
                    await asyncio.sleep(0.01)
                item.state, item.reponse = "done", "Plan ready."
                outcome["state"] = "done"
            except asyncio.CancelledError:
                outcome["state"] = "cancelled"
                raise
            finally:
                finished.set()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                os.environ, {"ATLAS_INTERACTION_DIR": directory, "ATLAS_STABLE": "1"}
            ),
        ):
            body: AsyncGenerator[Any, None] = response(  # type: ignore[assignment]
                chat_payload(cancel), Interaction(), time.monotonic(), provider
            ).body_iterator
            await body.__anext__()
            await asyncio.sleep(0.05)
            await body.aclose()  # the client left
            await asyncio.wait_for(finished.wait(), 10)
            for _ in range(100):
                if any(Path(directory).iterdir()):
                    break
                await asyncio.sleep(0.02)
        return outcome["state"]

    async def test_a_chat_turn_handed_to_work_finishes_without_its_client(
        self,
    ) -> None:
        self.assertEqual(await self.leave_early(cancel=True, phase="preparing"), "done")

    async def test_without_a_cancel_route_the_stream_end_is_the_stop(self) -> None:
        self.assertEqual(
            await self.leave_early(cancel=False, phase="preparing"), "cancelled"
        )

    async def test_a_turn_the_chat_answers_after_all_stops_with_its_client(
        self,
    ) -> None:
        self.assertEqual(
            await self.leave_early(cancel=True, phase="declined"), "cancelled"
        )


class PublishedThenStoppedTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_turn_out_of_time_after_a_publication_links_the_file(
        self,
    ) -> None:
        async def work(r: ChatRequest, i: Interaction, **kwargs: Any) -> None:
            cast(list[Any], r.__dict__.setdefault("work_deliverables", [])).append(
                receipt("tour-budget.xlsx")
            )
            raise TimeoutError

        handed, item, logs = await escalate(
            request("Write a Python script that sorts the tour budget and run it"),
            work,
            {"ATLAS_MODEL_ROUTER": "0"},
        )
        self.assertTrue(handed)
        self.assertEqual((item.state, item.task_type), ("done", "work"))
        self.assertIn("/deliverables/", item.reponse)
        self.assertIn("tour-budget.xlsx", item.reponse)
        self.assertIn("time limit", item.reponse)
        self.assertIn("outcome=file_delivered_then_stopped", logs[-1])

    async def test_a_turn_out_of_budget_after_a_publication_links_the_file(
        self,
    ) -> None:
        async def work(r: ChatRequest, i: Interaction, **kwargs: Any) -> None:
            cast(list[Any], r.__dict__.setdefault("work_deliverables", [])).append(
                receipt("seating.pdf")
            )
            i.state, i.reponse = "failed", "Work failed: cost"
            i.erreurs.append("cost")
            i.work_failure = {"category": "budget", "answer": ""}

        handed, item, _ = await escalate(
            file_request("A seating plan for the gala as a PDF"),
            work,
            {"ATLAS_MODEL_ROUTER": "1"},
        )
        self.assertTrue(handed)
        self.assertIn("seating.pdf", item.reponse)
        self.assertIn("budget", item.reponse)
        self.assertNotIn("Work failed", item.reponse)

    async def test_a_service_stop_after_a_publication_is_not_run_again(
        self,
    ) -> None:
        from services.orchestrator.model import GatewayError

        runs: list[int] = []

        async def work(r: ChatRequest, i: Interaction, **kwargs: Any) -> None:
            runs.append(1)
            cast(list[Any], r.__dict__.setdefault("work_deliverables", [])).append(
                receipt("rota.docx")
            )
            raise GatewayError("provider_error", 502)

        async with request_deadline(300):
            handed, item, _ = await escalate(
                file_request("A volunteer rota for the fair as a Word file"),
                work,
                {"ATLAS_MODEL_ROUTER": "1"},
            )
        self.assertTrue(handed)
        self.assertEqual(len(runs), 1)
        self.assertIn("rota.docx", item.reponse)


if __name__ == "__main__":
    unittest.main()
