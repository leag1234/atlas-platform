"""Nudge a coding agent out of a tool-call loop (owner request 2026-10-31).

The API is stateless, so the rule reads the history alone. When the newest tool call has
the same name and digit-masked arguments as at least ``REPEATS - 1`` earlier calls among
the last ``WINDOW`` calls, and all of them returned the same digit-masked output (timing
lines ignored), a short note is appended to the newest tool output asking the model to
change approach. Measured on 2026-10-31: a coding worker received the same empty search
result 472 times and reran the search each time. Repeated calls whose outputs really
differ (tests rerun after an edit, a build that progresses) are never touched."""

import hashlib
import json
import logging
import re
from typing import Any

WINDOW = 12
REPEATS = 3
PAGING_CALLS = 6
READ_FLOOD_CALLS = 40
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
PAGING_NOTE = (
    "\n\n[Atlas note: you are reading this in small slices. Read the whole content "
    "once, or search for what is needed, then act.]"
)
SAME_FAILURE_NOTE = (
    "\n\n[Atlas note: different calls to this tool keep returning this same output. If it "
    "is an error, change method (for an edit: write the file with another tool or a "
    "script) and do not retry it unchanged.]"
)
READ_FLOOD_NOTE = (
    "\n\n[Atlas note: many reads have not changed a file. Give a short plan, make "
    "the first edit, or report what blocks the task.]"
)
# The status line of a coding client's shell tool: the command succeeded.
CLEAN_EXIT = "Process exited with code 0\n"
TIMING = re.compile(r"^(?:Chunk ID: \S+|Wall time: [\d.]+ seconds?)\n", re.MULTILINE)
DIGITS = re.compile(r"\d+")
EDIT_TOOL = re.compile(r"(?:edit|write|patch)", re.IGNORECASE)


def normalized(output: str | None) -> str:
    return TIMING.sub("", output or "")


def _masked(value: Any) -> str:
    return DIGITS.sub("0", normalized(value) if isinstance(value, str) else repr(value))


def _same_output(left: Any, right: Any) -> bool:
    if isinstance(left, str) or isinstance(right, str):
        return normalized(left) == normalized(right)
    return repr(left) == repr(right)


def _note_once(content: Any, note: str) -> Any:
    if not isinstance(content, str):
        return content
    return content if note in content else content + note


def _log_note(kind: str) -> None:
    logging.getLogger("atlas.api").warning(
        json.dumps({"event": "devapi_loop_note", "kind": kind})
    )


def nudge_messages(
    messages: list[Any], tools: list[Any] | None = None
) -> tuple[list[Any], int]:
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
    window_calls = calls[-WINDOW:]
    same = [
        call_id
        for call_id, call_name, call_arguments in window_calls
        if call_name == name
        and DIGITS.sub("0", call_arguments) == DIGITS.sub("0", arguments)
        and call_id in outputs
        and _masked(outputs[call_id][1]) == _masked(last_output)
    ]
    # Hiding a result and refusing the session need an exact repeat: calls whose results
    # differ only in digits (a progress counter, a timestamp) may be real progress, so
    # they get the note only (CI 2026-12-14: twelve polls of a changing counter).
    exact = [
        call_id
        for call_id, call_name, call_arguments in window_calls
        if (call_name, call_arguments) == (name, arguments)
        and call_id in outputs
        and _same_output(outputs[call_id][1], last_output)
    ]
    if len(same) < REPEATS:
        near_miss(window_calls, outputs, name, arguments, last_output)
    already_noted = {
        note: _already_noted(messages, outputs, note)
        for note in (PAGING_NOTE, SAME_FAILURE_NOTE, READ_FLOOD_NOTE)
    }
    content = (last_output or "") if isinstance(last_output, str) else last_output
    if len(same) < REPEATS:
        content = _paging_note(
            window_calls, outputs, name, arguments, content, already_noted[PAGING_NOTE]
        )
        content = _same_failure_note(
            window_calls,
            outputs,
            last_id,
            name,
            arguments,
            content,
            already_noted[SAME_FAILURE_NOTE],
        )
    content = _read_flood_note(
        calls, outputs, tools, content, already_noted[READ_FLOOD_NOTE]
    )
    if len(same) < REPEATS:
        return messages if content == last_output else _updated(
            messages, index, content
        ), 0

    _log_note("repeat")
    if len(exact) < REPEATS:
        # Same shape once digits are masked, but not an exact repeat: note only.
        noted = (last_output or "") + NOTE.format(name=name, count=len(same))
        return _updated(messages, index, noted), 0
    # Measured 2026-10-31: a model ignored the appended note about 20 times in a row;
    # from REPLACE_AT repeats the duplicate output is replaced by the note alone.
    content = (
        REPLACEMENT.format(name=name, count=len(exact))
        if len(exact) >= REPLACE_AT
        else (last_output or "") + NOTE.format(name=name, count=len(exact))
    )
    result = _updated(messages, index, content)
    if len(exact) >= REPLACE_AT and index == len(messages) - 1:
        # Measured 2026-11-09 to 11 on a coding client: with the note inside the tool
        # output alone, models still repeated one search 24 to 36 times. A note in
        # the user's voice after the output is the last thing the model reads.
        result.append(
            messages[index].model_copy(
                update={
                    "role": "user",
                    "content": DIRECTIVE.format(name=name, count=len(exact)),
                    "tool_call_id": None,
                    "tool_calls": [],
                    "name": None,
                }
            )
        )
    return result, len(exact)


