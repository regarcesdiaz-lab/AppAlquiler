"""Local WhatsApp simulator (development only; never mounted in production).

Page: GET /dev/whatsapp. In v1 it stands in for the owner's screens until the app has them (phase
10): each lease with its visible state, the notices that are ready (text, wa.me link, mark as
sent), "Recordar ahora", the tenant's link and QR, "Registrar pago", "Anular pago", the agreed date,
"Ajustar balance" and "Desvincular"; and each property with its units, its former tenants, "Agregar
inquilino", the month's collections and the PDF. Those actions call the same routes as the app, as
that organization's owner.

With AUTOMATION_ENABLED it is also the central number: what you type there becomes a webhook
payload in Meta's exact format and goes through the same function as the real webhook (parser →
queue → idempotency → router).
Delivery statuses come back through the same status updater: "delivered" on the next refresh,
"read" while that chat is open.

With PORTAL_ENABLED it also opens the tenant's portal. Off, those parts answer 404 and the page
hides them.

No authentication: it lists every test tenant and owner in the local database. It is only
mounted when APP_ENV is not production and MESSAGING_MODE=simulator.
"""

import datetime as dt
import json
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Response, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, select

from app.api.deps import AUTOMATION_ONLY, PORTAL_ONLY, AuthContext, DbSession
from app.api.v1 import collections as collection_routes
from app.api.v1 import lease_money
from app.api.v1 import leases as lease_routes
from app.api.v1 import payments as payment_routes
from app.api.v1 import properties as property_routes
from app.channels.whatsapp import get_simulator
from app.channels.whatsapp.base import MAX_MEDIA_BYTES, StatusUpdate
from app.channels.whatsapp.simulator import new_provider_id
from app.core.config import get_settings
from app.core.timezone import local_today, utc_now
from app.domain.phones import InvalidPhoneError, normalize_phone
from app.models import (
    Building,
    Lease,
    Message,
    Organization,
    Payment,
    Tenant,
    Unit,
    User,
    WhatsAppConversation,
)
from app.models.enums import (
    AuthMethod,
    MessageChannel,
    MessageDirection,
    MessageStatus,
    NoticeChannel,
    PaymentStatus,
)
from app.schemas.notices import WhatsAppLinkOut
from app.schemas.properties import LeaseWriteOut, PropertyIn, PropertyTenantIn
from app.services import messaging, portal, reminders
from app.services.inbound import find_candidates, handle_webhook_payload, is_opted_out
from app.services.lease_state import load_lease_state
from app.services.messaging import SESSION_WINDOW, apartment_label, latest_consent
from app.services.notices import list_notices
from app.services.report import payment_text

router = APIRouter(prefix="/dev/whatsapp", include_in_schema=False)
PAGE = Path(__file__).resolve().parent / "static" / "simulator.html"
OWNER_PANEL_TITLE = "Panel de pruebas del dueño"  # v1: there is no central number
SIMULATED_PHONE_NUMBER_ID = "SIMULATOR"
# A status for a message whose send hasn't committed yet waits for the next refresh.
STATUS_GRACE = dt.timedelta(seconds=5)
PAYMENTS_SHOWN = 6
UNDELIVERABLE = (131026, "Message undeliverable")


def _phone(raw: str) -> str:
    try:
        return normalize_phone(raw)
    except InvalidPhoneError:
        raise HTTPException(422, "Número inválido") from None


class SimulatedMessage(BaseModel):
    phone: str
    type: Literal["text", "button", "interactive", "image", "document", "audio"]
    text: str | None = Field(default=None, max_length=4096)
    payload: str | None = Field(default=None, max_length=256)
    interactive_type: Literal["button_reply", "list_reply"] = "button_reply"
    media_id: str | None = None
    mime: str | None = None
    filename: str | None = None
    context_id: str | None = None
    repeat_last: bool = False


def _meta_payload(message: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "SIMULATOR-WABA",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "18090000000",
                                "phone_number_id": get_settings().WHATSAPP_PHONE_NUMBER_ID
                                or SIMULATED_PHONE_NUMBER_ID,
                            },
                            "contacts": [
                                {"profile": {"name": "Simulador"}, "wa_id": message["from"]}
                            ],
                            "messages": [message],
                        },
                    }
                ],
            }
        ],
    }


