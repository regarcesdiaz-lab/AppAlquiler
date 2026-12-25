"""What a tenant can do, whatever door they use: WhatsApp or their portal page (rule 15).

Each function does the work once (checks the file, stores it, tells the owner, writes the
timeline) and returns an ``Answer`` from the same catalog of texts. The door only delivers it:
``services/inbound.py`` sends it by WhatsApp and the portal shows it on the screen.
"""

import datetime as dt
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.channels.whatsapp.base import SessionContent, TextSend
from app.channels.whatsapp.templates import catalog
from app.core.timezone import local_today, utc_now
from app.domain.escalation import (
    consent_revoked_task,
    other_date_task,
    tenant_message_task,
    tenant_unplayable_task,
)
from app.domain.formatting import format_day_month, format_dop, format_long_date
from app.domain.media import EXTENSIONS, MediaCheck, RejectReason, check_receipt_file
from app.domain.periods import add_months, due_date, period_of
from app.models import ConsentRecord, Lease, Message
from app.models.enums import (
    AccountType,
    ActorType,
    ConsentMethod,
    ContactType,
    InboxItemType,
    MessageChannel,
    MessageContentType,
    MessageDirection,
    MessageStatus,
)
from app.services import inbox, messaging, receipt_review
from app.services.lease_state import load_lease_state
from app.services.messaging import Recipient, active_accounts, latest_consent
from app.services.storage import get_storage, organization_prefix
from app.services.timeline import record_event


@dataclass(frozen=True)
class Answer:
    """What the assistant answers. ``template``: it also exists as an approved template."""

    text_key: str
    content: SessionContent
    template: str | None = None
    params: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.content.body


def text_answer(to: Recipient, key: str, params: dict[str, str] | None = None) -> Answer:
    return Answer(key, TextSend(catalog().message(key).render(to.tone, params)))


def template_answer(to: Recipient, key: str, params: dict[str, str]) -> Answer:
    body = catalog().render_template(key, to.tone, params)
    return Answer(key, TextSend(body), template=key, params=params)


def store_portal_message(
    db: Session,
    to: Recipient,
    body: str,
    *,
    kind: str,
    content_type: MessageContentType = MessageContentType.TEXT,
) -> Message:
    """What the tenant did on the portal, kept like any other inbound message."""
    assert to.lease is not None and to.tenant is not None
    now = utc_now()
    message = Message(
        organization_id=to.org.id,
        lease_id=to.lease.id,
        tenant_id=to.tenant.id,
        channel=MessageChannel.PORTAL,
        direction=MessageDirection.INBOUND,
        contact_type=ContactType.TENANT,
        content_type=content_type,
        body=body,
        payload={"type": kind},
        status=MessageStatus.RECEIVED,
        created_at=now,
        updated_at=now,
    )
    db.add(message)
    db.flush()
    record_event(
        db,
        to.org.id,
        "message.received",
        lease=to.lease,
        actor=ActorType.TENANT,
        message_id=message.id,
        channel=message.channel.value,
        content_type=content_type.value,
        contact_type=ContactType.TENANT.value,
    )
    return message


# -- balance and where to pay ------------------------------------------------------------------


def next_rent_due(lease: Lease, today: dt.date) -> dt.date:
    this_month = due_date(period_of(today), lease.due_day)
    if this_month > today:
        return this_month
    return due_date(add_months(period_of(today), 1), lease.due_day)


def balance(db: Session, to: Recipient) -> Answer:
    assert to.lease is not None
    today = local_today(to.org.timezone)
    state = load_lease_state(db, to.lease, today, to.org.timezone)
    if state.status.amount_due > 0:
        return text_answer(
            to,
            "balance_due",
            {"propietario": to.org.name, "monto": format_dop(state.status.amount_due)},
        )
    return text_answer(
        to,
        "balance_ok",
        {
            "propietario": to.org.name,
            "monto": format_dop(to.lease.rent_amount),
            "fecha": format_long_date(next_rent_due(to.lease, today)),
        },
    )


def account_type_label(type_: AccountType) -> str:
    key = "account_savings" if type_ == AccountType.SAVINGS else "account_checking"
    return catalog().label(key)


