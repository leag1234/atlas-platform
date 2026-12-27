"""A Work tool that keeps failing the same way must not burn the turn.

The loop already stops a call repeated with identical arguments. A model that
changes its arguments a little each time and gets the same refusal was not
seen: on staging one turn sent 17 document publications, 15 of them refused
(most with the same named reason), for 249 seconds and 0.35 EUR where the
other turns cost 0.01 to 0.05 (2026-11-12).

A failure is counted per tool and per error code. A success of that tool clears
its counts, and a different error has its own count, so a retry that makes
progress is never cut. From SAME_FAILURE_NUDGE failures the tool result tells
the model to change approach.

Hand-back (ATLAS_REPEAT_HANDBACK, on by default): the count that told the model
to change approach hands it the step with what it needs to change it: the
failing tool, the error code, the tool's declared parameters when the error is
a validation report, and the other tools it can use, or to deliver what exists.
An internal count never ends a task that can still be done: the turn then stops
only when it cannot afford another round (the time of a writing call and a
publication, its model calls and cost: work_delivery.DeliverableGuard) or when
the model sends again, after the hand-back, a call it already sent and that
failed the same way (IDENTICAL_AFTER_HANDBACK times). Off, the turn stops at
SAME_FAILURE_STOP as before and the person gets the explanation of a stopped
Work turn, with what was produced.
"""

from collections.abc import Callable, Mapping
import json
import logging
import os
import re
from typing import Any

# Failures of one tool with one error code, without a success of that tool in
# between, before the model is told to change approach, and before the turn stops.
SAME_FAILURE_NUDGE = 3
SAME_FAILURE_STOP = 5
STOP_REASON = "repeated_tool_failure"
NOTE_KEY = "repeated_failure"
# After the hand-back: a call already sent that fails again the same way, this
# many times, is a loop and stops the turn.
IDENTICAL_AFTER_HANDBACK = 2
# The declared parameters quoted in a hand-back, at most this many characters.
SCHEMA_CHARS = 2000
# Why a repeated failure stopped the turn (logged with the stop).
STOP_IDENTICAL = "identical_call_after_handback"
STOP_UNAFFORDABLE = "no_affordable_round"
STOP_THRESHOLD = "same_failure_threshold"


def handback_enabled() -> bool:
    """ATLAS_REPEAT_HANDBACK: on unless set to 0 or off (today's stop at five)."""
    return os.environ.get("ATLAS_REPEAT_HANDBACK", "1").strip().lower() not in {
        "0",
        "off",
    }


def round_affordable(tools: object) -> bool:
    """Whether the turn can still pay one more attempt (DeliverableGuard.affordable)."""
    from services.orchestrator.work_delivery import DeliverableGuard

    return DeliverableGuard(lambda: False, None, tools=tools).affordable()


def declared_tools(tools: object, model: object) -> dict[str, dict[str, Any]]:
    """The function declarations of the turn, by name, the ones offered now first.

    A Work turn's selection holds every declaration of its groups (catalog)
    and the names last shown to the model; other turns declare on the model.
    """
    selection = getattr(tools, "selection", None)
    catalog = getattr(selection, "catalog", None)
    declared: list[object] = []
    if isinstance(catalog, dict):
        shown = getattr(selection, "shown", ()) or ()
        names = [*shown, *(name for name in catalog if name not in shown)]
        declared = [catalog[name] for name in names]
    else:
        listed = getattr(model, "tools", None)
        declared = list(listed) if isinstance(listed, list) else []
    result: dict[str, dict[str, Any]] = {}
    for entry in declared:
        function = entry.get("function") if isinstance(entry, dict) else None
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            result.setdefault(str(function["name"]), function)
    return result


def offered_now(tools: object, model: object) -> list[str]:
    """The tool names the model can call at its next step."""
    selection = getattr(tools, "selection", None)
    shown = getattr(selection, "shown", None)
    if isinstance(getattr(selection, "catalog", None), dict) and shown:
        return [str(name) for name in shown]
    return list(declared_tools(tools, model))


def validation_failure(output: Mapping[str, object]) -> bool:
    """A refusal of the call's arguments: the tool's argument code, or the
    report pydantic writes for a model's arguments ("2 validation errors for
    X"), whose masked first line error_code keeps."""
    if output.get("error") == "invalid_tool_arguments":
        return True
    code = error_code(output) or ""
    return code.startswith("# validation error")


# A failed read, search or fetch is a result the model writes with (see
# open_failures in code_mode.py): it is told to change approach, and these
# tools have their own quotas, but the turn is not stopped for them.
RELAYED = frozenset({"read_file", "web_search", "web_fetch"})


def relayed_failure_tools() -> frozenset[str]:
    """Tools whose error is a result to relay, not a broken step."""
    # A machine tool's refusal is a sentence for the person (key not installed
    # yet, host key changed): their next step, not a broken turn.
    from services.orchestrator.work_machine_tools import NAMES

    return RELAYED | frozenset(NAMES)


def stops_on_repeat(tool: str, code: str) -> bool:
    """Whether repeating this failure of this tool stops the turn.

    A machine out of reach (local address, no answer) is a relayed sentence
    too, but no other call changes it: retried, it burnt a turn to its wall
    clock on staging (2026-11-13).
    """
    from services.orchestrator.work_machine_tools import UNREACHABLE

    if explained_limit(code):
        return False
    return tool not in relayed_failure_tools() or code in UNREACHABLE


