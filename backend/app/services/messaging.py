"""Outbound messages: the rules decide, the channel is chosen, statuses come back.

``send`` never talks to WhatsApp. It asks the rules engine (CLAUDE.md, rule 4), stores the
``Message`` as ``queued`` with its timeline event, and schedules the ``send_message`` job (right
away, or at the next contact window when only the window blocks it). The job checks the rules
again at send time (a BAJA may have arrived meanwhile), picks a session message when the
number's 24-hour window is open or the approved template otherwise, and records the result.

**Two ways out** (rule 15). What the business starts (reminders, welcome, receipts) goes by the
organization's channel: ``automatic`` (the central number, above) or ``assisted``, where the
message becomes a ``ready`` notice in the owner's list and the owner sends it from their own
WhatsApp. The rules are the same for both and run first. A message the central number can't
deliver becomes a ready notice by itself, after checking the rules again. Answers to the tenant
never go assisted: they leave by the door the tenant used.

Assisted notices are written when they are shown: what they say about the lease is stored, but the
owner's name and the accounts are read again each time, so they never offer a deleted account.

The tenant's portal link (automatic channel only) is a key, so stored messages only carry a
placeholder; it is filled in when the text is handed to the channel.
"""

import datetime as dt
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.channels.assisted import account_text, signature
from app.channels.whatsapp import get_whatsapp_channel
from app.channels.whatsapp.base import (
    Button,
    ButtonsSend,
    LinkButton,
    OutboundContent,
    SessionContent,
    StatusUpdate,
    TemplateSend,
    TextSend,
    WhatsAppError,
    content_from_json,
    content_to_json,
)
from app.channels.whatsapp.templates import (
    LINK_PLACEHOLDER,
    Tone,
    catalog,
    portal_base_url,
    tone_for,
)
from app.core.config import get_settings
from app.core.timezone import business_zone, utc_now
from app.domain.holidays import load_holidays
from app.domain.messaging_rules import (
    BUSINESS_INITIATED,
    BlockReason,
    Consent,
    ContactRules,
    MessageKind,
    SendDecision,
    SendRequest,
    next_contact_time,
    validate_send,
)
from app.domain.property_types import full_unit_name, unit_name
from app.jobs.runner import job, schedule
from app.models import (
    AssistantProfile,
    BankAccount,
    Building,
    ConsentRecord,
    InboxItem,
    Lease,
    Message,
    Organization,
    Payment,
    PaymentPromise,
    Tenant,
    Unit,
    User,
    WhatsAppConversation,
)
from app.models.enums import (
    AccountType,
    ActorType,
    ContactType,
    InboxItemStatus,
    InboxItemType,
    MessageChannel,
    MessageContentType,
    MessageDirection,
    MessageStatus,
    NoticeChannel,
    PaymentStatus,
    PromiseStatus,
    UserRole,
)
from app.services import inbox, portal, receipt_review
from app.services.lease_state import RuleSource, contact_rules
from app.services.timeline import record_event

SESSION_WINDOW = dt.timedelta(hours=24)
WEEK = dt.timedelta(days=7)
# A job that wakes up a little early still sends; a much earlier one waits for its time.
EARLY_TOLERANCE = dt.timedelta(minutes=1)
PAYLOAD_PREFIX = "v1"
DEFAULT_ASSISTANT_NAME = "Asistente"
# Reminders are only good for the day; a welcome or a receipt can wait for the owner a while.
NOTICE_LIFE = dt.timedelta(days=7)
NOTICE_PRIORITY = 2
NOTICE_NAMES = {
    MessageKind.COLLECTION_REMINDER: "un recordatorio de pago",
    MessageKind.WELCOME: "la bienvenida",
    MessageKind.RECEIPT: "el recibo de su pago",
}
NO_NEXT_TIME = frozenset(
    {
        BlockReason.NO_CONSENT,
        BlockReason.CONSENT_REVOKED,
        BlockReason.PENDING_PAYMENT,
        BlockReason.RECEIPT_TO_REVIEW,
    }
)
# These never reached the tenant, so they don't count for the frequency limits.
NOT_COUNTED = (MessageStatus.FAILED, MessageStatus.EXPIRED)

STATUS_RANK = {
    MessageStatus.QUEUED: 0,
    MessageStatus.SENT: 1,
    MessageStatus.DELIVERED: 2,
    MessageStatus.READ: 3,
}


