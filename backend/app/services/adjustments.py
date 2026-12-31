""" "Ajustar balance": a movement the owner writes by hand, always with its reason.

For what no payment explains: a tenant who left without paying, half a month agreed on the way
out, a credit already given back. It works on contracts that ended too. Nothing is edited: a
wrong adjustment is corrected with another one.
"""

import uuid
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.timezone import local_today
from app.domain.periods import period_of
from app.models import Lease, LedgerEntry, Organization
from app.models.enums import LedgerEntryType
from app.services.lease_state import load_lease_state
from app.services.reminders import refresh_ready_reminder
from app.services.timeline import record_event


class Direction(StrEnum):
    REDUCE = "reduce"  # the tenant owes less
    INCREASE = "increase"  # the tenant owes more, or a credit was given back


class AdjustmentKeyConflictError(Exception):
    """The same key came with other data: it is another adjustment, or a bug in the client."""


def signed(amount: Decimal, direction: Direction) -> Decimal:
    return -amount if direction == Direction.REDUCE else amount


def find_by_key(
    db: Session, lease: Lease, key: uuid.UUID, amount: Decimal, reason: str
) -> LedgerEntry | None:
    """The adjustment a first tap already wrote. Call it with the lease locked."""
    entry = db.scalar(
        select(LedgerEntry).where(
            LedgerEntry.organization_id == lease.organization_id,
            LedgerEntry.idempotency_key == key,
        )
    )
    if entry is not None and (
        entry.lease_id != lease.id or entry.amount != amount or entry.reason != reason
    ):
        raise AdjustmentKeyConflictError
    return entry


def adjust_balance(
    db: Session,
    lease: Lease,
    org: Organization,
    *,
    amount: Decimal,
    reason: str,
    key: uuid.UUID,
    user_id: uuid.UUID,
) -> LedgerEntry:
    """``amount`` is signed: negative when the tenant owes less. The caller holds the lock."""
    today = local_today(org.timezone)
    period = period_of(today)
    if amount < 0:
        open_debits = load_lease_state(db, lease, today, org.timezone).allocation.open_debits()
        period = open_debits[0].debit.period if open_debits else period
    entry = LedgerEntry(
        organization_id=org.id,
        lease_id=lease.id,
        type=LedgerEntryType.ADJUSTMENT,
        amount=amount,
        period=period,
        due_on=today if amount > 0 else None,
        reference="Ajuste de balance",
        reason=reason,
        created_by_user_id=user_id,
        idempotency_key=key,
    )
    db.add(entry)
    db.flush()
    record_event(
        db,
        org.id,
        "balance.adjusted",
        lease=lease,
        user_id=user_id,
        entry_id=entry.id,
        amount=amount,
        reason=reason,
    )
    refresh_ready_reminder(db, lease, org, "balance_adjusted")
    return entry