def pay_info(db: Session, to: Recipient) -> Answer:
    cat = catalog()
    accounts = active_accounts(db, to.org.id)
    if not accounts:
        return text_answer(to, "pay_info_none", {"propietario": to.org.name})
    blocks = [
        cat.message("pay_info_account").render(
            to.tone,
            {
                "banco": account.bank_name,
                "tipo": account_type_label(account.account_type),
                "numero": account.account_number,
                "titular": account.holder_name,
            },
        )
        for account in accounts
    ]
    parts = [
        cat.message("pay_info_intro").render(to.tone, {"propietario": to.org.name}),
        *blocks,
        cat.message("pay_info_outro").render(to.tone),
    ]
    return Answer("pay_info", TextSend("\n\n".join(parts)))


# -- receipts ----------------------------------------------------------------------------------


def store_receipt_file(
    db: Session, message: Message, content: bytes, declared_mime: str | None
) -> MediaCheck:
    """Check a receipt by its content and keep it. Same rules for the tenant and the owner."""
    check = check_receipt_file(content, declared_mime)
    if check.accepted:
        assert check.detected is not None
        key = (
            f"{organization_prefix(message.organization_id)}/messages/{message.id}/"
            f"{uuid.uuid4().hex}.{EXTENSIONS[check.detected]}"
        )
        get_storage().save(key, content, check.detected)
        message.media_key = key
        message.media_mime = check.detected
        db.flush()
    return check


def reject_receipt(db: Session, to: Recipient, message: Message, check: MediaCheck) -> Answer:
    assert check.reason is not None
    message.payload = {
        **message.payload,
        "media_rejected": check.reason.value,
        "detected_mime": check.detected,
    }
    db.flush()
    record_event(
        db,
        to.org.id,
        "message.media_rejected",
        lease=to.lease,
        actor=ActorType.SYSTEM,
        message_id=message.id,
        reason=check.reason.value,
    )
    too_large = check.reason == RejectReason.TOO_LARGE
    return text_answer(to, "media_too_large" if too_large else "media_rejected")


def receive_receipt(
    db: Session, to: Recipient, message: Message, content: bytes, declared_mime: str | None
) -> tuple[MediaCheck, Answer]:
    """A receipt from the tenant: the owner reviews it; nothing is confirmed here (rule 3)."""
    assert to.lease is not None
    check = store_receipt_file(db, message, content, declared_mime)
    if not check.accepted:
        return check, reject_receipt(db, to, message, check)
    receipt_review.add_receipt(db, to.lease, to.org, message)
    if receipt_review.holds_reminders(db, to.lease, to.org.timezone, utc_now()):
        messaging.cancel_ready_reminders(db, to.lease, "receipt_received")
    return check, template_answer(
        to, "comprobante_recibido", {"nombre": to.first_name, "propietario": to.org.name}
    )


# -- messages and another date -----------------------------------------------------------------


def write_to_owner(db: Session, to: Recipient, text: str, *, from_portal: bool = False) -> Answer:
    assert to.lease is not None
    inbox.open_or_update(
        db, to.lease, tenant_message_task(to.full_name, text, from_portal=from_portal)
    )
    return text_answer(to, "free_text_ack", {"propietario": to.org.name})


def unplayable_media(db: Session, to: Recipient, media_type: str) -> Answer:
    assert to.lease is not None
    inbox.open_or_update(db, to.lease, tenant_unplayable_task(to.full_name, media_type))
    return text_answer(to, "unsupported_media")


def ask_other_date(
    db: Session, to: Recipient, date: dt.date, note: str | None, *, from_portal: bool = False
) -> Answer:
    """The tenant proposes a date. Nothing is agreed or paused until the owner decides."""
    assert to.lease is not None
    inbox.open_or_update(
        db, to.lease, other_date_task(to.full_name, date, note, from_portal=from_portal)
    )
    record_event(
        db,
        to.org.id,
        "promise.requested",
        lease=to.lease,
        actor=ActorType.TENANT,
        date=date,
        note=note,
    )
    return text_answer(
        to, "other_date_ack", {"propietario": to.org.name, "fecha": format_long_date(date)}
    )


# -- stop and resume the notices ---------------------------------------------------------------