class SendBlockedError(Exception):
    def __init__(self, decision: SendDecision, next_contact_time: dt.datetime | None) -> None:
        super().__init__(", ".join(decision.reasons))
        self.reasons = decision.reasons
        self.next_contact_time = next_contact_time


@dataclass
class Recipient:
    org: Organization
    phone: str
    contact_type: ContactType
    tone: Tone
    zone: ZoneInfo
    rules: ContactRules = field(default_factory=ContactRules)
    lease: Lease | None = None
    tenant: Tenant | None = None
    user: User | None = None
    assistant_name: str = DEFAULT_ASSISTANT_NAME
    owner_name: str = ""  # who signs the assisted notices

    @property
    def full_name(self) -> str:
        return self.tenant.full_name if self.tenant else (self.user.full_name if self.user else "")

    @property
    def tenant_name(self) -> str:
        return self.full_name

    @property
    def first_name(self) -> str:
        return first_name(self.full_name)


def first_name(full_name: str) -> str:
    parts = full_name.split()
    return parts[0] if parts else full_name


def unit_label(unit: Unit, building: Building) -> str:
    """ "Apto 302" or "Casa 5"; the property's name when it is a single house."""
    return unit_name(building.type, building.name, unit.code)


def apartment_label(unit: Unit, building: Building) -> str:
    """ "Apto 302, Torre Mirador"."""
    return full_unit_name(building.type, building.name, unit.code)


def button_payload(action: str, lease_id: uuid.UUID | str | None) -> str:
    return f"{PAYLOAD_PREFIX}:{action}:{lease_id or ''}"


def parse_payload(payload: str | None) -> tuple[str, str] | None:
    """("action", "id") from "v1:<action>:<id>"; None for anything else."""
    if not payload:
        return None
    parts = payload.split(":", 2)
    if len(parts) != 3 or parts[0] != PAYLOAD_PREFIX:
        return None
    return parts[1], parts[2]


def owner_user(db: Session, org_id: uuid.UUID) -> User | None:
    """The owner the tenants deal with (one per organization in v1)."""
    return db.scalar(
        select(User)
        .where(User.organization_id == org_id, User.role == UserRole.OWNER)
        .order_by(User.created_at, User.id)
        .limit(1)
    )


def recipient_for_lease(db: Session, lease: Lease) -> Recipient:
    org = db.get(Organization, lease.organization_id)
    tenant = db.get(Tenant, lease.tenant_id)
    assert org is not None and tenant is not None
    assistant = db.scalar(
        select(AssistantProfile).where(AssistantProfile.organization_id == org.id)
    )
    owner = owner_user(db, org.id)
    return Recipient(
        org=org,
        phone=tenant.phone,
        contact_type=ContactType.TENANT,
        tone=tone_for(assistant.tone if assistant else None),
        zone=business_zone(org.timezone),
        rules=contact_rules(RuleSource(db, org.id).for_lease(lease)),
        lease=lease,
        tenant=tenant,
        assistant_name=assistant.display_name if assistant else DEFAULT_ASSISTANT_NAME,
        owner_name=owner.full_name if owner else org.name,
    )


def recipient_for_owner(db: Session, user: User) -> Recipient:
    org = db.get(Organization, user.organization_id)
    assert org is not None and user.whatsapp_phone
    # The owner is always addressed as "tú" (docs/BRAND.md).
    return Recipient(
        org=org,
        phone=user.whatsapp_phone,
        contact_type=ContactType.OWNER,
        tone="tu",
        zone=business_zone(org.timezone),
        user=user,
    )


def lease_params(db: Session, to: Recipient) -> dict[str, str]:
    """Variables the tenant templates share: name, assistant, owner and apartment."""
    assert to.lease is not None
    unit = db.get(Unit, to.lease.unit_id)
    assert unit is not None
    building = db.get(Building, unit.building_id)
    assert building is not None
    return {
        "nombre": to.first_name,
        "asistente": to.assistant_name,
        "propietario": to.org.name,
        "unidad": unit_label(unit, building),
        "apartamento": apartment_label(unit, building),
    }