def _status_payload(update: StatusUpdate, phone: str) -> dict[str, Any]:
    status: dict[str, Any] = {
        "id": update.provider_message_id,
        "status": update.status,
        "timestamp": str(int(update.timestamp.timestamp())),
        "recipient_id": phone.lstrip("+"),
    }
    if update.error_code is not None:
        status["errors"] = [{"code": update.error_code, "title": update.error_title}]
    payload = _meta_payload({"from": phone.lstrip("+")})
    value = payload["entry"][0]["changes"][0]["value"]
    value.pop("messages")
    value.pop("contacts")
    value["statuses"] = [status]
    return payload


def _meta_message(data: SimulatedMessage, phone: str, provider_id: str) -> dict[str, Any]:
    message: dict[str, Any] = {
        "from": phone.lstrip("+"),
        "id": provider_id,
        "timestamp": str(int(utc_now().timestamp())),
        "type": data.type,
    }
    if data.context_id:
        message["context"] = {"from": "18090000000", "id": data.context_id}
    if data.type == "text":
        message["text"] = {"body": data.text or ""}
    elif data.type == "button":
        message["button"] = {"payload": data.payload, "text": data.text}
    elif data.type == "interactive":
        message["interactive"] = {
            "type": data.interactive_type,
            data.interactive_type: {"id": data.payload, "title": data.text},
        }
    elif data.type in {"image", "document"}:
        media: dict[str, Any] = {"id": data.media_id, "mime_type": data.mime}
        if data.text:
            media["caption"] = data.text
        if data.type == "document":
            media["filename"] = data.filename
        message[data.type] = media
    elif data.type == "audio":
        message["audio"] = {"id": "sim-audio", "mime_type": "audio/ogg; codecs=opus", "voice": True}
    return message


@router.get("")
def page() -> HTMLResponse:
    title = "Simulador de WhatsApp" if get_settings().AUTOMATION_ENABLED else OWNER_PANEL_TITLE
    return HTMLResponse(PAGE.read_text(encoding="utf-8").replace("{{page_title}}", title))


@router.get("/api/features")
def features() -> dict[str, bool]:
    settings = get_settings()
    return {"automation": settings.AUTOMATION_ENABLED, "portal": settings.PORTAL_ENABLED}


@router.get("/api/contacts")
def contacts(db: DbSession) -> list[dict[str, Any]]:
    by_phone: dict[str, dict[str, Any]] = {}

    def entry(phone: str) -> dict[str, Any]:
        return by_phone.setdefault(phone, {"phone": phone, "name": None, "roles": []})

    rows = db.execute(
        select(Tenant, Lease, Organization, Unit, Building)
        .join(
            Lease,
            and_(Lease.tenant_id == Tenant.id, Lease.organization_id == Tenant.organization_id),
        )
        .join(Organization, Organization.id == Lease.organization_id)
        .join(Unit, and_(Unit.id == Lease.unit_id, Unit.organization_id == Lease.organization_id))
        .join(
            Building,
            and_(Building.id == Unit.building_id, Building.organization_id == Unit.organization_id),
        )
        .where(Lease.is_active)
        .order_by(Tenant.full_name)
    ).all()
    for tenant, _lease, org, unit, building in rows:
        item = entry(tenant.phone)
        item["name"] = item["name"] or tenant.full_name
        item["roles"].append(
            {"role": "tenant", "org": org.name, "unit": apartment_label(unit, building)}
        )
    for user, org in db.execute(
        select(User, Organization)
        .join(Organization, Organization.id == User.organization_id)
        .where(User.whatsapp_phone.is_not(None))
    ).all():
        item = entry(user.whatsapp_phone)
        item["name"] = item["name"] or user.full_name
        item["roles"].append({"role": "owner", "org": org.name, "unit": None})
    for phone in get_simulator().phones():
        entry(phone)
    return sorted(by_phone.values(), key=lambda c: (c["name"] is None, c["name"] or c["phone"]))


