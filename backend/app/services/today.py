"""What there is to do today, for Inicio. Computed on the spot: nothing is stored or closed."""

import datetime as dt
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.escalation import overdue_needs_escalation
from app.domain.formatting import format_day_month, format_days, format_dop
from app.domain.visible_status import VisibleState
from app.models import Lease
from app.services.lease_state import LeaseState

# A contract shows from this many days before its end, and until the owner closes or renews it.
ENDING_SOON_DAYS = 30


@dataclass(frozen=True)
class TodayItem:
    lease_id: uuid.UUID
    tenant_name: str
    apartment: str
    summary: str
    date: dt.date  # the agreed date, the end of the contract or the oldest due date
    amount_due: Decimal


@dataclass
class Today:
    agreed_dates: list[TodayItem] = field(default_factory=list)
    leases_ending: list[TodayItem] = field(default_factory=list)
    long_overdue: list[TodayItem] = field(default_factory=list)


def _ending_text(name: str, end: dt.date, today: dt.date) -> str:
    days = (end - today).days
    if days < 0:
        return f"El contrato de {name} terminó el {format_day_month(end)} y sigue activo."
    if days == 0:
        return f"El contrato de {name} termina hoy."
    return f"El contrato de {name} termina el {format_day_month(end)}, en {format_days(days)}."


def things_to_do(
    leases: Iterable[tuple[Lease, str, str]], states: dict[uuid.UUID, LeaseState], today: dt.date
) -> Today:
    """``leases``: the active ones, each with its tenant's name and its apartment label."""
    result = Today()
    for lease, name, apartment in leases:
        state = states[lease.id]
        owed = state.visible.amount_due

        def item(summary: str, date: dt.date, lease=lease, name=name, apt=apartment, owed=owed):
            return TodayItem(lease.id, name, apt, summary, date, owed)

        promise = state.active_promise
        if promise is not None and promise.promised_date == today and owed > 0:
            text = f"{name} acordó pagar hoy. Debe {format_dop(owed)}."
            result.agreed_dates.append(item(text, today))
        if lease.end_date is not None and (lease.end_date - today).days <= ENDING_SOON_DAYS:
            text = _ending_text(name, lease.end_date, today)
            result.leases_ending.append(item(text, lease.end_date))
        oldest_due = state.next_due_on()
        if (
            state.visible.state == VisibleState.OVERDUE
            and oldest_due is not None
            and overdue_needs_escalation(
                oldest_due_on=oldest_due,
                today=today,
                escalation_days=state.rules.escalation_days,
                active_promise_date=promise.promised_date if promise else None,
            )
        ):
            days = format_days(state.visible.days_late)
            text = f"{name} lleva {days} de atraso. Debe {format_dop(owed)}."
            result.long_overdue.append(item(text, oldest_due))
    result.agreed_dates.sort(key=lambda i: (-i.amount_due, i.tenant_name))
    result.leases_ending.sort(key=lambda i: (i.date, i.tenant_name))
    result.long_overdue.sort(key=lambda i: (i.date, i.tenant_name))
    return result