def latest_consent(db: Session, lease_id: uuid.UUID) -> ConsentRecord | None:
    return db.scalar(
        select(ConsentRecord)
        .where(ConsentRecord.lease_id == lease_id)
        .order_by(ConsentRecord.revoked_at.is_(None).desc(), ConsentRecord.granted_at.desc())
        .limit(1)
    )


def window_open(db: Session, phone: str, now: dt.datetime) -> bool:
    """Meta's 24-hour customer service window for the central number and this phone."""
    last = db.scalar(
        select(WhatsAppConversation.last_inbound_at).where(WhatsAppConversation.phone == phone)
    )
    return last is not None and last > now - SESSION_WINDOW


def _has_reported_payment(db: Session, lease: Lease) -> bool:
    stmt = select(Payment.id).where(
        Payment.organization_id == lease.organization_id,
        Payment.lease_id == lease.id,
        Payment.status == PaymentStatus.REPORTED,
    )
    return db.scalar(stmt.limit(1)) is not None


def _decision(
    db: Session,
    to: Recipient,
    kind: MessageKind,
    now: dt.datetime,
    exclude_message_id: uuid.UUID | None = None,
) -> SendDecision:
    consent: Consent | None = None
    reminders: list[dt.datetime] = []
    promise_date: dt.date | None = None
    pending_payment = False
    receipt_waits = False
    if to.lease is not None:
        row = latest_consent(db, to.lease.id)
        if row is not None:
            consent = Consent(granted_at=row.granted_at, revoked_at=row.revoked_at)
        if kind == MessageKind.COLLECTION_REMINDER:
            stmt = select(Message.created_at).where(
                Message.organization_id == to.org.id,
                Message.lease_id == to.lease.id,
                Message.direction == MessageDirection.OUTBOUND,
                Message.kind == MessageKind.COLLECTION_REMINDER,
                Message.status.not_in(NOT_COUNTED),
                or_(Message.status != MessageStatus.READY, Message.expires_at > now),
                Message.created_at >= now - WEEK,
            )
            if exclude_message_id is not None:
                stmt = stmt.where(Message.id != exclude_message_id)
            reminders = list(db.scalars(stmt).all())
            promise_date = db.scalar(
                select(PaymentPromise.promised_date).where(
                    PaymentPromise.organization_id == to.org.id,
                    PaymentPromise.lease_id == to.lease.id,
                    PaymentPromise.status == PromiseStatus.ACTIVE,
                )
            )
            if get_settings().AUTOMATION_ENABLED:
                pending_payment = _has_reported_payment(db, to.lease)
                receipt_waits = receipt_review.holds_reminders(db, to.lease, to.org.timezone, now)
    elif kind in BUSINESS_INITIATED:
        raise ValueError(f"{kind} messages need a lease")
    return validate_send(
        SendRequest(
            kind=kind,
            at=now,
            consent=consent,
            reminders_sent=reminders,
            active_promise_date=promise_date,
            has_pending_payment=pending_payment,
            has_receipt_to_review=receipt_waits,
        ),
        to.rules,
        load_holidays(),
        to.zone,
    )


def next_window(to: Recipient, now: dt.datetime) -> dt.datetime | None:
    try:
        return next_contact_time(now, to.rules, load_holidays(), to.zone)
    except ValueError:
        return None


def template_content(
    to: Recipient, template_key: str, params: dict[str, str]
) -> tuple[TemplateSend, SessionContent]:
    """The approved template, and the same text as a session message for an open window."""
    cat = catalog()
    definition = cat.template(template_key)
    body = cat.render_template(template_key, to.tone, params)
    footer = cat.footer(to.tone) if definition.footer else None
    lease_id = to.lease.id if to.lease else None
    buttons = tuple(
        Button(button_payload(b.action or "", lease_id), b.text) for b in definition.quick_replies
    )
    link = cat.link_button(definition)
    template = TemplateSend(
        name=definition.meta_name(to.tone),
        language=cat.language,
        params={name: params[name] for name in definition.variables},
        buttons=buttons,
        link_button=LinkButton(link.text, portal_base_url()) if link else None,
        footer=footer,
        preview=body,
    )
    if link is not None:
        # A session message can't mix quick replies and links: the link goes in the text.
        body = f"{body}\n\n{link.text}: {LINK_PLACEHOLDER}"
    session: SessionContent
    if buttons:
        session = ButtonsSend(body=body, buttons=buttons, footer=footer)
    else:
        session = TextSend(body=f"{body}\n\n{footer}" if footer else body)
    return template, session


