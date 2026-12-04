"""A receipt waiting for the owner's eyes, and how long it holds the reminders back.

While the owner hasn't checked a receipt it would be unfair to remind the tenant, but a forgotten
receipt can't stop the collection for good. So the hold lasts 3 business days at most, counted
from the first unreviewed receipt (another upload doesn't restart it). After that the reminders
resume and the same pending item goes up as urgent.
"""

import datetime as dt
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.timezone import business_zone, utc_now
from app.domain.business_days import add_business_days
from app.domain.escalation import URGENT, receipt_task, receipt_unreviewed_task
from app.domain.holidays import load_holidays
from app.jobs.runner import job, schedule
from app.models import InboxItem, Lease, Message, Organization, Tenant
from app.models.enums import ActorType, InboxItemStatus, InboxItemType, MessageChannel
from app.services.inbox import create_item, find_open
from app.services.timeline import record_event

HOLD_BUSINESS_DAYS = 3


def hold_until(item: InboxItem, timezone: str) -> dt.datetime:
    return add_business_days(
        item.created_at, HOLD_BUSINESS_DAYS, load_holidays(), business_zone(timezone)
    )


def holds_reminders(db: Session, lease: Lease, timezone: str, now: dt.datetime) -> bool:
    item = find_open(db, lease, InboxItemType.RECEIPT_TO_REVIEW)
    return item is not None and now < hold_until(item, timezone)


def add_receipt(db: Session, lease: Lease, org: Organization, message: Message) -> InboxItem:
    """The pending item for a receipt that just arrived (one per lease, whatever the channel)."""
    tenant = db.get(Tenant, lease.tenant_id)
    assert tenant is not None
    from_portal = message.channel == MessageChannel.PORTAL
    # Two receipts at once (a double tap) must not open two items.
    db.execute(select(Lease.id).where(Lease.id == lease.id).with_for_update())
    item = find_open(db, lease, InboxItemType.RECEIPT_TO_REVIEW)
    if item is None:
        task = receipt_task(tenant.full_name, from_portal=from_portal)
        item = create_item(
            db,
            lease,
            InboxItemType.RECEIPT_TO_REVIEW,
            task.summary,
            task.priority,
            message_id=message.id,
        )
        schedule(db, "receipt_review_due", str(item.id), at=hold_until(item, org.timezone))
        return item
    if item.priority != URGENT:
        item.summary = receipt_task(tenant.full_name, from_portal=from_portal, several=True).summary
    item.message_id = message.id
    item.updated_at = utc_now()
    db.flush()
    return item


@job("receipt_review_due")
def receipt_review_due(db: Session, item_id: str) -> None:
    """The hold is over: the reminders resume and the owner gets the same item as urgent."""
    item = db.scalar(select(InboxItem).where(InboxItem.id == uuid.UUID(item_id)).with_for_update())
    if item is None or item.status != InboxItemStatus.OPEN or item.priority == URGENT:
        return
    lease = db.get(Lease, item.lease_id) if item.lease_id else None
    org = db.get(Organization, item.organization_id)
    tenant = db.get(Tenant, lease.tenant_id) if lease else None
    if lease is None or org is None or tenant is None:
        return
    due = hold_until(item, org.timezone)
    if utc_now() < due:
        schedule(db, "receipt_review_due", item_id, at=due)
        return
    task = receipt_unreviewed_task(tenant.full_name, HOLD_BUSINESS_DAYS)
    item.summary = task.summary
    item.priority = task.priority
    item.updated_at = utc_now()
    db.flush()
    record_event(
        db,
        org.id,
        "receipt.review_overdue",
        lease=lease,
        actor=ActorType.SYSTEM,
        inbox_item_id=item.id,
        business_days=HOLD_BUSINESS_DAYS,
    )