def is_opted_out(db: Session, lease: Lease) -> bool:
    """The tenant stopped the notices of this lease and hasn't turned them back on."""
    consent = latest_consent(db, lease.id)
    return consent is not None and consent.revoked_at is not None


def opt_out(
    db: Session,
    to: Recipient,
    *,
    by: str = "whatsapp",
    actor: ActorType = ActorType.TENANT,
    user_id: uuid.UUID | None = None,
    provider_message_id: str | None = None,
) -> bool:
    """Stop at once and tell the owner. False when there was nothing to stop.

    Assisted notices already prepared stay in the owner's list with a warning and can't be sent.
    """
    assert to.lease is not None
    current = db.scalar(
        select(ConsentRecord).where(
            ConsentRecord.organization_id == to.org.id,
            ConsentRecord.lease_id == to.lease.id,
            ConsentRecord.revoked_at.is_(None),
        )
    )
    if current is None:
        return False
    current.revoked_at = utc_now()
    db.flush()
    record_event(
        db,
        to.org.id,
        "consent.revoked",
        lease=to.lease,
        actor=actor,
        user_id=user_id,
        method={"whatsapp": "whatsapp_baja"}.get(by, by),
        provider_message_id=provider_message_id,
    )
    if actor != ActorType.OWNER:  # the owner already knows: they are the one recording it
        inbox.open_or_update(db, to.lease, consent_revoked_task(to.full_name, by=by))
    messaging.cancel_queued(db, to.lease, "consent_revoked")
    return True


class NotOptedOutError(Exception):
    pass


class AskedOnError(Exception):
    """The date is before the opt-out, or in the future."""

    def __init__(self, stopped_on: dt.date) -> None:
        super().__init__(stopped_on.isoformat())
        self.stopped_on = stopped_on


def record_opt_in(
    db: Session, to: Recipient, *, asked_on: dt.date, note: str | None, user_id: uuid.UUID
) -> ConsentRecord:
    """The tenant asked the owner, on their own chat, to get the notices again."""
    assert to.lease is not None and to.tenant is not None
    last = latest_consent(db, to.lease.id)
    if last is None or last.revoked_at is None:
        raise NotOptedOutError
    now = utc_now()
    stopped_on = last.revoked_at.astimezone(to.zone).date()
    if not stopped_on <= asked_on <= now.astimezone(to.zone).date():
        raise AskedOnError(stopped_on)
    # Only the day is known. Never before the opt-out it undoes, nor in the future.
    noon = dt.datetime.combine(asked_on, dt.time(12), tzinfo=to.zone)
    consent = ConsentRecord(
        organization_id=to.org.id,
        lease_id=to.lease.id,
        tenant_id=to.tenant.id,
        method=ConsentMethod.OWNER_RECORDED,
        evidence=f"Pidió volver a recibir los avisos el {format_day_month(asked_on)} de "
        f"{asked_on.year}." + (f" {note}" if note else ""),
        granted_at=min(now, max(last.revoked_at, noon)),
    )
    db.add(consent)
    db.flush()
    record_event(
        db,
        to.org.id,
        "consent.granted",
        lease=to.lease,
        actor=ActorType.OWNER,
        user_id=user_id,
        method=ConsentMethod.OWNER_RECORDED.value,
        asked_on=asked_on,
        note=note,
    )
    return consent


def opt_in(
    db: Session,
    to: Recipient,
    *,
    method: ConsentMethod,
    evidence: str,
    provider_message_id: str | None = None,
) -> bool:
    """The tenant turns them on by their own hand. False when the notices were already on."""
    assert to.lease is not None and to.tenant is not None
    if not is_opted_out(db, to.lease):
        return False
    db.add(
        ConsentRecord(
            organization_id=to.org.id,
            lease_id=to.lease.id,
            tenant_id=to.tenant.id,
            method=method,
            evidence=evidence,
            granted_at=utc_now(),
        )
    )
    db.flush()
    record_event(
        db,
        to.org.id,
        "consent.granted",
        lease=to.lease,
        actor=ActorType.TENANT,
        method=method.value,
        provider_message_id=provider_message_id,
    )
    item = inbox.find_open(db, to.lease, InboxItemType.CONSENT_REVOKED)
    if item is not None:
        inbox.close_item(db, item, to.lease, actor=ActorType.TENANT, reason="alta")
    return True