def _template_payload(key: str, content: TemplateSend, params: dict[str, str]) -> dict[str, Any]:
    names = catalog().template(key).assisted_variables
    return {
        "template_key": key,
        "template": content_to_json(content),
        # What the assisted text says about the lease; the owner's data is read when it is shown.
        "assisted": {name: params[name] for name in names if name in params},
    }


def _event_payload(message: Message) -> dict[str, Any]:
    return {
        "message_id": message.id,
        "kind": message.kind.value if message.kind else None,
        "template": message.payload.get("template_key"),
        "text_key": message.payload.get("text_key"),
        "contact_type": message.contact_type.value,
    }


def send(
    db: Session,
    to: Recipient,
    kind: MessageKind,
    *,
    template: str | None = None,
    params: dict[str, str] | None = None,
    session: SessionContent | None = None,
    text_key: str | None = None,
    actor: ActorType = ActorType.AGENT,
    user_id: uuid.UUID | None = None,
    wait_for_window: bool = True,
    details: dict[str, str] | None = None,
) -> Message:
    """Validate one message and queue it, or leave it ready for the owner in assisted mode.

    ``details`` are kept with the message (e.g. which due date a reminder was about).
    Raises SendBlockedError when the rules say no.
    """
    if template is None and session is None:
        raise ValueError("A message needs a template or a session content")
    now = utc_now()
    assisted = kind in BUSINESS_INITIATED and notice_channel(to.org) == NoticeChannel.ASSISTED
    ready = _ready_notice(db, to.lease, kind, now) if to.lease else None
    decision = _decision(db, to, kind, now, exclude_message_id=ready.id if ready else None)
    scheduled_for: dt.datetime | None = None
    if not decision.allowed:
        next_time = None
        # Waiting for a time window makes sense; waiting for consent or the owner doesn't.
        if not NO_NEXT_TIME & set(decision.reasons):
            next_time = next_window(to, now)
        if decision.only_outside_window and wait_for_window and next_time is not None:
            scheduled_for = next_time
        else:
            if to.lease is not None:
                record_event(
                    db,
                    to.org.id,
                    "message.blocked",
                    lease=to.lease,
                    actor=actor,
                    user_id=user_id,
                    kind=kind.value,
                    template=template,
                    reasons=[r.value for r in decision.reasons],
                )
            raise SendBlockedError(decision, next_time)

    if ready is not None:
        if assisted:
            return ready  # already waiting for the owner: one notice, not two
        cancel_notice(db, ready, to.lease, "replaced")

    payload: dict[str, Any] = {"text_key": text_key, **(details or {})}
    body = ""
    if template is not None:
        template_send, derived_session = template_content(to, template, params or {})
        payload |= _template_payload(template, template_send, params or {})
        session = session or derived_session
        body = template_send.preview
    if session is not None:
        payload["session"] = content_to_json(session)
        body = body or session.body

    message = Message(
        organization_id=to.org.id,
        lease_id=to.lease.id if to.lease else None,
        tenant_id=to.tenant.id if to.tenant else None,
        user_id=to.user.id if to.user else None,
        channel=MessageChannel.WHATSAPP,
        direction=MessageDirection.OUTBOUND,
        kind=kind,
        contact_type=to.contact_type,
        contact_phone=to.phone,
        content_type=MessageContentType.TEXT,
        body=body,
        payload=payload,
        status=MessageStatus.QUEUED,
        scheduled_for=scheduled_for,
        created_at=now,
        updated_at=now,
    )
    db.add(message)
    db.flush()
    if assisted and scheduled_for is None:
        _make_ready(db, message, to, now, actor=actor, user_id=user_id)
        return message
    record_event(
        db,
        to.org.id,
        "message.scheduled" if scheduled_for else "message.queued",
        lease=to.lease,
        actor=actor,
        user_id=user_id,
        scheduled_for=scheduled_for,
        **_event_payload(message),
    )
    schedule(db, "send_message", str(message.id), at=scheduled_for)
    return message


