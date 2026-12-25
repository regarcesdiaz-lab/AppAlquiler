"""What the owner sees in "Avisos de hoy": ready notices, checked against the rules right now."""

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from app.channels.assisted import wa_me_url
from app.core.config import get_settings
from app.core.timezone import utc_now
from app.domain.formatting import format_long_date, format_time
from app.domain.messaging_rules import BlockReason
from app.models import InboxItem, Lease, Message
from app.models.enums import InboxItemStatus, InboxItemType, MessageStatus
from app.services import messaging
from app.services.messaging import Recipient, lease_params, recipient_for_lease
from app.services.reminders import REASON_TEXT

AFTER_FAILURE = "WhatsApp no pudo entregarlo. Envíalo tú."


@dataclass(frozen=True)
class NoticeView:
    message: Message
    item: InboxItem
    to: Recipient
    apartment: str
    can_send: bool
    warning: str | None = None  # why it can't be sent now
    text: str | None = None
    whatsapp_url: str | None = None

    @property
    def reason(self) -> str | None:
        return AFTER_FAILURE if self.message.error else None


def _is_waiting(now: dt.datetime) -> ColumnElement[bool]:
    # Expired ones never show, even if the job that closes them got lost.
    return and_(Message.status == MessageStatus.READY, Message.expires_at > now)


def visible_items(now: dt.datetime) -> ColumnElement[bool]:
    """For queries on InboxItem joined to its Message: hides notices that already expired.

    Without the automation only notices are left: the other types come from inbound messages, and
    nobody could close an old one."""
    waiting_notice = and_(InboxItem.type == InboxItemType.NOTICE_READY, _is_waiting(now))
    if not get_settings().AUTOMATION_ENABLED:
        return waiting_notice
    return or_(InboxItem.type != InboxItemType.NOTICE_READY, waiting_notice)


def _waiting(now: dt.datetime, org_id: object):
    return (
        select(Message, InboxItem)
        .join(
            InboxItem,
            and_(
                InboxItem.message_id == Message.id,
                InboxItem.organization_id == Message.organization_id,
            ),
        )
        .where(
            Message.organization_id == org_id,
            InboxItem.type == InboxItemType.NOTICE_READY,
            InboxItem.status == InboxItemStatus.OPEN,
            _is_waiting(now),
        )
    )


def _warning(db: Session, to: Recipient, message: Message, now: dt.datetime) -> str | None:
    """None when it can be sent now; otherwise what to tell the owner."""
    decision = messaging.check_notice(db, to, message, now)
    if decision.allowed:
        return None
    if BlockReason.CONSENT_REVOKED in decision.reasons:
        return f"{to.full_name} pidió no recibir avisos. No le envíes este mensaje."
    if decision.only_outside_window:
        start = messaging.next_window(to, now)
        if start is not None and message.expires_at is not None and start < message.expires_at:
            local = start.astimezone(to.zone)
            return (
                "Estamos fuera del horario de contacto. Puedes enviarlo el "
                # No full stop: the time already ends in "m."
                f"{format_long_date(local.date())} desde las {format_time(local.time())}"
            )
        return "Ya pasó el horario de contacto. Este aviso vence hoy y no se acumula."
    reasons = ", ".join(REASON_TEXT[r] for r in decision.reasons)
    return f"No lo envíes ahora: {reasons}."


def notice_view(db: Session, message: Message, item: InboxItem) -> NoticeView:
    lease = db.get(Lease, message.lease_id)
    assert lease is not None
    to = recipient_for_lease(db, lease)
    apartment = lease_params(db, to)["apartamento"]
    warning = _warning(db, to, message, utc_now())
    if warning is not None:
        # Without the text or the link there is nothing to send by mistake.
        return NoticeView(message, item, to, apartment, can_send=False, warning=warning)
    text = messaging.assisted_text(db, message, to)
    return NoticeView(
        message,
        item,
        to,
        apartment,
        can_send=True,
        text=text,
        whatsapp_url=wa_me_url(to.phone, text),
    )


def list_notices(db: Session, org_id: object) -> list[NoticeView]:
    rows = db.execute(_waiting(utc_now(), org_id).order_by(Message.created_at, Message.id)).all()
    return [notice_view(db, message, item) for message, item in rows]


def find_notice(db: Session, message: Message) -> NoticeView | None:
    """The view of one message, if it is a notice still waiting."""
    row = db.execute(
        _waiting(utc_now(), message.organization_id).where(Message.id == message.id)
    ).first()
    return notice_view(db, row[0], row[1]) if row else None
