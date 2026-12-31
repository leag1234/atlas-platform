"""Private, atomic budget ledger. It deliberately contains no request text."""

import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Iterator, Sequence
from zoneinfo import ZoneInfo

PARIS = ZoneInfo("Europe/Paris")
# Explicit provider settings make caps off unless an operator enables one.
PROVIDER_SEARCH_LIMITS = {
    "tavily": (
        "ATLAS_TAVILY_USER_DAILY_SEARCHES",
        "ATLAS_TAVILY_GLOBAL_DAILY_SEARCHES",
        "ATLAS_TAVILY_GLOBAL_MONTHLY_SEARCHES",
    ),
    "serpapi": (
        "ATLAS_SERPAPI_USER_DAILY_SEARCHES",
        "ATLAS_SERPAPI_GLOBAL_DAILY_SEARCHES",
        "ATLAS_SERPAPI_GLOBAL_MONTHLY_SEARCHES",
    ),
    "searxng": (
        "ATLAS_SEARXNG_USER_DAILY_SEARCHES",
        "ATLAS_SEARXNG_GLOBAL_DAILY_SEARCHES",
        "ATLAS_SEARXNG_GLOBAL_MONTHLY_SEARCHES",
    ),
}


def _limit(name: str) -> Decimal | int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value: Decimal | int = Decimal(raw) if name.endswith("EUR") else int(raw)
    except (ValueError, ArithmeticError):
        return None
    return value if value > 0 else None


# The budget bucket of an API key with its own budget (api_keys.py).
OWN_BUDGET_PREFIX = "api-key:"


def _exempt_users() -> frozenset[str]:
    """Budget buckets the owner exempts from per-user caps (test accounts)."""
    raw = os.environ.get("ATLAS_BUDGET_EXEMPT_USERS", "")
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def user_from_headers(headers: object) -> str:
    """Read v0.11.3 legacy Open WebUI forwarded identity headers.

    v0.11.3 sends X-OpenWebUI-User-{Id,Email,Name,Role} unless its optional
    JWT forwarding is configured. An unverifiable JWT must not select a bucket.
    """
    get = getattr(headers, "get")
    for name in ("X-OpenWebUI-User-Id", "X-OpenWebUI-User-Email"):
        value = get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    return "unknown"


def _number(value: Decimal | int) -> str:
    return f"{Decimal(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"


def language_message(
    category: str, used: Decimal | int, limit: Decimal | int, lang: str
) -> str:
    monthly, search = "monthly" in category, "search" in category
    labels = {
        "fr": (
            ("Plafond mensuel atteint", "Il se remet à zéro le 1er du mois.")
            if monthly
            else (
                "Plafond quotidien atteint",
                "Il se remet à zéro à minuit (heure de Paris).",
            )
        ),
        "en": (
            ("Monthly limit reached", "It resets on the first day of the month.")
            if monthly
            else ("Daily limit reached", "It resets at midnight (Paris time).")
        ),
        "de": (
            ("Monatslimit erreicht", "Es wird am ersten Tag des Monats zurückgesetzt.")
            if monthly
            else (
                "Tageslimit erreicht",
                "Es wird um Mitternacht (Pariser Zeit) zurückgesetzt.",
            )
        ),
        "es": (
            ("Límite mensual alcanzado", "Se restablece el primer día del mes.")
            if monthly
            else (
                "Límite diario alcanzado",
                "Se restablece a medianoche (hora de París).",
            )
        ),
        "it": (
            ("Limite mensile raggiunto", "Si reimposta il primo giorno del mese.")
            if monthly
            else (
                "Limite giornaliero raggiunto",
                "Si reimposta a mezzanotte (ora di Parigi).",
            )
        ),
    }
    first, reset = labels.get(lang, labels["en"])
    unit = "searches" if search else "EUR"
    amount, ceiling = (
        (str(used), str(limit)) if search else (_number(used), _number(limit))
    )
    middle = {
        "fr": "utilisés sur",
        "en": "used of",
        "de": "verwendet von",
        "es": "utilizados de",
        "it": "utilizzati su",
    }.get(lang, "used of")
    return f"{first}: {amount} {unit} {middle} {ceiling} {unit}. {reset}"


