"""Where the examiner's full results are kept: one per Work session and turn.

The journal's event holds counts only (examiner_turn.log_event). The exam,
the verdicts with their evidence and the observation hold the person's words
and the content of their files: they stay in the instance's data directory,
as the expectations ledger does (expectations.py), in a store of their own,
with the same retention.

    from services.orchestrator import examiner_store
    examiner_store.results()                      # latest results, any session
    examiner_store.results("<work session id>")   # one session, latest first
"""

from __future__ import annotations

from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
from typing import Any

log = logging.getLogger(__name__)

# The expectations ledger's retention (expectations.RETENTION_DAYS).
RETENTION_DAYS = 30
LISTED = 200


def _root() -> Path:
    return Path(os.environ.get("ATLAS_DATA_DIR", "BRAIN")) / "examiner"


def _connect() -> sqlite3.Connection:
    directory = _root()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "results.sqlite"
    db = sqlite3.connect(path, timeout=5)
    db.execute(
        "CREATE TABLE IF NOT EXISTS results (session TEXT NOT NULL, turn INTEGER "
        "NOT NULL, updated_at INTEGER NOT NULL, body TEXT NOT NULL, "
        "PRIMARY KEY (session, turn))"
    )
    path.chmod(0o600)
    return db


def save(session: str, turn: int, body: dict[str, Any]) -> None:
    """Store the result of one turn of a Work session (a later run of the same
    turn replaces it); never raises."""
    try:
        with closing(_connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO results VALUES (?, ?, ?, ?)",
                (
                    session,
                    turn,
                    int(time.time()),
                    json.dumps(body, ensure_ascii=False, default=str),
                ),
            )
            db.execute(
                "DELETE FROM results WHERE updated_at < ?",
                (int(time.time()) - RETENTION_DAYS * 86400,),
            )
    except (OSError, sqlite3.Error, TypeError, ValueError) as error:
        log.warning("examiner_save_failed error=%s", type(error).__name__)


def results(session: str | None = None, limit: int = LISTED) -> list[dict[str, Any]]:
    """Stored results, latest first: of one Work session, or of all. Each is
    the stored body with "session", "turn" and "updated_at"."""
    query = "SELECT session, turn, updated_at, body FROM results"
    arguments: tuple[Any, ...] = ()
    if session is not None:
        query += " WHERE session = ?"
        arguments = (session,)
    query += " ORDER BY updated_at DESC, turn DESC LIMIT ?"
    try:
        with closing(_connect()) as db:
            rows = db.execute(query, (*arguments, max(1, limit))).fetchall()
    except (OSError, sqlite3.Error) as error:
        log.warning("examiner_load_failed error=%s", type(error).__name__)
        return []
    found: list[dict[str, Any]] = []
    for name, turn, updated_at, body in rows:
        try:
            value = json.loads(body)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(
                {**value, "session": name, "turn": turn, "updated_at": updated_at}
            )
    return found


def earlier(session: str, turn: int) -> dict[str, Any] | None:
    """The latest stored result of a session before a turn, or None."""
    for value in results(session):
        if isinstance(value.get("turn"), int) and value["turn"] < turn:
            return value
    return None


def latest(session: str, conversation: str = "") -> dict[str, Any] | None:
    """The latest stored result of a session, whatever its turn (a turn run
    again after a failure stores under the same turn), or None. A session
    that holds none yet takes the latest result of its conversation, when
    one is named: the work goes on there under another session."""
    found = results(session, 1)
    if found:
        return found[0]
    if not conversation:
        return None
    for value in results():
        if value.get("conversation") == conversation:
            return value
    return None