def send_welcome(db: Session, lease: Lease, user_id: uuid.UUID | None = None) -> Message | None:
    """Welcome when a lease is created with consent.

    Outside the contact window it is scheduled for the next valid moment. Never raises: a
    blocked welcome (e.g. no consent) must not undo the lease.
    """
    to = recipient_for_lease(db, lease)
    try:
        return send(
            db,
            to,
            MessageKind.WELCOME,
            template="bienvenida",
            params=lease_params(db, to),
            actor=ActorType.SYSTEM,
            user_id=user_id,
        )
    except SendBlockedError:
        return None


# -- assisted mode -----------------------------------------------------------------------------


def notice_channel(org: Organization) -> NoticeChannel:
    """How notices of this organization go out now.

    Without a central number that really sends (production before Meta's approval) every notice
    is assisted, whatever the organization chose.
    """
    if not get_settings().automatic_notices_available:
        return NoticeChannel.ASSISTED
    return org.notice_channel


def _ready_notice(db: Session, lease: Lease, kind: MessageKind, now: dt.datetime) -> Message | None:
    if kind not in BUSINESS_INITIATED:
        return None
    return db.scalar(
        select(Message)
        .where(
            Message.organization_id == lease.organization_id,
            Message.lease_id == lease.id,
            Message.kind == kind,
            Message.status == MessageStatus.READY,
            Message.expires_at > now,
        )
        .order_by(Message.created_at.desc())
        .limit(1)
    )


def active_accounts(db: Session, org_id: uuid.UUID) -> Sequence[BankAccount]:
    return db.scalars(
        select(BankAccount)
        .where(BankAccount.organization_id == org_id, BankAccount.is_active)
        .order_by(BankAccount.created_at, BankAccount.id)
    ).all()


def assisted_text(db: Session, message: Message, to: Recipient) -> str:
    """The text to send, with the owner's name and accounts as they are now."""
    payload = message.payload
    params = {
        # A notice queued before the assisted texts had their own variables.
        **payload["template"]["params"],
        **payload.get("assisted", {}),
        "firma": signature(to.owner_name, to.org.name),
    }
    accounts = [
        account_text(
            account.bank_name,
            savings=account.account_type == AccountType.SAVINGS,
            number=account.account_number,
            holder=account.holder_name,
            owner_name=to.owner_name,
        )
        for account in active_accounts(db, to.org.id)
    ]
    return catalog().render_assisted(payload["template_key"], to.tone, params, accounts)


def _with_link(db: Session, to: Recipient, content: OutboundContent) -> OutboundContent:
    """The copy handed to the channel, with the tenant's link where the stored one has a gap."""
    if to.lease is None:
        return content
    if isinstance(content, TemplateSend):
        if content.link_button is None:
            return content
        token = portal.token_for(portal.ensure_link(db, to.lease))
        return replace(content, link_button=replace(content.link_button, suffix=token))
    if LINK_PLACEHOLDER not in content.body:
        return content
    url = portal.url_for(portal.ensure_link(db, to.lease))
    return replace(content, body=content.body.replace(LINK_PLACEHOLDER, url))


def check_notice(db: Session, to: Recipient, message: Message, now: dt.datetime) -> SendDecision:
    """May this ready notice be sent right now? Things change after it was prepared."""
    assert message.kind is not None
    return _decision(db, to, message.kind, now, exclude_message_id=message.id)


def notice_expiry(kind: MessageKind | None, now: dt.datetime, zone: ZoneInfo) -> dt.datetime:
    if kind != MessageKind.COLLECTION_REMINDER:
        return now + NOTICE_LIFE
    tomorrow = now.astimezone(zone).date() + dt.timedelta(days=1)
    return dt.datetime.combine(tomorrow, dt.time(0), tzinfo=zone)


def _make_ready(
    db: Session,
    message: Message,
    to: Recipient,
    now: dt.datetime,
    *,
    actor: ActorType = ActorType.SYSTEM,
    user_id: uuid.UUID | None = None,
) -> None:
    """The rules said yes: leave the notice in the owner's list ("Avisos de hoy")."""
    assert to.lease is not None and message.kind is not None
    body = assisted_text(db, message, to)  # it reads the database: before touching the message
    message.channel = MessageChannel.ASSISTED
    message.status = MessageStatus.READY
    message.content_type = MessageContentType.TEXT
    message.template = None
    message.body = body
    message.scheduled_for = None
    message.expires_at = notice_expiry(message.kind, now, to.zone)
    message.status_updated_at = now
    db.flush()
    inbox.create_item(
        db,
        to.lease,
        InboxItemType.NOTICE_READY,
        f"Aviso listo para enviar a {to.full_name}: {NOTICE_NAMES[message.kind]}.",
        NOTICE_PRIORITY,
        message_id=message.id,
    )
    record_event(
        db,
        to.org.id,
        "notice.prepared",
        lease=to.lease,
        actor=actor,
        user_id=user_id,
        expires_at=message.expires_at,
        after_failure=message.error is not None,
        **_event_payload(message),
    )
    schedule(db, "expire_notice", str(message.id), at=message.expires_at)