def maintenance_message(lang: str) -> str:
    return {
        "fr": "Maintenance en cours.",
        "en": "Maintenance in progress.",
        "de": "Wartung läuft.",
        "es": "Mantenimiento en curso.",
        "it": "Manutenzione in corso.",
    }.get(lang, "Maintenance in progress.")


@dataclass
class BudgetRefusal(Exception):
    category: str
    used: Decimal | int
    limit: Decimal | int
    lang: str

    @property
    def message(self) -> str:
        return language_message(self.category, self.used, self.limit, self.lang)


@dataclass(frozen=True)
class CostReservation:
    user: str
    amount: Decimal
    day: str
    month: str
    enabled: bool


class DailyLedger:
    def __init__(self, path: Path | None = None, now: datetime | None = None) -> None:
        self.path = (
            path
            or Path(os.environ.get("ATLAS_DATA_DIR", "BRAIN")) / "daily-budget.sqlite"
        )
        self.now = now
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS budget_ledger (kind TEXT NOT NULL, period TEXT NOT NULL, user TEXT NOT NULL, reserved_micro INTEGER NOT NULL DEFAULT 0, measured_micro INTEGER NOT NULL DEFAULT 0, searches INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(kind, period, user))"
            )
            # The interface account id of a verified email (budget_identity.py).
            db.execute(
                "CREATE TABLE IF NOT EXISTS budget_alias (email TEXT PRIMARY KEY, bucket TEXT NOT NULL, seen_at INTEGER NOT NULL)"
            )
        self.path.chmod(0o600)

    def remember_alias(self, email: str, bucket: str) -> None:
        """Record that a person's email and interface account id are one bucket.

        Only identities the interface asserted together are recorded: its
        forwarded id and email on a chat request, or its signed-in user.
        """
        key = email.strip().casefold()
        if (
            "@" not in key
            or len(key) > 320
            or not bucket.strip()
            or len(bucket) > 200
            or "@" in bucket
            or bucket.startswith(OWN_BUDGET_PREFIX)
        ):
            return
        with self.connection() as db:
            row = db.execute(
                "SELECT bucket FROM budget_alias WHERE email=?", (key,)
            ).fetchone()
            if row is None or row[0] != bucket:
                db.execute(
                    "INSERT INTO budget_alias(email,bucket,seen_at) VALUES (?,?,?) "
                    "ON CONFLICT(email) DO UPDATE SET bucket=excluded.bucket, seen_at=excluded.seen_at",
                    (key, bucket, int(time.time())),
                )

    def alias(self, email: str) -> str | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT bucket FROM budget_alias WHERE email=?",
                (email.strip().casefold(),),
            ).fetchone()
        return str(row[0]) if row else None

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5, isolation_level="IMMEDIATE")
        try:
            with db:
                yield db
        finally:
            db.close()

    def periods(self) -> tuple[str, str]:
        paris = (self.now or datetime.now(PARIS)).astimezone(PARIS)
        return paris.date().isoformat(), paris.strftime("%Y-%m")

    def day(self) -> str:
        return self.periods()[0]

    @staticmethod
    def _total(
        db: sqlite3.Connection, kind: str, period: str, user: str | None, column: str
    ) -> int:
        if user is None:
            return int(
                db.execute(
                    f"SELECT COALESCE(SUM({column}),0) FROM budget_ledger WHERE kind=? AND period=?",
                    (kind, period),
                ).fetchone()[0]
            )
        db.execute(
            "INSERT OR IGNORE INTO budget_ledger(kind,period,user) VALUES (?,?,?)",
            (kind, period, user),
        )
        return int(
            db.execute(
                f"SELECT {column} FROM budget_ledger WHERE kind=? AND period=? AND user=?",
                (kind, period, user),
            ).fetchone()[0]
        )

    @staticmethod
    def _warn(
        user: str,
        category: str,
        before: Decimal | int,
        after: Decimal | int,
        limit: Decimal | int | None,
    ) -> None:
        if limit is None or not (
            Decimal(before) < Decimal(limit) * Decimal("0.8") <= Decimal(after)
            or Decimal(before) < Decimal(limit) <= Decimal(after)
        ):
            return
        logging.getLogger("atlas.daily_budget").warning(
            json.dumps(
                {
                    "event": "budget_threshold",
                    "user": user,
                    "category": category,
                    "used": str(after),
                    "limit": str(limit),
                }
            )
        )

    def reserve_cost(
        self,
        user: str,
        amount: Decimal,
        lang: str,
        *,
        user_limits: bool = True,
        aliases: tuple[str, ...] = (),
    ) -> CostReservation:
        # Exempt test accounts skip the per-user caps; instance caps still apply.
        # So does an API key with its own budget (bucket "api-key:<id>"): its weekly
        # key cap governs it on every path. The chat path applied the 30 EUR user
        # month to such a key while the API path did not (production, 2026-11-13).
        # aliases: other verified names of the same person (their email when the
        # bucket is their account id, budget_identity.py); exemptions list emails.
        exempt = _exempt_users()
        user_limits = (
            user_limits
            and user not in exempt
            and not any(alias in exempt for alias in aliases)
            and not user.startswith(OWN_BUDGET_PREFIX)
        )
        monthly_user_limit = _limit("ATLAS_USER_MONTHLY_EUR")
        if monthly_user_limit is None and user.startswith("k-"):
            monthly_user_limit = _limit("ATLAS_NEW_ACCOUNT_MONTHLY_EUR")
        limits = (
            (
                "daily_cost",
                "day",
                _limit("ATLAS_USER_DAILY_EUR"),
                _limit("ATLAS_GLOBAL_DAILY_EUR"),
            ),
            (
                "monthly_cost",
                "month",
                monthly_user_limit,
                _limit("ATLAS_GLOBAL_MONTHLY_EUR"),
            ),
        )
        day, month, micro = *self.periods(), int(amount * 1_000_000)
        if all(a is None and b is None for _, _, a, b in limits):
            return CostReservation(user, amount, day, month, False)
        with self.connection() as db:
            checks: list[tuple[str, int, int, Decimal | int | None]] = []
            for category, kind, user_limit, global_limit in limits:
                period = day if kind == "day" else month
                own = self._total(
                    db, kind, period, user, "reserved_micro + measured_micro"
                )
                total = self._total(
                    db, kind, period, None, "reserved_micro + measured_micro"
                )
                checks += [
                    # An API key with its own budget is capped by its weekly key cap
                    # (api_keys), not by the per-user limits; instance limits still apply.
                    (category, own, own + micro, user_limit if user_limits else None),
                    ("global_" + category, total, total + micro, global_limit),
                ]
            for category, _, used, limit in checks:
                if limit is not None and Decimal(used) / 1_000_000 > Decimal(limit):
                    raise BudgetRefusal(
                        category, Decimal(used) / 1_000_000, limit, lang
                    )
            for category, before, after, limit in checks:
                self._warn(
                    user if not category.startswith("global_") else "global",
                    category,
                    Decimal(before) / 1_000_000,
                    Decimal(after) / 1_000_000,
                    limit,
                )
            for kind, period in (("day", day), ("month", month)):
                db.execute(
                    "UPDATE budget_ledger SET reserved_micro=reserved_micro+? WHERE kind=? AND period=? AND user=?",
                    (micro, kind, period, user),
                )
        return CostReservation(user, amount, day, month, True)

    def spent_today(self, user: str) -> tuple[Decimal, Decimal | int | None]:
        """What the person's day measured so far, and their daily limit if any."""
        limited = user not in _exempt_users() and not user.startswith(OWN_BUDGET_PREFIX)
        with self.connection() as db:
            used = self._total(db, "day", self.day(), user, "measured_micro")
        return (
            Decimal(used) / 1_000_000,
            _limit("ATLAS_USER_DAILY_EUR") if limited else None,
        )

    def settle_cost(self, reservation: CostReservation, measured: Decimal) -> None:
        if not reservation.enabled:
            return
        reserve, actual = int(reservation.amount * 1_000_000), int(measured * 1_000_000)
        with self.connection() as db:
            for kind, period in (
                ("day", reservation.day),
                ("month", reservation.month),
            ):
                db.execute(
                    "INSERT OR IGNORE INTO budget_ledger(kind,period,user) VALUES (?,?,?)",
                    (kind, period, reservation.user),
                )
                db.execute(
                    "UPDATE budget_ledger SET reserved_micro=MAX(0,reserved_micro-?), measured_micro=measured_micro+? WHERE kind=? AND period=? AND user=?",
                    (reserve, actual, kind, period, reservation.user),
                )

    def _search_limits(
        self, provider: str
    ) -> tuple[Decimal | int | None, Decimal | int | None, Decimal | int | None]:
        names = PROVIDER_SEARCH_LIMITS.get(provider, ("", "", ""))
        generic = (
            "ATLAS_USER_DAILY_SEARCHES",
            "ATLAS_GLOBAL_DAILY_SEARCHES",
            "ATLAS_GLOBAL_MONTHLY_SEARCHES",
        )
        return tuple(
            _limit(one) or _limit(two) for one, two in zip(generic, names, strict=True)
        )  # type: ignore[return-value]

    def reserve_search(self, user: str, lang: str, provider: str | None = None) -> None:
        selected = (
            provider
            or os.environ.get("ATLAS_SEARCH_PROVIDER", "").split(",", 1)[0].lower()
            or "serpapi"
        )
        if selected not in PROVIDER_SEARCH_LIMITS:
            raise ValueError("invalid_search_provider")
        user_limit, daily_global, monthly_global = self._search_limits(selected)
        if user_limit is None and daily_global is None and monthly_global is None:
            return
        day, month = self.periods()
        with self.connection() as db:
            daily_kind, monthly_kind = selected + "_day", selected + "_month"
            own = self._total(db, daily_kind, day, user, "searches")
            daily = self._total(db, daily_kind, day, None, "searches")
            monthly = self._total(db, monthly_kind, month, None, "searches")
            checks = (
                ("daily_search", own, own + 1, user_limit, user),
                ("global_daily_search", daily, daily + 1, daily_global, "global"),
                (
                    "global_monthly_search",
                    monthly,
                    monthly + 1,
                    monthly_global,
                    "global",
                ),
            )
            for category, _, used, limit, _ in checks:
                if limit is not None and used > limit:
                    raise BudgetRefusal(category, used, limit, lang)
            for category, before, after, limit, subject in checks:
                self._warn(subject, category, before, after, limit)
            for kind, period in ((daily_kind, day), (monthly_kind, month)):
                db.execute(
                    "INSERT OR IGNORE INTO budget_ledger(kind,period,user) VALUES (?,?,?)",
                    (kind, period, user),
                )
                db.execute(
                    "UPDATE budget_ledger SET searches=searches+1 WHERE kind=? AND period=? AND user=?",
                    (kind, period, user),
                )

    def reserve_counted_searches(
        self,
        checks: Sequence[tuple[str, str, str, int]],
        lang: str,
        refusal: type[BudgetRefusal] = BudgetRefusal,
    ) -> None:
        """Count one search in every (category, kind, subject, limit) daily
        bucket, atomically: all of them, or none when one is full."""
        if not checks:
            return
        day = self.day()
        with self.connection() as db:
            used = [
                self._total(db, kind, day, subject, "searches")
                for _, kind, subject, _ in checks
            ]
            for (category, _, _, limit), count in zip(checks, used, strict=True):
                if count >= limit:
                    raise refusal(category, count, limit, lang)
            for (category, kind, subject, limit), count in zip(
                checks, used, strict=True
            ):
                self._warn(subject, category, count, count + 1, limit)
                db.execute(
                    "UPDATE budget_ledger SET searches=searches+1 WHERE kind=? AND period=? AND user=?",
                    (kind, day, subject),
                )

    def summary(self) -> list[dict[str, object]]:
        day, _ = self.periods()
        with self.connection() as db:
            rows = db.execute(
                "SELECT user, measured_micro, reserved_micro, searches FROM budget_ledger WHERE kind='day' AND period=? ORDER BY user",
                (day,),
            ).fetchall()
        return [
            {
                "user": user,
                "measured_eur": measured / 1_000_000,
                "reserved_eur": reserved / 1_000_000,
                "searches": searches,
            }
            for user, measured, reserved, searches in rows
        ]