def _sync_statuses(db: DbSession, phone: str, viewing: bool) -> None:
    """Simulated delivery: delivered on refresh, read while the chat is open."""
    simulator = get_simulator()
    now = utc_now()
    for item in simulator.chat(phone):
        if item["direction"] != "out" or item["status"] in {"read", "failed"}:
            continue
        targets = ["delivered"] if item["status"] == "sent" else []
        if viewing:
            targets.append("read")
        if not targets:
            continue
        in_db = db.scalar(select(Message.id).where(Message.provider_message_id == item["id"]))
        if in_db is None and now - dt.datetime.fromisoformat(item["at"]) < STATUS_GRACE:
            continue  # its send job hasn't committed yet
        for target in targets:
            update = StatusUpdate(item["id"], target, now)  # type: ignore[arg-type]
            handle_webhook_payload(db, _status_payload(update, phone))
            simulator.set_status(phone, item["id"], target)
    db.commit()


def _payments(db: DbSession, lease: Lease) -> list[dict[str, Any]]:
    stmt = (
        select(Payment)
        .where(
            Payment.lease_id == lease.id,
            Payment.status.in_([PaymentStatus.CONFIRMED, PaymentStatus.VOIDED]),
        )
        .order_by(Payment.paid_on.desc().nulls_last(), Payment.created_at.desc())
        .limit(PAYMENTS_SHOWN)
    )
    return [
        {
            "id": str(p.id),
            "amount": str(p.amount),
            "text": payment_text(p),
            "voided": p.status == PaymentStatus.VOIDED,
            "void_reason": p.void_reason,
        }
        for p in db.scalars(stmt).all()
    ]


@router.get("/api/chats/{phone}")
def chat(phone: str, db: DbSession, viewing: bool = False) -> dict[str, Any]:
    phone = _phone(phone)
    entries = []
    if get_settings().AUTOMATION_ENABLED:  # off, nothing goes through the central number
        _sync_statuses(db, phone, viewing)
        entries = get_simulator().chat(phone)
    ids = [e["id"] for e in entries]
    stored = {
        m.provider_message_id: m
        for m in db.scalars(select(Message).where(Message.provider_message_id.in_(ids))).all()
    }
    for item in entries:
        message = stored.get(item["id"])
        item["stored"] = message is not None
        if message is not None and message.direction == MessageDirection.OUTBOUND:
            item["status"] = message.status.value
            item["kind"] = message.kind.value if message.kind else None
            item["error"] = message.error

    last_inbound = db.scalar(
        select(WhatsAppConversation.last_inbound_at).where(WhatsAppConversation.phone == phone)
    )
    window_until = last_inbound + SESSION_WINDOW if last_inbound else None
    leases = []
    for candidate in find_candidates(db, phone):
        if candidate.lease is None:
            continue
        consent = latest_consent(db, candidate.lease.id)
        zone = candidate.org.timezone
        visible = load_lease_state(db, candidate.lease, local_today(zone), zone).visible
        leases.append(
            {
                "state": visible.state.value,
                "status": " · ".join(filter(None, [visible.label, visible.detail])),
                "amount_due": str(visible.amount_due),
                "today": local_today(zone).isoformat(),
                "payments": _payments(db, candidate.lease),
                "org": candidate.org.name,
                "org_id": str(candidate.org.id),
                "channel": messaging.notice_channel(candidate.org).value,
                "lease_id": str(candidate.lease.id),
                "notices": [
                    {
                        "message_id": str(view.message.id),
                        "kind": view.message.kind,
                        "reason": view.reason,
                        "can_send": view.can_send,
                        "warning": view.warning,
                        "text": view.text,
                        "whatsapp_url": view.whatsapp_url,
                    }
                    for view in list_notices(db, candidate.org.id)
                    if view.message.lease_id == candidate.lease.id
                ],
                "unit": apartment_label(candidate.unit, candidate.building)
                if candidate.unit and candidate.building
                else "",
                "consent": "baja"
                if is_opted_out(db, candidate.lease)
                else ("vigente" if consent else "sin consentimiento"),
            }
        )
    scheduled = [
        {"body": m.body, "scheduled_for": m.scheduled_for.isoformat(), "kind": m.kind}
        for m in db.scalars(
            select(Message)
            .where(
                Message.contact_phone == phone,
                Message.status == MessageStatus.QUEUED,
                Message.scheduled_for.is_not(None),
            )
            .order_by(Message.scheduled_for)
        ).all()
        if m.scheduled_for
    ]
    db.commit()  # the statuses synced above, and a link the portal may have made
    return {
        "phone": phone,
        "entries": entries,
        "window_open_until": window_until.isoformat()
        if window_until and window_until > utc_now()
        else None,
        "leases": leases,
        "scheduled": scheduled,
    }