def family(tool: str) -> str:
    """The machine tools share their counts: one machine, five ways to retry it."""
    from services.orchestrator.work_machine_tools import NAMES

    return "machine tools" if tool in NAMES else tool


def explained_limit(code: str) -> bool:
    """A limit of the person's machine (busy, minutes used up).

    It has its own explanation when the turn ends; stopping here would replace
    it by the general one.
    """
    from services.orchestrator.code_mode import MACHINE_LIMITS

    return code in MACHINE_LIMITS


def error_code(output: Mapping[str, object]) -> str | None:
    """The stable part of a tool error; None when the result is not an error.

    Tool errors are a code ("tool_not_selected"), a sentence that starts with
    its named reason, or a validation report whose first line carries a count.
    The first line with its standalone numbers masked is the same for two
    failures of the same kind and differs between two kinds; a number inside a
    name (a file, a cell) is part of the name.
    """
    error = output.get("error")
    if not error:
        return None
    text = error if isinstance(error, str) else json.dumps(error, sort_keys=True)
    lines = text.strip().splitlines()
    first = lines[0].strip() if lines else ""
    return re.sub(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])", "#", first)[:200]


class RepeatedFailures:
    """Counts of the same failure of the same tool within one turn."""

    def __init__(self, handback: bool | None = None) -> None:
        self.counts: dict[tuple[str, str], int] = {}
        self.handback = handback_enabled() if handback is None else handback
        # The arguments of every failed call, per tool family and error code,
        # and how many already-sent calls failed again after the hand-back.
        self.sent: dict[tuple[str, str], set[str]] = {}
        self.repeated: dict[tuple[str, str], int] = {}
        # Why the last stop was decided (STOP_* codes), for the log.
        self.stop_reason = ""

    def record(
        self,
        tool: str,
        output: Mapping[str, object],
        *,
        arguments: str | None = None,
        affordable: Callable[[], bool] | None = None,
        schema: Mapping[str, object] | None = None,
        alternatives: list[str] | None = None,
    ) -> tuple[dict[str, object], int]:
        """The result the model reads, and the count when the turn must stop (else 0).

        arguments are the call's canonical arguments (None: unknown, never a
        repeat); affordable says whether another round fits in the turn
        (None: it does); schema and alternatives are the failing tool's
        declaration and the other tools the model can call now.
        """
        code = error_code(output)
        group = family(tool)
        if code is None:
            for key in [key for key in self.counts if key[0] == group]:
                del self.counts[key]
                self.sent.pop(key, None)
                self.repeated.pop(key, None)
            return dict(output), 0
        key = group, code
        count = self.counts[key] = self.counts.get(key, 0) + 1
        seen = self.sent.setdefault(key, set())
        again = arguments is not None and arguments in seen
        if arguments is not None:
            seen.add(arguments)
        if count < SAME_FAILURE_NUDGE:
            return dict(output), 0
        stops = stops_on_repeat(tool, code)
        if not self.handback or not stops:
            note = (
                f"{tool} has now failed {count} times in this turn with the same "
                "error. Another variant of the same call will fail the same way: do "
                "not send one. Read the error and change approach: do what it asks, "
                "simplify the input, use another tool, or finish with what exists "
                "and say plainly what could not be done."
            )
            if stops:
                note += f" At {SAME_FAILURE_STOP} such failures the turn stops."
            stop = stops and count >= SAME_FAILURE_STOP
            self.stop_reason = STOP_THRESHOLD if stop else ""
            return {**output, NOTE_KEY: note}, count if stop else 0
        if count > SAME_FAILURE_NUDGE and again:
            self.repeated[key] = self.repeated.get(key, 0) + 1
        if self.repeated.get(key, 0) >= IDENTICAL_AFTER_HANDBACK:
            self.stop_reason = STOP_IDENTICAL
        elif count >= SAME_FAILURE_STOP and affordable is not None and not affordable():
            self.stop_reason = STOP_UNAFFORDABLE
        else:
            self.stop_reason = ""
        note = self.handback_note(tool, code, count, output, schema, alternatives or [])
        if count == SAME_FAILURE_NUDGE:
            logging.getLogger(__name__).info(
                json.dumps(
                    {
                        "event": "repeated_failure_handback",
                        "tool": tool,
                        "count": count,
                        "validation": validation_failure(output),
                    }
                )
            )
        return {**output, NOTE_KEY: note}, count if self.stop_reason else 0

    @staticmethod
    def handback_note(
        tool: str,
        code: str,
        count: int,
        output: Mapping[str, object],
        schema: Mapping[str, object] | None,
        alternatives: list[str],
    ) -> str:
        """The instruction that hands the step back to the model."""
        parts = [
            f"{tool} has failed {count} times in this turn with the same error "
            f"({code}). The next step is yours: a variant of the same call will "
            "fail the same way, and repeating calls that already failed "
            "ends the turn."
        ]
        parameters = schema.get("parameters") if schema is not None else None
        if validation_failure(output) and isinstance(parameters, Mapping):
            text = json.dumps(parameters, ensure_ascii=False, sort_keys=True)
            parts.append(
                f"Its arguments must match this declared schema: "
                f"{text[:SCHEMA_CHARS]}"
                + (" (cut)" if len(text) > SCHEMA_CHARS else "")
                + "."
            )
        others = [name for name in alternatives if name != tool]
        parts.append(
            "Do one of these: fix the arguments as the error says"
            + (
                f", use another tool for the same result ({', '.join(others)})"
                if others
                else ""
            )
            + ", or deliver what already exists and say plainly what is missing."
        )
        return " ".join(parts)
