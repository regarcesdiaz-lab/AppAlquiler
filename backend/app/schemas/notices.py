"""Assisted notices the owner sends from their own WhatsApp, and the tenant's portal link."""

import datetime as dt
import uuid
from decimal import Decimal

from pydantic import BaseModel

from app.domain.messaging_rules import MessageKind
from app.models.enums import PaymentStatus
from app.services.notices import NoticeView


class NoticeOut(BaseModel):
    """``text`` and ``whatsapp_url`` only come when it can be sent right now."""

    message_id: uuid.UUID
    inbox_item_id: uuid.UUID
    lease_id: uuid.UUID
    kind: MessageKind
    tenant_name: str
    apartment: str
    prepared_at: dt.datetime
    expires_at: dt.datetime
    # Why it is in the list when the organization sends automatically.
    reason: str | None
    can_send: bool
    warning: str | None
    text: str | None
    whatsapp_url: str | None

    @classmethod
    def of(cls, view: NoticeView) -> "NoticeOut":
        message = view.message
        assert message.lease_id and message.kind and message.expires_at
        return cls(
            message_id=message.id,
            inbox_item_id=view.item.id,
            lease_id=message.lease_id,
            kind=message.kind,
            tenant_name=view.to.full_name,
            apartment=view.apartment,
            prepared_at=message.created_at,
            expires_at=message.expires_at,
            reason=view.reason,
            can_send=view.can_send,
            warning=view.warning,
            text=view.text,
            whatsapp_url=view.whatsapp_url,
        )


class NoticeSentOut(BaseModel):
    message_id: uuid.UUID
    sent_at: dt.datetime


class WhatsAppLinkOut(BaseModel):
    """Opens a chat with the owner. No token, balance, amount or id in it."""

    url: str
    text: str
    qr_png: str  # data URI


class PortalLinkOut(BaseModel):
    url: str
    qr_png: str  # data:image/png;base64,...
    created_at: dt.datetime
    last_opened_at: dt.datetime | None


class UploadedReceiptOut(BaseModel):
    payment_id: uuid.UUID
    status: PaymentStatus
    amount: Decimal
    paid_on: dt.date