@router.post("/api/messages", dependencies=AUTOMATION_ONLY)
def send_as_contact(data: SimulatedMessage, db: DbSession) -> dict[str, Any]:
    simulator = get_simulator()
    phone = _phone(data.phone)
    last_key = f"{simulator.prefix}:last_in:{phone}"
    if data.repeat_last:
        raw = simulator.redis.get(last_key)
        if raw is None:
            raise HTTPException(409, "Todavía no hay un mensaje para repetir")
        payload = json.loads(raw)
        provider_id = payload["entry"][0]["changes"][0]["value"]["messages"][0]["id"]
        simulator.record_inbound(phone, provider_id, {"type": "repeat", "text": "(repetido)"})
    else:
        provider_id = new_provider_id()
        payload = _meta_payload(_meta_message(data, phone, provider_id))
        simulator.redis.set(last_key, json.dumps(payload), ex=24 * 3600)
        simulator.record_inbound(
            phone,
            provider_id,
            {"type": data.type, "text": data.text, "filename": data.filename},
        )
    handle_webhook_payload(db, payload)
    db.commit()
    return {"provider_message_id": provider_id}


@router.post("/api/media", dependencies=AUTOMATION_ONLY)
def upload_media(file: UploadFile) -> dict[str, Any]:
    content = file.file.read(MAX_MEDIA_BYTES + 1)
    if len(content) > MAX_MEDIA_BYTES:
        raise HTTPException(413, "El archivo pasa de 10 MB")
    mime = file.content_type or "application/octet-stream"
    media_id = get_simulator().store_media(content, mime, file.filename)
    return {"media_id": media_id, "mime": mime, "filename": file.filename}


@router.post("/api/chats/{phone}/fail-last", dependencies=AUTOMATION_ONLY)
def fail_last(phone: str, db: DbSession) -> dict[str, Any]:
    phone = _phone(phone)
    simulator = get_simulator()
    outbound = [e for e in simulator.chat(phone) if e["direction"] == "out"]
    if not outbound:
        raise HTTPException(409, "No hay mensajes enviados a este número")
    last = outbound[-1]
    # The open chat marks everything as read at once, and a read message can't fail any more:
    # take it back to "sent", as if the tenant's phone had never received it.
    message = db.scalar(select(Message).where(Message.provider_message_id == last["id"]))
    if (
        message is not None
        and message.channel == MessageChannel.WHATSAPP
        and message.status in {MessageStatus.DELIVERED, MessageStatus.READ}
    ):
        message.status = MessageStatus.SENT
        db.flush()
    update = StatusUpdate(last["id"], "failed", utc_now(), *UNDELIVERABLE)
    handle_webhook_payload(db, _status_payload(update, phone))
    simulator.set_status(phone, last["id"], "failed")
    db.commit()
    return {"provider_message_id": last["id"]}


@router.delete("/api/chats/{phone}")
def clear_chat(phone: str) -> dict[str, bool]:
    get_simulator().clear(_phone(phone))
    return {"cleared": True}


# -- the owner's side, until the app has its screens -------------------------------------------


class ChannelIn(BaseModel):
    channel: NoticeChannel


