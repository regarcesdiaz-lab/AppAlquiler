"""The owner's actions on payments: record and void (v1); confirm and reject what the tenant
reported (automation). Only a user confirms a payment (rule 3)."""

import datetime as dt
import uuid
from dataclasses import dataclass, fields
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.timezone import local_today, utc_now
from app.domain.formatting import format_day_month, format_dop
from app.domain.ledger import ZERO
from app.domain.periods import period_of
from app.models import InboxItem, Lease, LedgerEntry, Organization, Payment, PaymentPromise
from app.models.enums import (
    ActorType,
    InboxItemStatus,
    InboxItemType,
    LedgerEntryType,
    PaymentMethod,
    PaymentSource,
    PaymentStatus,
    PromiseStatus,
)
from app.services import inbox, messaging
from app.services.lease_state import load_lease_state
from app.services.reminders import refresh_ready_reminder
from app.services.timeline import record_event

PAYMENT_PRIORITY = 2


def _post_payment(
    db: Session, lease: Lease, payment: Payment, zone: str, charge: LedgerEntry | None = None
) -> None:
    """Ledger credit for a confirmed payment, labelled with the oldest period still owed.

    ``charge``: the one it is for, when the owner said which month they were paid.
    """
    if charge is not None:
        period = charge.period
    else:
        today = local_today(zone)
        open_debits = load_lease_state(db, lease, today, zone).allocation.open_debits()
        period = open_debits[0].debit.period if open_debits else period_of(payment.paid_on or today)
    db.add(
        LedgerEntry(
            organization_id=lease.organization_id,
            lease_id=lease.id,
            payment_id=payment.id,
            type=LedgerEntryType.PAYMENT,
            amount=-payment.amount,
            period=period,
            reference=f"Pago {period}",
            applies_to_entry_id=charge.id if charge else None,
        )
    )
    db.flush()


def _resolve_payment_inbox(db: Session, payment: Payment, now: dt.datetime) -> None:
    db.execute(
        update(InboxItem)
        .where(InboxItem.payment_id == payment.id, InboxItem.status == InboxItemStatus.OPEN)
        .values(status=InboxItemStatus.RESOLVED, resolved_at=now, updated_at=now)
    )


def _active_promise(db: Session, lease: Lease) -> PaymentPromise | None:
    return db.scalar(
        select(PaymentPromise).where(
            PaymentPromise.organization_id == lease.organization_id,
            PaymentPromise.lease_id == lease.id,
            PaymentPromise.status == PromiseStatus.ACTIVE,
        )
    )


def _close_kept_promise(
    db: Session, lease: Lease, payment: Payment, zone: str, user_id: uuid.UUID
) -> None:
    """The agreement is kept when a payment made by that day leaves nothing owed."""
    promise = _active_promise(db, lease)
    if promise is None or payment.paid_on is None or payment.paid_on > promise.promised_date:
        return
    state = load_lease_state(db, lease, local_today(zone), zone)
    if state.allocation.outstanding > ZERO:
        return
    promise.status = PromiseStatus.KEPT
    promise.closed_by_payment_id = payment.id
    db.flush()
    record_event(
        db,
        lease.organization_id,
        "promise.kept",
        lease=lease,
        user_id=user_id,
        promise_id=promise.id,
    )


def _reopen_promise(db: Session, lease: Lease, payment: Payment, user_id: uuid.UUID) -> None:
    """The payment that kept an agreement never happened: the agreement is open again."""
    promise = db.scalar(
        select(PaymentPromise).where(
            PaymentPromise.organization_id == lease.organization_id,
            PaymentPromise.closed_by_payment_id == payment.id,
            PaymentPromise.status == PromiseStatus.KEPT,
        )
    )
    if promise is None or _active_promise(db, lease) is not None:
        return
    promise.status = PromiseStatus.ACTIVE
    promise.closed_by_payment_id = None
    db.flush()
    record_event(
        db,
        lease.organization_id,
        "promise.reopened",
        lease=lease,
        user_id=user_id,
        promise_id=promise.id,
        promised_date=promise.promised_date,
    )


