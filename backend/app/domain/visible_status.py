"""The four states the owner sees, with their detail in words. Pure functions, no I/O.

This is the only place that translates the engine's states (``app.domain.status``) for the
interface (CLAUDE.md, "Estados que ve el dueño"): screens and lists never do it themselves.

* **Atrasado**: owes money, and both the due date and the grace days have passed.
* **Pendiente**: owes money and is still on time: not due yet, within the grace days, or with an
  agreed date that has not passed. An agreed date that passed no longer protects, whether or not
  anybody marked it as broken; the grace days still do.
* **Al día**: owes nothing, even with an agreement that nobody closed.
* **Vacío**: the unit has no tenant.

A reported payment (automation, off in v1) never changes what the owner sees: only a payment the
owner recorded or confirmed does.
"""

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum

from app.domain.formatting import format_days, format_dop, format_short_date
from app.domain.ledger import ZERO
from app.domain.status import StatusInput, TenantState, tenant_status


class VisibleState(StrEnum):
    OVERDUE = "overdue"
    PENDING = "pending"
    UP_TO_DATE = "up_to_date"
    VACANT = "vacant"


LABELS = {
    VisibleState.OVERDUE: "Atrasado",
    VisibleState.PENDING: "Pendiente",
    VisibleState.UP_TO_DATE: "Al día",
    VisibleState.VACANT: "Vacío",
}

# Most urgent first.
VISIBLE_ORDER: tuple[VisibleState, ...] = tuple(VisibleState)
_RANK = {state: rank for rank, state in enumerate(VISIBLE_ORDER)}


@dataclass(frozen=True)
class VisibleStatus:
    state: VisibleState
    # What goes next to the label: "vence el 26 dic", "12 días". None when there is nothing to add.
    detail: str | None = None
    amount_due: Decimal = ZERO
    days_late: int = 0
    in_grace: bool = False

    @property
    def label(self) -> str:
        return LABELS[self.state]


VACANT = VisibleStatus(VisibleState.VACANT)


def most_urgent(statuses: Iterable[VisibleStatus]) -> VisibleState:
    """The state of a property: its most urgent unit's. Vacant only when every unit is."""
    return min((s.state for s in statuses), key=_RANK.__getitem__, default=VisibleState.VACANT)


def visible_status(data: StatusInput, today: dt.date) -> VisibleStatus:
    engine = tenant_status(replace(data, has_reported_payment=False), today)
    if engine.state == TenantState.VACANT:
        return VACANT
    if engine.amount_due <= 0:
        return VisibleStatus(VisibleState.UP_TO_DATE)

    open_debits = [d for d in data.open_debits if d.outstanding > 0]
    oldest_due = min(d.due_on for d in open_debits)
    partly_paid = any(d.charged is not None and d.outstanding < d.charged for d in open_debits)
    missing = [f"faltan {format_dop(engine.amount_due)}"] if partly_paid else []

    state = VisibleState.PENDING
    if engine.state == TenantState.PROMISE:
        assert data.active_promise_date is not None
        agreed = data.active_promise_date
        when = "hoy" if agreed == today else f"el {format_short_date(agreed)}"
        parts = [*missing, f"acordó pagar {when}"]
    elif engine.state == TenantState.UPCOMING:
        when = "hoy" if oldest_due == today else f"el {format_short_date(oldest_due)}"
        parts = [*missing, f"vence {when}"]
    elif engine.in_grace:
        last_day = oldest_due + dt.timedelta(days=data.grace_days)
        # With an agreed date that passed, the day that matters now is the end of the grace.
        since = [] if data.active_promise_date else [f"venció el {format_short_date(oldest_due)}"]
        parts = [*(missing or since), f"en gracia hasta el {format_short_date(last_day)}"]
    else:
        state = VisibleState.OVERDUE
        parts = [format_days(engine.days_late), *missing]
    return VisibleStatus(
        state, " · ".join(parts), engine.amount_due, engine.days_late, engine.in_grace
    )


@dataclass(frozen=True)
class HomeRow[T]:
    """A row of the Home list: its status plus whatever the caller needs to show (``item``)."""

    status: VisibleStatus
    item: T
    tiebreak: str = ""  # e.g. the tenant's name, so equal rows keep a stable order


def urgency_key(row: HomeRow[object]) -> tuple[int, bool, Decimal, int, str]:
    """State order first; those in grace before the rest; then larger debt, then more days late."""
    status = row.status
    in_grace = status.state == VisibleState.PENDING and status.in_grace
    return (_RANK[status.state], not in_grace, -status.amount_due, -status.days_late, row.tiebreak)


def sort_by_urgency[T](rows: Iterable[HomeRow[T]]) -> list[HomeRow[T]]:
    return sorted(rows, key=urgency_key)
