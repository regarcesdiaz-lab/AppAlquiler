"""Fecha acordada: the owner and the tenant agree when the pending amount will be paid.

The owner decides. The rule set's limit is a warning they can go past, never a wall. While the
date hasn't passed the lease shows as Pendiente and no reminder goes out before that day. The day
after, the lease is Atrasado again even if nobody marked the agreement (``visible_status``);
marking it as broken and resuming the sequence belong to phase 7.
"""

import datetime as dt
import uuid

from sqlalchemy.orm import Session

from app.core.timezone import local_today
from app.domain.extensions import ExtensionIssue, review_extension
from app.models import Lease, Organization, PaymentPromise
from app.models.enums import PromiseCreator, PromiseStatus
from app.services import messaging
from app.services.lease_state import load_lease_state
from app.services.timeline import record_event


class NothingOwedError(Exception):
    pass


class DateInPastError(Exception):
    pass


class OverLimitError(Exception):
    def __init__(self, days: int, max_days: int) -> None:
        super().__init__(f"{days} > {max_days}")
        self.days = days
        self.max_days = max_days


def agree_date(
    db: Session,
    lease: Lease,
    org: Organization,
    *,
    date: dt.date,
    note: str | None,
    user_id: uuid.UUID,
    confirm: bool = False,
) -> PaymentPromise:
    """The caller holds the lease's lock: only one agreement is active at a time."""
    today = local_today(org.timezone)
    if date < today:
        raise DateInPastError
    state = load_lease_state(db, lease, today, org.timezone)
    due_on = state.next_due_on()
    if due_on is None:
        raise NothingOwedError

    previous = state.active_promise
    if previous is not None and (previous.promised_date, previous.note) == (date, note):
        return previous  # a double tap

    max_days = state.rules.max_extension_days
    review = review_extension(
        due_on=due_on,
        requested_date=date,
        today=today,
        granted_on=(),  # the yearly quota is for the agent; the owner only gets the days
        max_days=max_days,
        max_per_year=state.rules.max_extensions_per_year,
    )
    if ExtensionIssue.TOO_MANY_DAYS in review.issues and not confirm:
        raise OverLimitError(review.days, max_days)

    if previous is not None:
        previous.status = PromiseStatus.REPLACED
        db.flush()  # before the new one: the database allows a single active agreement
        record_event(
            db,
            org.id,
            "promise.replaced",
            lease=lease,
            user_id=user_id,
            promise_id=previous.id,
            promised_date=previous.promised_date,
        )
    promise = PaymentPromise(
        organization_id=org.id,
        lease_id=lease.id,
        promised_date=date,
        note=note,
        created_by=PromiseCreator.OWNER,
    )
    db.add(promise)
    db.flush()
    record_event(
        db,
        org.id,
        "promise.created",
        lease=lease,
        user_id=user_id,
        promise_id=promise.id,
        promised_date=date,
        note=note,
        over_limit=ExtensionIssue.TOO_MANY_DAYS in review.issues,
    )
    messaging.cancel_ready_reminders(db, lease, "promise_created")
    return promise