def _updated(messages: list[Any], index: int, content: Any) -> list[Any]:
    result = list(messages)
    result[index] = messages[index].model_copy(update={"content": content})
    return result


def _paging_note(
    window: list[tuple[str, str, str]],
    outputs: dict[str, tuple[int, Any]],
    name: str,
    arguments: str,
    content: Any,
    already_noted: bool,
) -> Any:
    calls = [
        outputs[call_id][1]
        for call_id, call_name, call_arguments in window
        if call_name == name
        and DIGITS.sub("0", call_arguments) == DIGITS.sub("0", arguments)
        and call_id in outputs
    ]
    distinct = {
        normalized(output) if isinstance(output, str) else repr(output)
        for output in calls
    }
    if already_noted or len(calls) < PAGING_CALLS or len(distinct) < 2:
        return content
    _log_note("paging")
    return _note_once(content, PAGING_NOTE)


def _same_failure_note(
    window: list[tuple[str, str, str]],
    outputs: dict[str, tuple[int, Any]],
    last_id: str,
    name: str,
    arguments: str,
    content: Any,
    already_noted: bool,
) -> Any:
    """Commands that succeed often print the same thing (nothing at all, or a short
    confirmation): an empty or cleanly exited output is never called a failure."""
    del arguments
    last = outputs[last_id][1]
    if not isinstance(last, str) or not last.strip() or CLEAN_EXIT in last:
        return content
    same = [
        call_id
        for call_id, call_name, _ in window
        if call_name == name
        and call_id in outputs
        and _same_output(outputs[call_id][1], last)
    ]
    if already_noted or len(same) < REPEATS:
        return content
    _log_note("same_failure")
    return _note_once(content, SAME_FAILURE_NOTE)


def _read_flood_note(
    calls: list[tuple[str, str, str]],
    outputs: dict[str, tuple[int, Any]],
    tools: list[Any] | None,
    content: Any,
    already_noted: bool,
) -> Any:
    if already_noted or tools is None or len(calls) < READ_FLOOD_CALLS:
        return content
    edit_names = {
        tool.function.name for tool in tools if EDIT_TOOL.search(tool.function.name)
    }
    recent = calls[-READ_FLOOD_CALLS:]
    if not edit_names or any(
        call_id in outputs and name in edit_names for call_id, name, _ in recent
    ):
        return content
    _log_note("read_flood")
    return _note_once(content, READ_FLOOD_NOTE)


def _already_noted(
    messages: list[Any], outputs: dict[str, tuple[int, Any]], note: str
) -> bool:
    return any(
        isinstance(message.content, str) and note in message.content
        for message in messages
        if message.role == "tool" and message.tool_call_id in outputs
    )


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