def _fall_back_to_assisted(db: Session, message: Message, now: dt.datetime) -> None:
    """The central number couldn't deliver a notice: the same message goes to the owner's list.

    The rules are checked again. A reminder that failed outside the contact window stays failed
    (it isn't carried over to another day); a welcome or a receipt waits for the next window.
    """
    if message.kind not in BUSINESS_INITIATED or not message.payload.get("template"):
        return
    to = _recipient_for_message(db, message)
    if to is None or to.lease is None or not to.lease.is_active:
        return
    decision = _decision(db, to, message.kind, now, exclude_message_id=message.id)
    if decision.allowed:
        _make_ready(db, message, to, now)
        return
    if message.kind == MessageKind.COLLECTION_REMINDER or not decision.only_outside_window:
        return
    next_time = next_window(to, now)
    if next_time is None:
        return
    message.channel = MessageChannel.ASSISTED
    message.status = MessageStatus.QUEUED
    message.scheduled_for = next_time
    db.flush()
    record_event(
        db,
        message.organization_id,
        "message.scheduled",
        lease=to.lease,
        actor=ActorType.SYSTEM,
        scheduled_for=next_time,
        **_event_payload(message),
    )
    schedule(db, "send_message", str(message.id), at=next_time)


def _notice_item(db: Session, message: Message) -> InboxItem | None:
    return db.scalar(
        select(InboxItem).where(
            InboxItem.organization_id == message.organization_id,
            InboxItem.message_id == message.id,
            InboxItem.type == InboxItemType.NOTICE_READY,
            InboxItem.status == InboxItemStatus.OPEN,
        )
    )


def _close_notice(
    db: Session,
    message: Message,
    lease: Lease | None,
    event: str,
    *,
    item_status: InboxItemStatus = InboxItemStatus.RESOLVED,
    actor: ActorType = ActorType.SYSTEM,
    user_id: uuid.UUID | None = None,
    reason: str | None = None,
) -> None:
    now = utc_now()
    message.status_updated_at = now
    db.flush()
    # The notice's own event says it all: no separate "inbox.resolved".
    item = _notice_item(db, message)
    if item is not None:
        item.status = item_status
        item.resolved_at = now
        db.flush()
    record_event(
        db,
        message.organization_id,
        event,
        lease=lease,
        actor=actor,
        user_id=user_id,
        reason=reason,
        **_event_payload(message),
    )


def cancel_notice(
    db: Session,
    message: Message,
    lease: Lease | None,
    reason: str,
    *,
    actor: ActorType = ActorType.SYSTEM,
    user_id: uuid.UUID | None = None,
) -> None:
    """Take a ready notice off the list without sending it."""
    message.status = MessageStatus.FAILED
    message.error = f"cancelled: {reason}"
    _close_notice(
        db,
        message,
        lease,
        "notice.cancelled",
        item_status=InboxItemStatus.DISMISSED,
        actor=actor,
        user_id=user_id,
        reason=reason,
    )


def rewrite_notice(
    db: Session, message: Message, to: Recipient, template: str, params: dict[str, str], reason: str
) -> None:
    """The debt changed before the owner sent it: the same notice, with today's numbers."""
    content, session = template_content(to, template, params)
    before = message.payload
    payload = {**before, **_template_payload(template, content, params)}
    if payload["assisted"] == before.get("assisted") and before.get("template_key") == template:
        return
    message.payload = {**payload, "session": content_to_json(session)}
    message.body = assisted_text(db, message, to)
    db.flush()
    record_event(
        db,
        to.org.id,
        "notice.updated",
        lease=to.lease,
        actor=ActorType.SYSTEM,
        reason=reason,
        **_event_payload(message),
    )


