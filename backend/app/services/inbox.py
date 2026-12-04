"""The owner's pending items (pendientes): open, update and close them with their event."""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.timezone import utc_now
from app.domain.escalation import OwnerTask
from app.models import InboxItem, Lease
from app.models.enums import ActorType, InboxItemStatus, InboxItemType
from app.services.timeline import record_event


def find_open(db: Session, lease: Lease, type_: InboxItemType) -> InboxItem | None:
    """Types with one open item per lease; assisted notices have one per message."""
    return db.scalar(
        select(InboxItem)
        .where(
            InboxItem.organization_id == lease.organization_id,
            InboxItem.lease_id == lease.id,
            InboxItem.type == type_,
            InboxItem.status == InboxItemStatus.OPEN,
        )
        .order_by(InboxItem.created_at)
        .limit(1)
    )


def create_item(
    db: Session,
    lease: Lease,
    type_: InboxItemType,
    summary: str,
    priority: int,
    *,
    payment_id: uuid.UUID | None = None,
    message_id: uuid.UUID | None = None,
) -> InboxItem:
    now = utc_now()
    item = InboxItem(
        organization_id=lease.organization_id,
        lease_id=lease.id,
        type=type_,
        summary=summary[:500],
        priority=priority,
        payment_id=payment_id,
        message_id=message_id,
        created_at=now,
        updated_at=now,
    )
    db.add(item)
    db.flush()
    record_event(
        db,
        lease.organization_id,
        "inbox.created",
        lease=lease,
        actor=ActorType.SYSTEM,
        inbox_item_id=item.id,
        type=type_.value,
    )
    return item


def open_or_update(db: Session, lease: Lease, task: OwnerTask) -> InboxItem:
    """One open item of this type per lease, updated with the latest news."""
    type_ = InboxItemType(task.inbox_type)
    item = find_open(db, lease, type_)
    if item is None:
        return create_item(db, lease, type_, task.summary, task.priority)
    item.summary = task.summary
    item.updated_at = utc_now()
    db.flush()
    return item


def close_item(
    db: Session,
    item: InboxItem,
    lease: Lease | None,
    *,
    status: InboxItemStatus = InboxItemStatus.RESOLVED,
    actor: ActorType = ActorType.SYSTEM,
    user_id: uuid.UUID | None = None,
    reason: str | None = None,
) -> None:
    item.status = status
    item.resolved_at = utc_now()
    db.flush()
    record_event(
        db,
        item.organization_id,
        "inbox.resolved",
        lease=lease,
        actor=actor,
        user_id=user_id,
        inbox_item_id=item.id,
        type=item.type.value,
        status=status.value,
        reason=reason,
    )
