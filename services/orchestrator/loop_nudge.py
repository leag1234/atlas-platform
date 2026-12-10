"""Nudge a coding agent out of a tool-call loop (owner request 2026-10-31).

The API is stateless, so the rule reads the history alone. When the newest tool call has
the same name and arguments as at least ``REPEATS - 1`` earlier calls among the last
``WINDOW`` calls, and all of them returned the same output (timing lines ignored), a short
note is appended to the newest tool output asking the model to change approach. Measured
on 2026-10-31: a coding worker received the same empty search result 472 times and
reran the search each time. Repeated calls whose outputs differ (tests rerun after an
edit, a build that progresses) are never touched."""

import hashlib
import json
import logging
import re
from typing import Any

WINDOW = 12
REPEATS = 3
NOTE = (
    "\n\n[Atlas note: this exact call ({name}) has now returned the same result {count} "
    "times in this session. Do not run it again with the same arguments. Use what you "
    "already know, try a different approach, or stop and report what blocks you.]"
)
REPLACE_AT = 5
# Every one of the last WINDOW calls identical with the same result: refuse the request.
LOOP_STOP = WINDOW
REPLACEMENT = (
    "[Atlas note: this exact call ({name}) has returned this same result {count} times; "
    "the result is already earlier in this conversation, so it is not repeated here. "
    "Do not run this call again. Take the next step of your task with what you already "
    "know, run a different command, or stop and report what blocks you.]"
)
DIRECTIVE = (
    "[Atlas] Your last {count} calls to {name} were identical and returned the same "
    "result. Your next action must be different: another command, an edit, or a short "
    "final report of what blocks you. Do not call {name} with the same arguments again."
)
TIMING = re.compile(r"^(?:Chunk ID: \S+|Wall time: [\d.]+ seconds?)\n", re.MULTILINE)
DIGITS = re.compile(r"\d")


def normalized(output: str | None) -> str:
    return TIMING.sub("", output or "")


def nudge_messages(messages: list[Any]) -> tuple[list[Any], int]:
    """Return the messages, with a note on the last tool output when the agent loops,
    and the repeat count that triggered it (0 when nothing changed)."""
    calls = [
        (call.id, call.function.name, call.function.arguments)
        for message in messages
        if message.role == "assistant"
        for call in message.tool_calls
    ]
    if len(calls) < REPEATS:
        return messages, 0
    outputs = {
        message.tool_call_id: (index, message.content)
        for index, message in enumerate(messages)
        if message.role == "tool" and message.tool_call_id
    }
    last_id, name, arguments = calls[-1]
    if last_id not in outputs:
        return messages, 0
    index, last_output = outputs[last_id]
    same = [
        call_id
        for call_id, call_name, call_arguments in calls[-WINDOW:]
        if (call_name, call_arguments) == (name, arguments)
        and call_id in outputs
        and normalized(outputs[call_id][1]) == normalized(last_output)
    ]
    if len(same) < REPEATS:
        near_miss(calls[-WINDOW:], outputs, name, arguments, last_output)
        return messages, 0
    # Measured 2026-10-31: a model ignored the appended note about 20 times in a row;
    # from REPLACE_AT repeats the duplicate output is replaced by the note alone.
    content = (
        REPLACEMENT.format(name=name, count=len(same))
        if len(same) >= REPLACE_AT
        else (last_output or "") + NOTE.format(name=name, count=len(same))
    )
    result = list(messages)
    result[index] = messages[index].model_copy(update={"content": content})
    if len(same) >= REPLACE_AT and index == len(messages) - 1:
        # Measured 2026-11-09 to 11 on a coding client: with the note inside the tool
        # output alone, models still repeated one search 24 to 36 times. A note in
        # the user's voice after the output is the last thing the model reads.
        result.append(
            messages[index].model_copy(
                update={
                    "role": "user",
                    "content": DIRECTIVE.format(name=name, count=len(same)),
                    "tool_call_id": None,
                    "tool_calls": [],
                    "name": None,
                }
            )
        )
    return result, len(same)


def _shape(value: str | None) -> str:
    return DIGITS.sub("0", normalized(value))


def near_miss(
    window: list[tuple[str, str, str]],
    outputs: dict[str, tuple[int, Any]],
    name: str,
    arguments: str,
    last_output: Any,
) -> None:
    """Log, without any content, why a repeated call was not counted as a loop.

    Measured 2026-12-10: loops of 12 to 25 identical commands reached clients while the
    repeat count never went past 7. This event says what differed: the arguments only
    in digits, or the outputs (only in digits or not, first differing line, sizes)."""
    same_name = [entry for entry in window if entry[1] == name and entry[0] in outputs]
    same_args = [entry for entry in same_name if entry[2] == arguments]
    digit_args = [
        entry
        for entry in same_name
        if DIGITS.sub("0", entry[2]) == DIGITS.sub("0", arguments)
    ]
    if len(same_args) < REPEATS and len(digit_args) < REPEATS:
        return
    compared = same_args if len(same_args) >= REPEATS else digit_args
    texts = [outputs[entry[0]][1] for entry in compared]
    previous = texts[-2] if len(texts) > 1 else None
    first_line = -1
    if isinstance(previous, str) and isinstance(last_output, str):
        old, new = (
            normalized(previous).splitlines(),
            normalized(last_output).splitlines(),
        )
        first_line = next(
            (i for i, (a, b) in enumerate(zip(old, new)) if a != b),
            min(len(old), len(new)),
        )
    logging.getLogger("atlas.api").warning(
        json.dumps(
            {
                "event": "devapi_loop_near",
                "tool": hashlib.sha256(name.encode()).hexdigest()[:8],
                "same_arguments": len(same_args),
                "same_arguments_but_digits": len(digit_args),
                "output_types": sorted({type(text).__name__ for text in texts}),
                "distinct_outputs": len(
                    {repr(normalized(t) if isinstance(t, str) else t) for t in texts}
                ),
                "distinct_outputs_but_digits": len(
                    {_shape(t) if isinstance(t, str) else repr(t) for t in texts}
                ),
                "first_differing_line": first_line,
                "sizes": [len(t) if isinstance(t, str) else -1 for t in texts][-4:],
            }
        )
    )
