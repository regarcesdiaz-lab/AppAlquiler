"""What the tenant's portal shows. Only their lease, and only what they need to pay.

No ids, phones, emails, files, notes or timeline: the link may end up in other hands.
"""

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.channels.whatsapp.templates import Tone
from app.core.timezone import local_today
from app.domain.status import TenantState
from app.models import Payment
from app.models.enums import InboxItemType, PaymentStatus
from app.services import inbox, tenant_actions
from app.services.lease_state import load_lease_state
from app.services.messaging import Recipient, latest_consent, lease_params

PAYMENTS_SHOWN = 12
NoticeState = Literal["on", "off", "none"]


@dataclass(frozen=True)
class PortalAccount:
    bank_name: str
    account_type: str
    account_number: str
    holder_name: str


@dataclass(frozen=True)
class PortalPayment:
    amount: Decimal
    paid_on: dt.date


@dataclass(frozen=True)
class PortalPage:
    tone: Tone
    first_name: str
    owner_name: str
    assistant_name: str
    apartment: str
    state: TenantState
    amount_due: Decimal
    days_late: int
    # What is due next: the oldest open charge, or the coming rent when nothing is owed.
    next_amount: Decimal
    next_due_on: dt.date
    promise_date: dt.date | None
    accounts: list[PortalAccount]
    payments: list[PortalPayment]
    notices: NoticeState
    today: dt.date


def _notice_state(db: Session, to: Recipient) -> NoticeState:
    assert to.lease is not None
    consent = latest_consent(db, to.lease.id)
    if consent is None:
        return "none"
    return "off" if consent.revoked_at is not None else "on"


def load_page(db: Session, to: Recipient) -> PortalPage:
    lease = to.lease
    assert lease is not None
    today = local_today(to.org.timezone)
    lease_state = load_lease_state(db, lease, today, to.org.timezone)
    status = lease_state.status
    state = status.state
    # A receipt nobody has checked is "por confirmar" for the person who sent it.
    if inbox.find_open(db, lease, InboxItemType.RECEIPT_TO_REVIEW) is not None:
        state = TenantState.PENDING_CONFIRMATION
    owes = status.amount_due > 0
    promise = lease_state.active_promise
    payments = db.scalars(
        select(Payment)
        .where(
            Payment.organization_id == to.org.id,
            Payment.lease_id == lease.id,
            Payment.status == PaymentStatus.CONFIRMED,
            Payment.paid_on.is_not(None),  # not the month paid before using the app
        )
        .order_by(Payment.paid_on.desc(), Payment.created_at.desc())
        .limit(PAYMENTS_SHOWN)
    ).all()
    return PortalPage(
        tone=to.tone,
        first_name=to.first_name,
        owner_name=to.org.name,
        assistant_name=to.assistant_name,
        apartment=lease_params(db, to)["apartamento"],
        state=state,
        amount_due=status.amount_due,
        days_late=status.days_late,
        next_amount=status.amount_due if owes else lease.rent_amount,
        next_due_on=(lease_state.next_due_on() if owes else None)
        or tenant_actions.next_rent_due(lease, today),
        promise_date=promise.promised_date if promise else None,
        accounts=[
            PortalAccount(
                bank_name=account.bank_name,
                account_type=tenant_actions.account_type_label(account.account_type),
                account_number=account.account_number,
                holder_name=account.holder_name,
            )
            for account in tenant_actions.active_accounts(db, to.org.id)
        ],
        payments=[PortalPayment(p.amount, p.paid_on) for p in payments],
        notices=_notice_state(db, to),
        today=today,
    )