def _lease(db: DbSession, lease_id: uuid.UUID, *, ended: bool = False) -> Lease:
    lease = db.get(Lease, lease_id)
    if lease is None or not (lease.is_active or ended):
        raise HTTPException(404, "No hay un contrato activo con ese id")
    return lease


def _property(db: DbSession, property_id: uuid.UUID) -> Building:
    building = db.get(Building, property_id)
    if building is None:
        raise HTTPException(404, "No existe esa propiedad")
    return building


def _as_owner(db: DbSession, org_id: uuid.UUID) -> AuthContext:
    owner = db.scalar(select(User).where(User.organization_id == org_id).limit(1))
    if owner is None:
        raise HTTPException(409, "Esa organización no tiene propietario")
    return AuthContext(owner, "bearer", AuthMethod.PASSWORD, utc_now())


def _owner_id(db: DbSession, org_id: uuid.UUID) -> uuid.UUID:
    return _as_owner(db, org_id).user.id


@router.get("/api/leases/{lease_id}/whatsapp-link")
def whatsapp_link(lease_id: uuid.UUID, db: DbSession, response: Response) -> WhatsAppLinkOut:
    owner = _as_owner(db, _lease(db, lease_id).organization_id)
    return lease_routes.get_whatsapp_link(lease_id, owner, db, response)


@router.post("/api/leases/{lease_id}/payments")
def record_payment(
    lease_id: uuid.UUID,
    data: lease_money.PaymentIn,
    db: DbSession,
    response: Response,
    idempotency_key: Annotated[uuid.UUID, Header()],
) -> lease_money.PaymentRecordedOut:
    owner = _as_owner(db, _lease(db, lease_id, ended=True).organization_id)
    return lease_money.record_payment(lease_id, data, owner, db, response, idempotency_key)


@router.post("/api/payments/{payment_id}/void")
def void_payment(
    payment_id: uuid.UUID, data: payment_routes.VoidIn, db: DbSession
) -> payment_routes.PaymentVoidedOut:
    payment = db.get(Payment, payment_id)
    if payment is None:
        raise HTTPException(404, "No existe ese pago")
    owner = _as_owner(db, payment.organization_id)
    return payment_routes.void_payment(payment_id, data, owner, db)


@router.post("/api/leases/{lease_id}/adjustments")
def adjust_balance(
    lease_id: uuid.UUID,
    data: lease_money.AdjustmentIn,
    db: DbSession,
    response: Response,
    idempotency_key: Annotated[uuid.UUID, Header()],
) -> lease_money.AdjustmentOut:
    owner = _as_owner(db, _lease(db, lease_id, ended=True).organization_id)
    return lease_money.adjust_balance(lease_id, data, owner, db, response, idempotency_key)


@router.get("/api/leases/{lease_id}/unlink")
def preview_unlink(
    lease_id: uuid.UUID, moved_out_on: dt.date, db: DbSession, response: Response
) -> lease_money.UnlinkPreviewOut:
    owner = _as_owner(db, _lease(db, lease_id).organization_id)
    return lease_money.preview_unlink(lease_id, moved_out_on, owner, db, response)


@router.post("/api/leases/{lease_id}/unlink")
def unlink_tenant(
    lease_id: uuid.UUID, data: lease_money.UnlinkIn, db: DbSession
) -> lease_money.UnlinkedOut:
    owner = _as_owner(db, _lease(db, lease_id).organization_id)
    return lease_money.unlink_tenant(lease_id, data, owner, db)


@router.get("/api/organizations")
def organizations(db: DbSession, response: Response) -> list[dict[str, Any]]:
    """Every organization with its properties and this month's totals."""
    found = []
    for org in db.scalars(select(Organization).order_by(Organization.name)).all():
        if db.scalar(select(User.id).where(User.organization_id == org.id).limit(1)) is None:
            continue
        owner = _as_owner(db, org.id)
        found.append(
            {
                "org_id": str(org.id),
                "org": org.name,
                "properties": property_routes.list_properties(owner, db, response, True),
                "month": collection_routes.get_collections(owner, db, response),
            }
        )
    return found


