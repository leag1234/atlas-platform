"""Request-scoped cancellation for browser streams.

The browser receives an unguessable identifier with the Open WebUI request body.
Only the task that owns that identifier can be cancelled; registrations disappear
when the SSE producer finishes so a later turn cannot affect an old one.
"""

import asyncio
from contextvars import ContextVar


_running: dict[str, asyncio.Task[None]] = {}
_user_cancelled: set[str] = set()
# Messages the person sent while this answer was being written ("send now",
# owner 2026-12-22), read by the loop before its next step.
_notes: dict[str, list[str]] = {}
# The identifier of the answer being written, in that answer's task.
current: ContextVar[str | None] = ContextVar("atlas_turn_token", default=None)
NOTE_MAX = 8000
NOTES_MAX = 20


def register(token: str, task: asyncio.Task[None]) -> None:
    if token in _running:
        raise ValueError("duplicate_cancel_token")
    _running[token] = task


def unregister(token: str) -> None:
    _running.pop(token, None)
    _user_cancelled.discard(token)
    _notes.pop(token, None)


def note(token: str, text: str) -> bool:
    """Leave a message for an answer still being written; False when it has ended."""
    task = _running.get(token)
    text = text.strip()
    if task is None or task.done() or not text or len(text) > NOTE_MAX:
        return False
    waiting = _notes.setdefault(token, [])
    if len(waiting) >= NOTES_MAX:
        return False
    waiting.append(text)
    return True


def take_notes() -> list[str]:
    """The messages left for the answer this task is writing, each read once."""
    token = current.get()
    return _notes.pop(token, []) if token else []


def cancel(token: str) -> bool:
    task = _running.get(token)
    if task is None or task.done():
        return False
    _user_cancelled.add(token)
    task.cancel("cancelled_by_user")
    return True


def cancelled_by_user(token: str | None) -> bool:
    return token is not None and token in _user_cancelled


def active_count() -> int:
    return len(_running)
