"""Loop nudge: a note on the newest tool output only when identical calls keep returning the same result."""

import json
import unittest
from typing import Any

from packages.dev_request import Message
from services.orchestrator.loop_nudge import (
    NOTE,
    PAGING_NOTE,
    READ_FLOOD_NOTE,
    SAME_FAILURE_NOTE,
    nudge_messages,
)


def turn(
    call_id: str, command: str, output: str, name: str = "exec_command"
) -> list[Message]:
    call = {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps({"cmd": command}),
        },
    }
    return [
        Message.model_validate({"role": "assistant", "tool_calls": [call]}),
        Message(role="tool", tool_call_id=call_id, content=output),
    ]


def history(*turns: tuple[str, str]) -> list[Message]:
    messages = [Message(role="user", content="Add a badge next to the logo.")]
    for number, (command, output) in enumerate(turns):
        messages += turn(f"call_{number}", command, output)
    return messages


def tools(*names: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": "",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        }
        for name in names
    ]


def tool_objects(*names: str) -> list[object]:
    from packages.dev_request import Tool

    return [Tool.model_validate(item) for item in tools(*names)]


EMPTY = "Chunk ID: {}\nWall time: 0.00{} seconds\nProcess exited with code 0\nOutput:\n"


class LoopNudgeTests(unittest.TestCase):
    def test_same_call_and_same_result_three_times_gets_one_note(self) -> None:
        messages = history(
            *[("rg -n beta reports", EMPTY.format(chunk, chunk)) for chunk in "123"]
        )
        nudged, repeats = nudge_messages(messages)
        self.assertEqual(repeats, 3)
        self.assertTrue(
            (nudged[-1].content or "").endswith(
                NOTE.format(name="exec_command", count=3)
            )
        )
        self.assertEqual(nudged[:-1], messages[:-1])
        self.assertNotIn("Atlas note", messages[-1].content or "")

    def test_from_five_repeats_the_duplicate_output_is_replaced(self) -> None:
        from services.orchestrator.loop_nudge import REPLACEMENT

        turns = [("rg -n beta reports", EMPTY.format(i, i)) for i in range(6)]
        nudged, repeats = nudge_messages(history(*turns))
        self.assertEqual(repeats, 6)
        self.assertEqual(
            nudged[-2].content, REPLACEMENT.format(name="exec_command", count=6)
        )
        # From five repeats an instruction follows in the user's voice.
        self.assertEqual(nudged[-1].role, "user")
        self.assertIn("must be different", nudged[-1].content)

    def test_a_full_window_of_identical_calls_reaches_the_stop_count(self) -> None:
        from services.orchestrator.loop_nudge import LOOP_STOP, WINDOW

        turns = [("docker ps", EMPTY.format(i, i % 10)) for i in range(WINDOW + 3)]
        _, repeats = nudge_messages(history(*turns))
        self.assertEqual(repeats, WINDOW)
        self.assertGreaterEqual(repeats, LOOP_STOP)

    def test_alternating_loop_is_detected(self) -> None:
        turns = [
            ("rg a reports", EMPTY.format(i, i))
            if i % 2
            else ("rg a BRAIN", EMPTY.format(i, i))
            for i in range(6)
        ]
        _, repeats = nudge_messages(history(*turns))
        self.assertEqual(repeats, 3)

    def test_rerun_with_a_different_result_is_left_alone(self) -> None:
        messages = history(
            ("make test", "alpha failed"),
            ("make test", "beta failed"),
            ("make test", "gamma failed"),
        )
        self.assertEqual(nudge_messages(messages), (messages, 0))

    def test_two_repeats_are_not_a_loop(self) -> None:
        messages = history(("ls", "a b"), ("ls", "a b"))
        self.assertEqual(nudge_messages(messages), (messages, 0))

    def test_older_repeats_outside_the_window_do_not_count(self) -> None:
        turns = (
            [("ls", "a b")] * 2
            + [(f"cat {i}", str(i)) for i in range(12)]
            + [("ls", "a b")]
        )
        messages = history(*turns)
        self.assertEqual(nudge_messages(messages), (messages, 0))

    def test_history_without_tool_calls_is_unchanged(self) -> None:
        messages = [Message(role="user", content="Hello")]
        self.assertEqual(nudge_messages(messages), (messages, 0))

    def test_digits_in_arguments_and_output_count_as_a_repeat(self) -> None:
        messages = history(
            ("sed -n '1,10p' notes.txt", "line 1\nline 2"),
            ("sed -n '11,20p' notes.txt", "line 11\nline 12"),
            ("sed -n '21,30p' notes.txt", "line 21\nline 22"),
        )
        nudged, repeats = nudge_messages(messages)
        # Same shape once digits are masked: the note, but no escalation (no
        # replacement, no refusal), since the results may be real progress.
        self.assertEqual(repeats, 0)
        self.assertTrue(
            (nudged[-1].content or "").endswith(
                NOTE.format(name="exec_command", count=3)
            )
        )

    def test_paging_gets_one_note_without_replacement_or_refusal(self) -> None:
        messages = history(
            *[
                (
                    f"sed -n '{index * 10 + 1},{index * 10 + 10}p' book.txt",
                    f"chapter {'abcdef'[index]}: fictional prose",
                )
                for index in range(6)
            ]
        )
        nudged, repeats = nudge_messages(messages)
        self.assertEqual(repeats, 0)
        self.assertTrue((nudged[-1].content or "").endswith(PAGING_NOTE))
        self.assertEqual(nudged[:-1], messages[:-1])

    def test_paginated_read_below_the_threshold_is_untouched(self) -> None:
        messages = history(
            *[
                (
                    f"sed -n '{index * 10 + 1},{index * 10 + 10}p' book.txt",
                    f"chapter {'abcde'[index]}: fictional prose",
                )
                for index in range(5)
            ]
        )
        self.assertEqual(nudge_messages(messages), (messages, 0))

    def test_same_failure_with_different_arguments_gets_a_note(self) -> None:
        error = "invalid patch: the first line must be the begin marker"
        messages = history(
            ("apply_patch /a", error),
            ("apply_patch /b", error),
            ("apply_patch /c", error),
        )
        nudged, repeats = nudge_messages(messages)
        self.assertEqual(repeats, 0)
        self.assertTrue((nudged[-1].content or "").endswith(SAME_FAILURE_NOTE))

    def test_commands_that_succeed_alike_are_not_called_failures(self) -> None:
        silent = (
            "Chunk ID: ab12\nWall time: 0.1 seconds\nProcess exited with code 0\n"
            "Original token count: 0\nOutput:\n"
        )
        for output in (silent, "", "\n", silent + "ok\n"):
            with self.subTest(output=output):
                messages = history(
                    ("mkdir build", output),
                    ("git add notes.txt", output),
                    ("cp notes.txt build", output),
                    ("touch build/done", output),
                )
                self.assertEqual(nudge_messages(messages), (messages, 0))

    def test_a_failed_command_repeated_in_other_words_gets_the_note(self) -> None:
        failed = (
            "Wall time: 0.1 seconds\nProcess exited with code 1\nOutput:\nno access\n"
        )
        steps = [("ls a", failed), ("cat a/b", failed), ("head a/c", failed)]
        nudged, _ = nudge_messages(history(*steps[:2]))
        self.assertNotIn(SAME_FAILURE_NOTE, nudged[-1].content or "")
        nudged, _ = nudge_messages(history(*steps))
        self.assertTrue((nudged[-1].content or "").endswith(SAME_FAILURE_NOTE))

    def test_read_flood_gets_a_checkpoint_note(self) -> None:
        messages = history(
            *[
                (f"cat part-{index}.txt", f"fictional {'abcdef'[index % 6]} content")
                for index in range(40)
            ]
        )
        nudged, repeats = nudge_messages(
            messages, tool_objects("exec_command", "apply_patch")
        )
        self.assertEqual(repeats, 0)
        self.assertTrue((nudged[-1].content or "").endswith(READ_FLOOD_NOTE))

    def test_read_flood_is_skipped_without_a_declared_edit_tool(self) -> None:
        messages = history(
            *[
                (f"cat part-{index}.txt", f"fictional {'abcdef'[index % 6]} content")
                for index in range(40)
            ]
        )
        nudged, repeats = nudge_messages(messages, None)
        self.assertEqual(repeats, 0)
        self.assertNotIn(READ_FLOOD_NOTE, nudged[-1].content or "")

    def test_recent_edit_prevents_the_read_flood_note(self) -> None:
        messages = history(
            *[
                (f"cat part-{index}.txt", f"fictional {'abcdef'[index % 6]} content")
                for index in range(39)
            ]
        )
        messages += turn("call_edit", "apply_patch", "done", name="apply_patch")
        self.assertEqual(
            nudge_messages(messages, tool_objects("exec_command", "apply_patch")),
            (messages, 0),
        )


if __name__ == "__main__":
    unittest.main()


class NearMissLogTest(unittest.TestCase):
    def test_repeated_call_with_changing_digits_is_logged_without_content(self) -> None:
        import json as _json

        from services.orchestrator import loop_nudge

        turns = [
            ("find / -name zz", f"took {i} ms\nnothing found")
            for i in ("one", "two", "three", "four")
        ]
        with self.assertLogs("atlas.api", level="WARNING") as captured:
            _, repeats = nudge_messages(history(*turns))
        self.assertEqual(repeats, 0)
        event = _json.loads(captured.output[-1].split(":", 2)[2])
        self.assertEqual(event["event"], "devapi_loop_near")
        self.assertEqual(event["same_arguments"], 4)
        self.assertEqual(event["distinct_outputs_but_digits"], 4)
        self.assertEqual(event["first_differing_line"], 0)
        self.assertNotIn("nothing found", captured.output[-1])
        self.assertTrue(hasattr(loop_nudge, "near_miss"))