@router.post("/api/organizations/{org_id}/properties")
def create_property(
    org_id: uuid.UUID, data: PropertyIn, db: DbSession
) -> property_routes.PropertyDetailOut:
    return property_routes.create_property(data, _as_owner(db, org_id), db)


@router.get("/api/organizations/{org_id}/report.pdf")
def report(
    org_id: uuid.UUID,
    db: DbSession,
    month: collection_routes.Month = None,
    property_id: uuid.UUID | None = None,
) -> Response:
    return collection_routes.download_report(_as_owner(db, org_id), db, month, property_id)


@router.get("/api/properties/{property_id}")
def get_property(property_id: uuid.UUID, db: DbSession, response: Response) -> dict[str, Any]:
    owner = _as_owner(db, _property(db, property_id).organization_id)
    detail = property_routes.get_property(property_id, owner, db, response)
    return {
        "org_id": str(owner.org_id),
        "property": detail,
        "payments": {
            str(f.lease_id): _payments(db, _lease(db, f.lease_id, ended=True))
            for f in detail.former_tenants
        },
    }


@router.post("/api/properties/{property_id}/tenants")
def add_tenant(property_id: uuid.UUID, data: PropertyTenantIn, db: DbSession) -> LeaseWriteOut:
    owner = _as_owner(db, _property(db, property_id).organization_id)
    return property_routes.add_tenant(property_id, data, owner, db)


@router.post("/api/properties/{property_id}/{action}")
def change_property(
    property_id: uuid.UUID, action: Literal["archive", "restore", "delete"], db: DbSession
) -> dict[str, str]:
    owner = _as_owner(db, _property(db, property_id).organization_id)
    work = {
        "archive": property_routes.archive_property,
        "restore": property_routes.restore_property,
        "delete": property_routes.delete_property,
    }[action]
    work(property_id, owner, db)
    return {"done": action}


@router.post("/api/leases/{lease_id}/promises")
def agree_date(
    lease_id: uuid.UUID, data: lease_money.PromiseIn, db: DbSession
) -> lease_money.PromiseCreatedOut:
    owner = _as_owner(db, _lease(db, lease_id).organization_id)
    return lease_money.agree_payment_date(lease_id, data, owner, db)


@router.put("/api/organizations/{org_id}/channel", dependencies=AUTOMATION_ONLY)
def set_channel(org_id: uuid.UUID, data: ChannelIn, db: DbSession) -> dict[str, str]:
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "No existe esa organización")
    org.notice_channel = data.channel
    db.commit()
    return {"channel": org.notice_channel.value}


@router.post("/api/leases/{lease_id}/reminder")
def remind(lease_id: uuid.UUID, db: DbSession) -> dict[str, str]:
    lease = _lease(db, lease_id)
    org = db.get(Organization, lease.organization_id)
    assert org is not None
    try:
        message = reminders.send_reminder_now(db, lease, org, _owner_id(db, org.id))
    except reminders.NothingToRemindError:
        raise HTTPException(409, "Este inquilino no debe nada ahora mismo.") from None
    except reminders.ReminderBlockedError as blocked:
        db.rollback()
        raise HTTPException(409, blocked.message()) from None
    db.commit()
    return {"status": message.status.value}


@router.post("/api/notices/{message_id}/sent")
def notice_sent(message_id: uuid.UUID, db: DbSession) -> dict[str, str]:
    message = db.get(Message, message_id)
    if message is None or message.status != MessageStatus.READY or message.lease_id is None:
        raise HTTPException(409, "Ese aviso ya no está en la lista")
    to = messaging.recipient_for_lease(db, _lease(db, message.lease_id))
    messaging.mark_notice_sent(db, message, to, _owner_id(db, message.organization_id))
    db.commit()
    return {"status": message.status.value}


@router.get("/api/leases/{lease_id}/portal", dependencies=PORTAL_ONLY)
def portal_link(lease_id: uuid.UUID, db: DbSession) -> dict[str, str]:
    url = portal.url_for(portal.ensure_link(db, _lease(db, lease_id)))
    db.commit()
    return {"url": url, "qr_png": portal.qr_png_data_uri(url)}