def report_payment(
    db: Session,
    lease: Lease,
    tenant_name: str,
    *,
    amount: Decimal,
    paid_on: dt.date,
    source: PaymentSource,
    file_key: str,
    actor: ActorType,
    user_id: uuid.UUID | None = None,
) -> Payment:
    """A payment with its receipt, waiting for the owner to check the bank and confirm it.

    It never confirms anything, whoever calls it (rule 3).
    """
    payment = Payment(
        organization_id=lease.organization_id,
        lease_id=lease.id,
        amount=amount,
        paid_on=paid_on,
        status=PaymentStatus.REPORTED,
        source=source,
        file_key=file_key,
    )
    db.add(payment)
    db.flush()
    record_event(
        db,
        lease.organization_id,
        "payment.reported",
        lease=lease,
        actor=actor,
        user_id=user_id,
        payment_id=payment.id,
        amount=amount,
        paid_on=paid_on,
        source=source.value,
    )
    inbox.create_item(
        db,
        lease,
        InboxItemType.PAYMENT_TO_CONFIRM,
        f"{tenant_name} pagó {format_dop(amount)} el {format_day_month(paid_on)}. "
        "Confirma que llegó a tu cuenta.",
        PAYMENT_PRIORITY,
        payment_id=payment.id,
    )
    messaging.cancel_ready_reminders(db, lease, "payment_reported")
    return payment


def confirm_payment(
    db: Session, payment: Payment, lease: Lease, org: Organization, user_id: uuid.UUID
) -> None:
    now = utc_now()
    payment.status = PaymentStatus.CONFIRMED
    payment.confirmed_by_user_id = user_id
    payment.confirmed_at = now
    db.flush()
    _post_payment(db, lease, payment, org.timezone)
    _resolve_payment_inbox(db, payment, now)
    record_event(
        db,
        org.id,
        "payment.confirmed",
        lease=lease,
        user_id=user_id,
        payment_id=payment.id,
        amount=payment.amount,
    )
    _close_kept_promise(db, lease, payment, org.timezone, user_id)
    refresh_ready_reminder(db, lease, org, "payment_confirmed")


def reject_payment(
    db: Session, payment: Payment, lease: Lease, reason: str, user_id: uuid.UUID
) -> None:
    now = utc_now()
    payment.status = PaymentStatus.REJECTED
    db.flush()
    _resolve_payment_inbox(db, payment, now)
    record_event(
        db,
        lease.organization_id,
        "payment.rejected",
        lease=lease,
        user_id=user_id,
        payment_id=payment.id,
        amount=payment.amount,
        reason=reason,
    )


class PossibleDuplicateError(Exception):
    """There is already a payment with this amount and date: the owner decides."""

    def __init__(self, payment: Payment) -> None:
        super().__init__(str(payment.id))
        self.payment = payment


class IdempotencyConflictError(Exception):
    """The same key came with other data: it is another payment, or a bug in the client."""


@dataclass(frozen=True)
class PaymentData:
    amount: Decimal
    paid_on: dt.date
    method: PaymentMethod
    reference: str | None = None
    note: str | None = None

    def same_as(self, payment: Payment) -> bool:
        return all(getattr(payment, f.name) == getattr(self, f.name) for f in fields(self))


def find_by_key(db: Session, lease: Lease, key: uuid.UUID, data: PaymentData) -> Payment | None:
    """The payment a first tap already recorded. Call it with the lease locked."""
    payment = db.scalar(
        select(Payment).where(
            Payment.organization_id == lease.organization_id, Payment.idempotency_key == key
        )
    )
    if payment is not None and (payment.lease_id != lease.id or not data.same_as(payment)):
        raise IdempotencyConflictError
    return payment


