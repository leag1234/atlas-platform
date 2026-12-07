"""A past tool call whose arguments are not a JSON object is kept, never refused."""

import json
import unittest

from packages.dev_request import (
    ARGUMENTS_CHARS,
    UNPARSED_ARGUMENTS_KEY,
    history_arguments,
)
from services.orchestrator import dev_input


def responses_body(arguments: str) -> dict[str, object]:
    return {
        "model": "atlas-code",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "write notes.txt"}],
            },
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "shell",
                "arguments": arguments,
            },
            {"type": "function_call_output", "call_id": "call-1", "output": "aborted"},
        ],
    }


class HistoryArgumentsTests(unittest.TestCase):
    def test_a_call_cut_mid_string_is_accepted_and_kept_as_text(self) -> None:
        cut = '{"command": ["bash", "-lc", "cat > notes.txt <<EOF\\nfirst li'
        request = dev_input.responses(responses_body(cut))
        calls = [c for m in request.messages for c in m.tool_calls]
        self.assertEqual(len(calls), 1)
        value = json.loads(calls[0].function.arguments)
        self.assertEqual(value, {UNPARSED_ARGUMENTS_KEY: cut})

    def test_valid_arguments_are_left_as_they_are(self) -> None:
        text = '{"command": ["ls", "-la"]}'
        self.assertEqual(history_arguments(text), text)

    def test_non_object_and_non_finite_values_are_wrapped(self) -> None:
        for text in ('["ls"]', '"ls"', "", '{"x": NaN}'):
            with self.subTest(text=text):
                self.assertEqual(
                    json.loads(history_arguments(text)), {UNPARSED_ARGUMENTS_KEY: text}
                )

    def test_a_wrapped_value_stays_within_the_field_limit(self) -> None:
        text = '{"content": "' + ('"\\' * ARGUMENTS_CHARS)
        wrapped = history_arguments(text[:ARGUMENTS_CHARS])
        self.assertLessEqual(len(wrapped), ARGUMENTS_CHARS)
        self.assertIn(UNPARSED_ARGUMENTS_KEY, json.loads(wrapped))


if __name__ == "__main__":
    unittest.main()