def ready_reminders(db: Session, lease: Lease) -> list[Message]:
    return [m for m in _ready_of(db, lease) if m.kind == MessageKind.COLLECTION_REMINDER]


def _ready_of(db: Session, lease: Lease) -> list[Message]:
    return list(
        db.scalars(
            select(Message).where(
                Message.organization_id == lease.organization_id,
                Message.lease_id == lease.id,
                Message.status == MessageStatus.READY,
            )
        ).all()
    )


def cancel_ready_reminders(db: Session, lease: Lease, reason: str) -> int:
    """A reminder nobody sent yet is out of date: the tenant paid, or agreed a date."""
    notices = ready_reminders(db, lease)
    for message in notices:
        cancel_notice(db, message, lease, reason)
    return len(notices)


def stop_lease_notices(db: Session, lease: Lease, reason: str) -> None:
    """The lease ended: nothing prepared or scheduled for it goes out."""
    for message in _ready_of(db, lease):
        cancel_notice(db, message, lease, reason)
    cancel_queued(db, lease, reason)


@job("expire_notice")
def expire_notice(db: Session, message_id: str) -> None:
    """Nobody sent it in time. It doesn't pile up: tomorrow has its own notice, if any."""
    message = db.scalar(
        select(Message).where(Message.id == uuid.UUID(message_id)).with_for_update()
    )
    if message is None or message.status != MessageStatus.READY or message.expires_at is None:
        return
    if utc_now() < message.expires_at:
        schedule(db, "expire_notice", message_id, at=message.expires_at)
        return
    message.status = MessageStatus.EXPIRED
    lease = db.get(Lease, message.lease_id) if message.lease_id else None
    _close_notice(db, message, lease, "notice.expired", item_status=InboxItemStatus.DISMISSED)


def mark_notice_sent(db: Session, message: Message, to: Recipient, user_id: uuid.UUID) -> None:
    """The owner says they sent it: only they can know."""
    now = utc_now()
    message.body = assisted_text(db, message, to)  # what the owner had on the screen
    message.status = MessageStatus.SENT
    message.sent_at = now
    message.contact_phone = to.phone
    _close_notice(
        db, message, to.lease, "notice.sent_by_owner", actor=ActorType.OWNER, user_id=user_id
    )


# -- the queue ---------------------------------------------------------------------------------


def _recipient_for_message(db: Session, message: Message) -> Recipient | None:
    if message.lease_id is not None:
        lease = db.get(Lease, message.lease_id)
        return recipient_for_lease(db, lease) if lease else None
    if message.user_id is not None:
        user = db.get(User, message.user_id)
        return recipient_for_owner(db, user) if user and user.whatsapp_phone else None
    return None


def _fail(db: Session, message: Message, lease: Lease | None, event: str, error: str) -> None:
    message.status = MessageStatus.FAILED
    message.error = error[:500]
    message.status_updated_at = utc_now()
    db.flush()
    record_event(
        db,
        message.organization_id,
        event,
        lease=lease,
        actor=ActorType.SYSTEM,
        error=message.error,
        **_event_payload(message),
    )


def _content_type(content: OutboundContent) -> MessageContentType:
    if isinstance(content, TemplateSend):
        return MessageContentType.TEMPLATE
    if isinstance(content, TextSend):
        return MessageContentType.TEXT
    return MessageContentType.INTERACTIVE