def record_payment(
    db: Session,
    lease: Lease,
    org: Organization,
    data: PaymentData,
    *,
    key: uuid.UUID,
    user_id: uuid.UUID,
    confirm: bool = False,
) -> Payment:
    """ "Registrar pago": confirmed at once, because the owner is the one who says it arrived.

    The caller holds the lease's lock, so two taps at the same time wait for each other.
    """
    if not confirm:
        same = db.scalar(
            select(Payment)
            .where(
                Payment.organization_id == org.id,
                Payment.lease_id == lease.id,
                Payment.amount == data.amount,
                Payment.paid_on == data.paid_on,
                Payment.status == PaymentStatus.CONFIRMED,
            )
            .limit(1)
        )
        if same is not None:
            raise PossibleDuplicateError(same)
    payment = Payment(
        organization_id=org.id,
        lease_id=lease.id,
        amount=data.amount,
        paid_on=data.paid_on,
        method=data.method,
        reference=data.reference,
        note=data.note,
        idempotency_key=key,
        status=PaymentStatus.CONFIRMED,
        source=PaymentSource.OWNER_RECORDED,
        confirmed_by_user_id=user_id,
        confirmed_at=utc_now(),
    )
    db.add(payment)
    db.flush()
    _post_payment(db, lease, payment, org.timezone)
    record_event(
        db,
        org.id,
        "payment.recorded",
        lease=lease,
        user_id=user_id,
        payment_id=payment.id,
        amount=data.amount,
        paid_on=data.paid_on,
        method=data.method.value,
        reference=data.reference,
        note=data.note,
    )
    _close_kept_promise(db, lease, payment, org.timezone, user_id)
    refresh_ready_reminder(db, lease, org, "payment_recorded")
    return payment


def record_month_paid(
    db: Session,
    lease: Lease,
    org: Organization,
    charge: LedgerEntry,
    *,
    paid_on: dt.date | None,
    method: PaymentMethod | None,
    user_id: uuid.UUID,
) -> Payment:
    """ "¿Este mes ya está pagado?" Sí, when the tenant is added.

    It covers that month even if the tenant owes from before. Without a date and a method it is
    marked as paid before using the app: the app never makes them up.
    """
    before_app = paid_on is None
    payment = Payment(
        organization_id=org.id,
        lease_id=lease.id,
        amount=charge.amount,
        paid_on=paid_on,
        method=method,
        status=PaymentStatus.CONFIRMED,
        source=PaymentSource.BEFORE_APP if before_app else PaymentSource.OWNER_RECORDED,
        confirmed_by_user_id=user_id,
        confirmed_at=utc_now(),
    )
    db.add(payment)
    db.flush()
    _post_payment(db, lease, payment, org.timezone, charge)
    record_event(
        db,
        org.id,
        "payment.recorded",
        lease=lease,
        user_id=user_id,
        payment_id=payment.id,
        amount=payment.amount,
        paid_on=paid_on,
        method=method.value if method else None,
        period=charge.period,
        before_app=before_app,
    )
    return payment


class LeaseEndedDebtError(Exception):
    """Voiding would leave a former tenant owing: the owner decides, knowing the amount."""

    def __init__(self, amount: Decimal) -> None:
        super().__init__(str(amount))
        self.amount = amount


def void_payment(
    db: Session,
    payment: Payment,
    lease: Lease,
    org: Organization,
    reason: str,
    user_id: uuid.UUID,
    *,
    confirm: bool = False,
) -> None:
    """ "Anular pago": a contrary movement with its reason. Nothing is deleted (rule 5).

    A contract that ended stays ended. The debt shows in "Inquilinos anteriores", without notices
    or late fees: the owner records a payment or adjusts the balance.
    """
    if not lease.is_active and not confirm:
        state = load_lease_state(db, lease, local_today(org.timezone), org.timezone)
        owed = state.balance.total + payment.amount
        if owed > ZERO:
            raise LeaseEndedDebtError(owed)
    entry = db.scalar(
        select(LedgerEntry).where(
            LedgerEntry.organization_id == org.id,
            LedgerEntry.payment_id == payment.id,
            LedgerEntry.type == LedgerEntryType.PAYMENT,
        )
    )
    assert entry is not None  # every confirmed payment has its credit
    payment.status = PaymentStatus.VOIDED
    payment.voided_at = utc_now()
    payment.voided_by_user_id = user_id
    payment.void_reason = reason
    db.add(
        LedgerEntry(
            organization_id=org.id,
            lease_id=lease.id,
            payment_id=payment.id,
            type=LedgerEntryType.ADJUSTMENT,
            amount=-entry.amount,
            period=entry.period,
            reference=f"Anulación del pago {entry.period}",
        )
    )
    db.flush()
    record_event(
        db,
        org.id,
        "payment.voided",
        lease=lease,
        user_id=user_id,
        payment_id=payment.id,
        amount=payment.amount,
        paid_on=payment.paid_on,
        reason=reason,
    )
    if lease.is_active:
        _reopen_promise(db, lease, payment, user_id)
        refresh_ready_reminder(db, lease, org, "payment_voided")
