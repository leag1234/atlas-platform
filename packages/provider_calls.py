"""Per-request record of the calls that can reach a model provider.

API key billing keeps the full reservation as the charge when a request ends while a
provider call may have consumed tokens that were never reported (a call cut in flight,
a transport failure). Every egress that can reach a model provider (the model gateway
and the retrieval service) marks the current request before it sends, then records how
the call came back: answered with its measured cost, or refused by the gateway before
any provider output. A request whose every call came back in one of these two ways
knows what it consumed, so a refusal (budget, quota, provider unavailable) or a failure
before the answer is charged that measured cost, never the reservation held for the
answer it did not produce. A request refused before any such call consumed nothing.
When an egress knows the call's own token-and-price ceiling, it records that bound;
the request's unknown-cost charge is then the sum of the bounds still pending, capped
by the turn reservation. A pending call without a bound keeps the conservative
whole-reservation behaviour.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation


@dataclass
class ProviderCalls:
    started: bool = False
    # Calls sent whose outcome never came back: their cost is unknown.
    pending: int = 0
    # Upper bounds of those calls, when the egress can price its own request.
    pending_bounds: list[Decimal | None] = field(default_factory=list)
    # Cost the calls reported when they came back, plus costs priced outside the
    # gateway (OCR pages): what the request consumed so far.
    measured: Decimal = field(default_factory=lambda: Decimal(0))

    @property
    def unmeasured(self) -> bool:
        """True while a sent call may have consumed tokens nobody measured."""
        return self.pending > 0

    def answered(self, cost: object = None, bound: object = None) -> None:
        """One sent call came back: with its reported cost, or refused (no cost).

        `bound` is the ceiling the egress gave when it marked that call: it releases
        that call's own bound, so calls answered out of order leave the right ones."""
        self.pending = max(0, self.pending - 1)
        value = _bound(bound)
        if value in self.pending_bounds:
            self.pending_bounds.remove(value)
        elif self.pending_bounds:
            self.pending_bounds.pop()
        self.add(cost)

    @property
    def pending_bound(self) -> Decimal | None:
        """The known cost ceiling of every pending call, or None if one is unknown."""
        if not self.pending:
            return None
        if len(self.pending_bounds) != self.pending:
            return None
        bounds = [bound for bound in self.pending_bounds if bound is not None]
        if len(bounds) != self.pending:
            return None
        return sum(bounds, Decimal(0))

    def add(self, cost: object) -> None:
        """Add a cost measured for this request (ignored when absent or invalid)."""
        if cost is None or isinstance(cost, bool):
            return
        try:
            value = Decimal(str(cost))
        except (InvalidOperation, ValueError):
            return
        if value.is_finite() and value > 0:
            self.measured += value


_current: ContextVar[ProviderCalls | None] = ContextVar("provider_calls", default=None)


def track() -> ProviderCalls:
    """Start a fresh record for the current request; child tasks share it."""
    return use(ProviderCalls())


def use(calls: ProviderCalls) -> ProviderCalls:
    """Bind an existing record in the current context (for example a stream task)."""
    _current.set(calls)
    return calls


_bound_next: ContextVar[Decimal | None] = ContextVar(
    "provider_call_bound", default=None
)


@contextmanager
def bounded(cost: object) -> Iterator[None]:
    """Calls sent inside this block may cost at most `cost` each (their own ceiling)."""
    token = _bound_next.set(_bound(cost))
    try:
        yield
    finally:
        _bound_next.reset(token)


def call_bound() -> Decimal | None:
    """The ceiling of a call sent now, or None when its caller gave none."""
    return _bound_next.get()


def mark_started(bound: object = None) -> ProviderCalls | None:
    """Record one call about to be sent, with its known cost ceiling if any."""
    calls = _current.get()
    if calls is not None:
        calls.started = True
        calls.pending += 1
        calls.pending_bounds.append(_bound(bound))
    return calls


def _bound(bound: object) -> Decimal | None:
    """A call's cost ceiling as a finite non-negative Decimal, or None when unknown."""
    if bound is None or isinstance(bound, bool):
        return None
    try:
        value = Decimal(str(bound))
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() and value >= 0 else None


def settle_unknown(
    measured: Decimal, bound: Decimal | None, reserved: Decimal
) -> Decimal:
    """Charge measured spend plus pending call bounds, capped by the reservation.

    Measured spend is never reduced: a turn that already measured more than its
    reservation pays what it measured."""
    if bound is None:
        return max(measured, reserved)
    return max(measured, min(measured + bound, reserved))


def add_cost(cost: object) -> None:
    """Record a cost priced outside the gateway answers (for example OCR pages)."""
    calls = _current.get()
    if calls is not None:
        calls.add(cost)