def deliver(db: Session, message_id: uuid.UUID) -> None:
    """The send_message job: check again, pick session or template, hand it to the channel."""
    message = db.scalar(select(Message).where(Message.id == message_id).with_for_update())
    if message is None or message.status != MessageStatus.QUEUED:
        return  # already sent, failed or cancelled: jobs may run twice
    now = utc_now()
    if message.scheduled_for is not None and message.scheduled_for > now + EARLY_TOLERANCE:
        schedule(db, "send_message", str(message.id), at=message.scheduled_for)
        return
    to = _recipient_for_message(db, message)
    if to is None:
        _fail(db, message, None, "message.failed", "recipient_not_found")
        return
    assert message.kind is not None
    if to.lease and not to.lease.is_active and message.kind in BUSINESS_INITIATED:
        _fail(db, message, to.lease, "message.cancelled", "cancelled: lease_ended")
        return
    decision = _decision(db, to, message.kind, now, exclude_message_id=message.id)
    if not decision.allowed:
        next_time = next_window(to, now) if decision.only_outside_window else None
        if next_time is not None:
            message.scheduled_for = next_time
            db.flush()
            record_event(
                db,
                message.organization_id,
                "message.scheduled",
                lease=to.lease,
                actor=ActorType.SYSTEM,
                scheduled_for=next_time,
                **_event_payload(message),
            )
            schedule(db, "send_message", str(message.id), at=next_time)
            return
        reasons = ", ".join(r.value for r in decision.reasons)
        _fail(db, message, to.lease, "message.cancelled", f"cancelled: {reasons}")
        return

    if message.kind in BUSINESS_INITIATED and (
        message.channel == MessageChannel.ASSISTED
        or notice_channel(to.org) == NoticeChannel.ASSISTED
    ):
        _make_ready(db, message, to, now)
        return

    content: OutboundContent | None = None
    if window_open(db, to.phone, now) and message.payload.get("session"):
        content = content_from_json(message.payload["session"])
    elif message.payload.get("template"):
        content = content_from_json(message.payload["template"])
    if content is None:
        _fail(db, message, to.lease, "message.failed", "window_closed_without_template")
        return

    try:
        provider_id = get_whatsapp_channel().send(to.phone, _with_link(db, to, content))
    except WhatsAppError as exc:
        code = f"{exc.code}: " if exc.code is not None else ""
        _fail(db, message, to.lease, "message.failed", f"{code}{exc}")
        _fall_back_to_assisted(db, message, now)
        return
    message.provider_message_id = provider_id
    message.status = MessageStatus.SENT
    message.content_type = _content_type(content)
    message.template = content.name if isinstance(content, TemplateSend) else None
    message.sent_at = now
    message.status_updated_at = now
    db.flush()
    record_event(
        db,
        message.organization_id,
        "message.sent",
        lease=to.lease,
        actor=ActorType.SYSTEM,
        sent_as=message.content_type.value,
        provider_message_id=provider_id,
        **_event_payload(message),
    )


@job("send_message")
def send_message_job(db: Session, message_id: str) -> None:
    deliver(db, uuid.UUID(message_id))


def cancel_queued(db: Session, lease: Lease, reason: str) -> int:
    """Cancel the lease's business-initiated messages that haven't gone out (e.g. after BAJA)."""
    queued = db.scalars(
        select(Message).where(
            Message.organization_id == lease.organization_id,
            Message.lease_id == lease.id,
            Message.direction == MessageDirection.OUTBOUND,
            Message.status == MessageStatus.QUEUED,
            Message.kind.in_(BUSINESS_INITIATED),
        )
    ).all()
    for message in queued:
        _fail(db, message, lease, "message.cancelled", f"cancelled: {reason}")
    return len(queued)


def apply_status(db: Session, update: StatusUpdate) -> bool:
    """Delivery status from the provider. Only moves forward; returns True when it changed."""
    message = db.scalar(
        select(Message)
        .where(
            Message.provider_message_id == update.provider_message_id,
            Message.direction == MessageDirection.OUTBOUND,
        )
        .with_for_update()
    )
    if message is None or message.status == MessageStatus.FAILED:
        return False
    if message.channel != MessageChannel.WHATSAPP:
        return False  # it already failed and became an assisted notice: a late status is noise
    new = MessageStatus(update.status)
    if new == MessageStatus.FAILED:
        if message.status == MessageStatus.READ:
            return False
        error = " ".join(
            part
            for part in (
                f"{update.error_code}:" if update.error_code is not None else None,
                update.error_title,
            )
            if part
        )
        message.error = (error or "failed")[:500]
    elif STATUS_RANK[new] <= STATUS_RANK[message.status]:
        return False
    message.status = new
    message.status_updated_at = update.timestamp
    db.flush()
    lease = db.get(Lease, message.lease_id) if message.lease_id else None
    record_event(
        db,
        message.organization_id,
        f"message.{new.value}",
        lease=lease,
        actor=ActorType.SYSTEM,
        provider_message_id=update.provider_message_id,
        error=message.error if new == MessageStatus.FAILED else None,
        **_event_payload(message),
    )
    if new == MessageStatus.FAILED:
        _fall_back_to_assisted(db, message, utc_now())
    return True
