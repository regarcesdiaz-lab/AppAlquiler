"""The tenant answered the owner's own WhatsApp: the owner uploads the receipt from the ficha.

Same checks and storage as a receipt that arrives by the central number or the portal. The
payment stays ``reported``: the owner still confirms it after looking at the bank (rule 3).
"""

import datetime as dt
import uuid
from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.timezone import utc_now
from app.domain.media import PDF, RejectReason, check_receipt_file
from app.models import Lease, Message, Payment, Tenant
from app.models.enums import (
    ActorType,
    ContactType,
    MessageChannel,
    MessageContentType,
    MessageDirection,
    MessageStatus,
    PaymentSource,
)
from app.services.payments import report_payment
from app.services.tenant_actions import store_receipt_file
from app.services.timeline import record_event


class FileNotAcceptedError(Exception):
    def __init__(self, reason: RejectReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def upload(
    db: Session,
    lease: Lease,
    *,
    content: bytes,
    declared_mime: str | None,
    amount: Decimal,
    paid_on: dt.date,
    user_id: uuid.UUID,
) -> Payment:
    check = check_receipt_file(content, declared_mime)
    if check.reason is not None:
        raise FileNotAcceptedError(check.reason)
    tenant = db.get(Tenant, lease.tenant_id)
    assert tenant is not None
    now = utc_now()
    is_pdf = check.detected == PDF
    message = Message(
        organization_id=lease.organization_id,
        lease_id=lease.id,
        tenant_id=tenant.id,
        channel=MessageChannel.ASSISTED,
        direction=MessageDirection.INBOUND,
        contact_type=ContactType.TENANT,
        contact_phone=tenant.phone,
        content_type=MessageContentType.DOCUMENT if is_pdf else MessageContentType.IMAGE,
        body="[Documento]" if is_pdf else "[Imagen]",
        payload={"type": "receipt", "uploaded_by_user_id": str(user_id)},
        status=MessageStatus.RECEIVED,
        created_at=now,
        updated_at=now,
    )
    db.add(message)
    db.flush()
    store_receipt_file(db, message, content, declared_mime)
    assert message.media_key is not None
    record_event(
        db,
        lease.organization_id,
        "receipt.uploaded_by_owner",
        lease=lease,
        actor=ActorType.OWNER,
        user_id=user_id,
        message_id=message.id,
        content_type=message.content_type.value,
    )
    return report_payment(
        db,
        lease,
        tenant.full_name,
        amount=amount,
        paid_on=paid_on,
        source=PaymentSource.OWNER_UPLOAD,
        file_key=message.media_key,
        actor=ActorType.OWNER,
        user_id=user_id,
    )
