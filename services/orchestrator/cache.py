"""Disk cache and conservative, atomic monthly search reservations."""

from contextlib import contextmanager
from packages.limits import LimitError
from collections.abc import Iterator
import hashlib
import itertools
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import cast

# Every this many writes in a process, expired entries are deleted.
PRUNE_EVERY = 200
_PUTS = itertools.count(1)


# Local monthly credit ceiling of a metered search provider without an operator setting.
DEFAULT_MONTHLY_CREDITS = 900


class Cache:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, expires REAL, value TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS quota (month TEXT PRIMARY KEY, used INTEGER NOT NULL)"
            )

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=1, isolation_level="IMMEDIATE")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def key(value: object) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def get(self, key: str) -> dict[str, object] | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT value FROM cache WHERE key=? AND expires>?", (key, time.time())
            ).fetchone()
        return cast(dict[str, object], json.loads(row[0])) if row else None

    def put(self, key: str, value: dict[str, object], ttl: int) -> None:
        with self.connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO cache VALUES (?,?,?)",
                (key, time.time() + ttl, json.dumps(value)),
            )
            # Expired rows are never read again; without this the file only
            # grew (staging 2026-11-15: 2468 rows, 85 % of them expired).
            if next(_PUTS) % PRUNE_EVERY == 0:
                db.execute("DELETE FROM cache WHERE expires<=?", (time.time(),))

    @staticmethod
    def credit_cap(provider: str) -> int:
        """The local monthly credit ceiling of a metered provider.

        The operator's monthly allowance (ATLAS_<PROVIDER>_GLOBAL_MONTHLY_SEARCHES,
        counted in the provider's own credits) when set, else 900. A fixed 900
        kept Tavily off for the rest of the month after about 450 advanced
        searches while the plan had 4000 credits (staging 2026-12-08).
        """
        raw = os.environ.get(f"ATLAS_{provider.upper()}_GLOBAL_MONTHLY_SEARCHES", "")
        try:
            value = int(raw.strip())
        except ValueError:
            return DEFAULT_MONTHLY_CREDITS
        return value if value > 0 else DEFAULT_MONTHLY_CREDITS

    def reserve_search(self, provider: str = "serpapi", *, credits: int = 1) -> None:
        if credits not in (1, 2):
            raise ValueError("invalid_search_credits")
        month = time.strftime("%Y-%m", time.gmtime())
        if provider not in {"serpapi", "tavily", "searxng"}:
            raise ValueError("invalid_search_provider")
        # SearXNG runs in our own stack.  It has no purchased-query allowance;
        # keeping this explicit prevents a metered provider's counter from
        # denying an otherwise local search.
        if provider == "searxng":
            return
        if provider != "serpapi":
            month = provider + ":" + month
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO quota VALUES (?,0)", (month,))
            if (
                db.execute(
                    "UPDATE quota SET used=used+? WHERE month=? AND used+?<=?",
                    (credits, month, credits, self.credit_cap(provider)),
                ).rowcount
                != 1
            ):
                used = db.execute(
                    "SELECT used FROM quota WHERE month=?", (month,)
                ).fetchone()[0]
                raise LimitError(
                    "quota_exceeded",
                    used + credits,
                    self.credit_cap(provider),
                    "monthly search credits",
                )

    def search_credits_left(self, provider: str, *, credits: int = 1) -> bool:
        """Whether reserve_search would accept, without reserving anything."""
        if provider == "searxng":
            return True
        month = time.strftime("%Y-%m", time.gmtime())
        if provider != "serpapi":
            month = provider + ":" + month
        with self.connection() as db:
            row = db.execute(
                "SELECT used FROM quota WHERE month=?", (month,)
            ).fetchone()
        return (int(row[0]) if row else 0) + credits <= self.credit_cap(provider)
