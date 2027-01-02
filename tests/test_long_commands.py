"""A command lasts as long as its turn allows, and its end is never lost.

A build of a real repository was killed at 120 s, and of its output only the first
32 KB came back: the error, on the last lines, was never read.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import tempfile
import time
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from services.orchestrator import code_mode, code_worker
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.code_tools import (
    COMMAND_OVERHEAD_SECONDS,
    CodeTools,
    Command,
    WorkTools,
)
from services.orchestrator.code_workspace import Audit, Workspace
from services.orchestrator.loop import Call, Turn, tool_seconds

CAP = code_worker.OUTPUT_CAP
MARK = re.compile(r"\n\[\.\.\. (\d+) bytes left out here \.\.\.\]\n")
# 4,000 numbered lines, then the error a build ends with.
BUILD = (
    'i=0; while [ $i -lt 4000 ]; do echo "compiling unit $i of the lantern"; '
    "i=$((i+1)); done; echo 'error: lantern.c:12: wick undeclared' >&2; exit 2"
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_code_mode import FakeModel  # noqa: E402


class LongOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def run_command(self, command: str, **args: object) -> dict[str, object]:
        return code_worker.perform(
            self.root, "run_command", {"command": command, **args}
        )

    def test_the_error_at_the_end_is_kept_with_the_beginning(self) -> None:
        result = self.run_command(BUILD)
        output = str(result["output"])
        self.assertEqual(result["exit_code"], 2)
        self.assertTrue(result["truncated"])
        self.assertTrue(output.startswith("compiling unit 0 of the lantern\n"))
        self.assertTrue(output.endswith("error: lantern.c:12: wick undeclared\n"))
        self.assertLessEqual(len(output.encode()), CAP)
        self.assertGreater(len(output.encode()), CAP * 3 // 4)
        # What is left out is counted exactly, and no line is cut in two.
        found = MARK.search(output)
        assert found is not None
        whole = "".join(f"compiling unit {i} of the lantern\n" for i in range(4000))
        whole += "error: lantern.c:12: wick undeclared\n"
        first, last = output[: found.start()], output[found.end() :]
        self.assertEqual(len(first) + int(found[1]) + len(last), len(whole))
        self.assertTrue(whole.startswith(first) and first.endswith("\n"))
        self.assertTrue(whole.endswith("\n" + last))

    def test_an_output_that_fits_is_returned_whole(self) -> None:
        for size in (0, 1, CAP - 1, CAP):
            result = self.run_command(f"head -c {size} /dev/zero | tr '\\0' a")
            self.assertEqual(result["output"], "a" * size)
            self.assertFalse(result["truncated"])

    def test_one_long_line_and_letters_of_several_bytes(self) -> None:
        for text in ("é" * 40000, "a" + "日本" * 9000, "b" * (CAP + 1)):
            (self.root / "text").write_text(text)
            output = str(self.run_command("cat text")["output"])
            self.assertLessEqual(len(output.encode()), CAP)
            self.assertNotIn("\ufffd", output)
            found = MARK.search(output)
            assert found is not None
            first, last = output[: found.start()], output[found.end() :]
            self.assertTrue(text.startswith(first) and text.endswith(last))
            kept = len((first + last).encode()) + int(found[1])
            self.assertEqual(kept, len(text.encode()))

    def test_what_a_stopped_command_said_last_is_kept(self) -> None:
        result = self.run_command(
            BUILD.replace("exit 2", "sleep 20"), timeout_seconds=1.5
        )
        self.assertTrue(result["timed_out"])
        self.assertTrue(str(result["output"]).endswith("wick undeclared\n"))

    def test_any_small_ceiling_of_the_output_holds(self) -> None:
        for cap in (1, 20, 60, 200):
            with patch.object(code_worker, "OUTPUT_CAP", cap):
                output = str(self.run_command(BUILD)["output"])
            self.assertLessEqual(len(output), cap)
            self.assertTrue("wick undeclared\n".endswith(output[-6:]))

    def test_the_worker_sets_no_ceiling_of_time(self) -> None:
        result = self.run_command("echo ready", timeout_seconds=900)
        self.assertEqual(result["timeout_seconds"], 900)
        self.assertEqual(self.run_command("echo ready")["timeout_seconds"], 30)


class TimedWorkspace(Workspace):
    """The real worker on a local folder; what each call was given is recorded."""

    root: Path
    given: list[tuple[float, float]]

    async def invoke(
        self, action: str, args: dict[str, object], timeout: float
    ) -> dict[str, object]:
        self.given.append((float(str(args["timeout_seconds"])), timeout))
        return await asyncio.to_thread(code_worker.perform, self.root, action, args)


class CommandTimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = patch.dict(
            os.environ,
            {
                "ATLAS_CODE_MODE": "1",
                "ATLAS_PROJECT_MODE": "1",
                "ATLAS_STABLE": "0",
                "ATLAS_INVISIBLE_REVIEW": "off",
                "ATLAS_CODE_STATE_DIR": temporary.name + "/state",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.session = str(uuid4())
        self.workspace = TimedWorkspace(self.session)
        self.workspace.root = Path(temporary.name) / "workspace"
        self.workspace.root.mkdir()
        self.workspace.given = []
        self.tools = CodeTools(self.workspace, Audit(self.session, "turn"))

    async def call(
        self, tools: CodeTools, left: float, command: str = "true", **args: object
    ) -> dict[str, object]:
        arguments = json.dumps({"command": command, **args})
        return await tools.execute(Call("c", "run_command", arguments), left)

    def work(self, command_seconds: int) -> WorkTools:
        execution = MagicMock(
            check=AsyncMock(),
            session={
                "id": self.session,
                "effective_limits": {
                    "command_memory_bytes": 512 * 1024**2,
                    "command_seconds": command_seconds,
                },
            },
        )
        execution.fence.return_value = {}
        execution.broker.org = execution.broker.project = str(uuid4())
        execution.broker.call = AsyncMock(return_value={"events": []})
        return WorkTools(self.workspace, execution)

    async def test_a_command_may_ask_for_what_the_turn_has_left(self) -> None:
        self.assertEqual(Command(command="make").timeout_seconds, 30)
        await self.call(self.tools, 1000, timeout_seconds=700)
        await self.call(self.tools, 1000, timeout_seconds=5000)
        await self.call(self.tools, 1000)
        # The last: a container that never starts does not hold the whole turn.
        self.assertEqual(
            self.workspace.given,
            [(700, 820), (985, 1000), (30, 30 + COMMAND_OVERHEAD_SECONDS)],
        )

    async def test_the_limit_set_by_the_organisation_still_holds(self) -> None:
        await self.call(self.work(120), 1000, timeout_seconds=700)
        await self.call(self.work(600), 1000, timeout_seconds=700)
        await self.call(self.work(600), 100, timeout_seconds=700)
        self.assertEqual([given[0] for given in self.workspace.given], [120, 600, 85])

    async def test_a_command_stopped_at_a_ceiling_says_which_one(self) -> None:
        asked = dict(command="echo begun; sleep 20", timeout_seconds=60)
        result = await self.call(self.work(1), 300, **asked)  # type: ignore[arg-type]
        self.assertEqual(result["output"], "begun\n")
        self.assertIn("organisation", str(result["limit"]))
        result = await self.call(self.tools, 1, **asked)  # type: ignore[arg-type]
        self.assertIn("time left in this turn", str(result["limit"]))
        # Stopped at the time it asked for: nothing to add.
        asked["timeout_seconds"] = 0.3
        result = await self.call(self.tools, 300, **asked)  # type: ignore[arg-type]
        self.assertTrue(result["timed_out"])
        self.assertNotIn("limit", result)

    def test_the_turn_keeps_time_to_answer(self) -> None:
        self.assertEqual(tool_seconds("run_command", 1000, work=True), 940)
        self.assertEqual(tool_seconds("run_command", 40, work=True), 20)
        # The other tools keep their own length.
        self.assertEqual(tool_seconds("read_file", 1000, work=True), 125)
        self.assertEqual(tool_seconds("make_pictures", 1000, work=True), 900)
        self.assertEqual(tool_seconds("web_search", 1000, work=False), 15)

    async def test_in_a_turn_the_service_goes_on_while_the_command_runs(self) -> None:
        request = ChatRequest.model_validate(
            dict(
                model=code_mode.code_profile(),
                messages=[dict(role="user", content="Build the lantern.")],
            )
        )
        command = BUILD.replace("exit 2", "sleep 1; echo built")
        arguments = json.dumps({"command": command, "timeout_seconds": 800})
        model = FakeModel(
            [Turn("", (Call("c", "run_command", arguments),)), Turn("It is built.")]
        )
        beats: list[float] = []

        async def beat() -> None:
            # What renews the work lease and feeds the stream runs beside the turn.
            while True:
                beats.append(time.monotonic())
                await asyncio.sleep(0.05)

        beating = asyncio.create_task(beat())
        try:
            await code_mode.execute_turn(
                request,
                model,
                self.tools,
                replace(code_mode.settings(), wall_clock=900),
            )
        finally:
            beating.cancel()
        self.assertEqual(self.workspace.given[0][0], 800)
        told = next(m for m in model.messages if m.get("role") == "tool")
        self.assertTrue(json.loads(str(told["content"]))["output"].endswith("built\n"))
        gaps = [after - before for before, after in zip(beats, beats[1:])]
        self.assertGreater(len(beats), 10)
        self.assertLess(max(gaps), 1)

    async def test_the_person_is_shown_the_end_of_a_long_result(self) -> None:
        tools = self.work(120)
        await self.call(tools, 300, BUILD)
        _, data = tools.execution.broker.call.await_args.args
        shown = data["progress"][0]["output"]["tool_result"]
        self.assertLessEqual(len(shown), 16000)
        self.assertIn("compiling unit 0 of", shown)
        self.assertIn("wick undeclared", shown)


if __name__ == "__main__":
    unittest.main()
