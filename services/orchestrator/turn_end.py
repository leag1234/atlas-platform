"""A Work turn is told once that a limit is near, while it can still conclude.

A turn stopped by its own limit (cost, time, steps, model calls) was never
warned: the writer worked as if it had the whole budget, and the limit fell in
the middle of a correction (production 405, two turns in a row). Before a model
call, when a limit is at least half used and leaves room for only a few more
rounds like the last one, the writer is told once to finish what it has begun
and to answer with what is done, what is checked and what remains.

Measured, never guessed: the cost of a round is what the last one cost, its
time what the last one took with its tools, its steps the calls it made.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
import logging

log = logging.getLogger(__name__)

# The rounds a turn keeps to conclude: end the change, run the tests, answer,
# and one more for what the tests find.
CONCLUDE_ROUNDS = 4

CONCLUDE = (
    "Note from the service, not from the person. This turn is near its {limit} "
    "limit: about {rounds} more step(s) fit, then it is stopped. Conclude now: "
    "end the change in progress so that every file you touched works, begin "
    "nothing new, run the tests once if there are some, then answer. Say what "
    "is changed, what was checked and its result, and what remains to be done."
)


@dataclass
class Meter:
    """What the turn has used of one limit, and what a round takes of it."""

    limit: str
    used: float
    ceiling: float
    round: float

    def rounds(self) -> int | None:
        """The rounds that still fit; None when the limit is not near (less
        than half used) or cannot be measured yet."""
        if self.round <= 0 or self.used * 2 < self.ceiling:
            return None
        return max(0, int((self.ceiling - self.used) / self.round))


def cost(spent: Decimal, held: Decimal, ceiling: Decimal, last: Decimal) -> Meter:
    """The cost: a call is refused when what it holds does not fit, so the
    last round needs that much whatever it then costs."""
    return Meter(
        "cost",
        float(spent + max(Decimal(0), held - last)),
        float(ceiling),
        float(last),
    )


def told(meters: list[Meter]) -> str | None:
    """What the writer is told, for the nearest limit; None while every limit
    leaves more rounds than a conclusion needs."""
    near = [
        (rounds, meter.limit)
        for meter in meters
        if (rounds := meter.rounds()) is not None and rounds <= CONCLUDE_ROUNDS
    ]
    if not near:
        return None
    rounds, limit = min(near)
    log.warning(
        json.dumps({"event": "work_told_to_conclude", "limit": limit, "rounds": rounds})
    )
    return CONCLUDE.format(limit=limit, rounds=max(1, rounds))
