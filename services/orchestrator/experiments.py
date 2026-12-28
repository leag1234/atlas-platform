"""Request-scoped overrides for harness measurement switches."""

from __future__ import annotations

from collections.abc import Iterable
from contextvars import ContextVar
import logging
import os


APPLIED_HEADER = "X-Atlas-Experiment-Applied"
_overrides: ContextVar[tuple[str, ...] | None] = ContextVar(
    "atlas_experiment_overrides", default=None
)


def _configured() -> tuple[str, ...]:
    return tuple(
        part.strip().casefold()
        for part in os.environ.get("ATLAS_EXPERIMENT_ACCOUNTS", "").split(",")
        if part.strip()
    )


def _measurement_account(identities: Iterable[object]) -> bool:
    entries = _configured()
    if not entries:
        return False
    # Each entry is an account name or prefix, like ATLAS_SEARCH_TEST_PREFIXES:
    # the authenticated identity is the account's full address.
    for identity in identities:
        value = str(identity).strip().casefold()
        if value and any(value.startswith(entry) for entry in entries):
            return True
    return False


# Switches that take one of their own named values instead of on or off.
VALUED: dict[str, frozenset[str]] = {
    # The examiner's mode (examiner_turn.mode).
    "ATLAS_EXAMINER": frozenset({"off", "shadow", "govern"}),
}


def _parse(header: str) -> tuple[dict[str, str], int]:
    parsed: dict[str, str] = {}
    unknown = 0
    for part in header.split(","):
        name, separator, value = part.partition("=")
        name, value = name.strip(), value.strip().lower()
        if not separator or value not in VALUED.get(name, {"on", "off"}):
            continue
        if name in VALUED or name in {
            "ATLAS_SECOND_READING",
            "ATLAS_ACTION_CLAIMS",
            "ATLAS_INVISIBLE_REVIEW",
            "ATLAS_LOCATION_RECHECK",
            "ATLAS_API_HARNESS",
            "ATLAS_API_CONTINUE",
            "ATLAS_DEGRADED_ANSWERS",
            "ATLAS_FILE_ANSWER_SUBSTANCE",
            "ATLAS_DOCUMENT_WORK",
            "ATLAS_HOLD_RESEARCH",
            "ATLAS_HOLD_ON_SOURCES",
            "ATLAS_CHAT_CONTEXT",
            "ATLAS_CHAT_STATE",
            "ATLAS_CHAT_RECALL",
            "ATLAS_GROUNDING",
            "ATLAS_UNSOURCED_DETAILS",
            "ATLAS_EXPECTATIONS",
            "ATLAS_ANSWER_CONSTRAINTS",
            "ATLAS_CONSTRAINTS_BEFORE",
            "ATLAS_SOURCE_FAITHFULNESS",
            "ATLAS_ENTITY_CONTEXT",
        }:
            parsed[name] = value
        elif name:
            unknown += 1
    return parsed, unknown


def bind(header: str, identities: Iterable[object]) -> tuple[str, ...]:
    """Set this request's overrides and return their wire names."""
    parsed, unknown = _parse(header)
    if unknown:
        logging.getLogger("atlas.experiments").info(
            "unknown_experiment_switches", extra={"count": unknown}
        )
    if not parsed or not _measurement_account(identities):
        return ()
    applied = tuple(f"{name}={value}" for name, value in parsed.items())
    _overrides.set(applied)
    return applied


def reset() -> None:
    """Clear the current request's overrides."""
    _overrides.set(None)


def applied() -> tuple[str, ...]:
    return _overrides.get() or ()


def switch(name: str, env_default: str) -> str:
    for override in _overrides.get() or ():
        switch_name, separator, value = override.partition("=")
        if separator and switch_name == name:
            return value
    return env_default


def layer_switch(name: str, env_default: str, off_value: str) -> str:
    """Read a check layer, turning it off only for a measurement account."""
    for override in _overrides.get() or ():
        switch_name, separator, value = override.partition("=")
        if separator and switch_name == name and value == "off":
            return off_value
    return os.environ.get(name, env_default)
