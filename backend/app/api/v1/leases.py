"""Contracts: create (consent + late fee question + deposit warning), detail screen (ficha),
timeline, and the owner's actions on one lease (cash payment, reminder now, the tenant's portal
link, a receipt the tenant sent to the owner, and stopping the notices)."""

import datetime as dt
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Form, Query, Response, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import select, tuple_
from sqlalchemy.exc import IntegrityError

from app.api.deps import (
    AUTOMATION_ONLY,
    PORTAL_ONLY,
    CurrentAuth,
    DbSession,
    decode_cursor,
    encode_cursor,
    get_owned,
)
from app.api.errors import COMMON_RESPONSES, ErrorResponse, api_error, conflict
from app.api.v1.attachments import file_rejected
from app.api.v1.properties import phone_warnings
from app.core.timezone import local_today, utc_now
from app.domain.deposit import deposit_warning
from app.domain.formatting import format_day_month
from app.domain.media import MAX_RECEIPT_BYTES
from app.models import (
    Building,
    ConsentRecord,
    InboxItem,
    Lease,
    Message,
    Organization,
    PortalLink,
    RuleSet,
    Tenant,
    TimelineEvent,
    Unit,
)
from app.models.enums import ActorType, ConsentMethod, InboxItemStatus
from app.schemas.common import ApiWarning, PositiveMoney
from app.schemas.notices import (
    NoticeOut,
    PortalLinkOut,
    UploadedReceiptOut,
    WhatsAppLinkOut,
)
from app.schemas.properties import (
    DEFAULT_CONSENT_EVIDENCE,
    BalanceOut,
    BuildingOut,
    ConsentOut,
    InboxItemOut,
    LeaseCreate,
    LeaseDetail,
    LeaseEnd,
    LeaseOut,
    LeaseSummary,
    LeaseUpdate,
    LeaseWriteOut,
    PeriodBalanceOut,
    PromiseOut,
    PunctualityMonth,
    PunctualityOut,
    StatusOut,
    TenantOut,
    TimelineEventOut,
    TimelinePage,
    UnitOut,
)
from app.services import owner_receipts, portal, tenant_actions
from app.services import reminders as reminder_service
from app.services.attachments import FileNotAcceptedError
from app.services.contact_link import ContactPhoneMissingError, contact_link
from app.services.lease_state import load_lease_state, load_lease_states, on_time_percent
from app.services.messaging import recipient_for_lease, send_welcome, stop_lease_notices
from app.services.notices import find_notice, visible_items
from app.services.timeline import record_event

router = APIRouter(prefix="/leases", tags=["leases"], responses=COMMON_RESPONSES)
CONFLICT = {409: {"model": ErrorResponse}}
TIMELINE_PAGE_SIZE = 30


def _deposit_warnings(lease: Lease) -> list[ApiWarning]:
    warning = deposit_warning(lease.deposit_amount, lease.rent_amount)
    if warning is None:
        return []
    return [
        ApiWarning(code="deposit_above_legal_max", message=warning.message, field="deposit_amount")
    ]


def _check_rule_set(db: DbSession, rule_set_id: uuid.UUID | None, org_id: uuid.UUID) -> None:
    if rule_set_id is not None:
        get_owned(db, RuleSet, rule_set_id, org_id)


@router.get("", response_model=list[LeaseSummary], operation_id="listLeases")
def list_leases(
    auth: CurrentAuth,
    db: DbSession,
    active: bool | None = None,
    building_id: uuid.UUID | None = None,
    unit_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
) -> list[LeaseSummary]:
    stmt = (
        select(Lease, Tenant, Unit, Building)
        .join(Tenant, Tenant.id == Lease.tenant_id)
        .join(Unit, Unit.id == Lease.unit_id)
        .outerjoin(Building, Building.id == Unit.building_id)
        .where(Lease.organization_id == auth.org_id)
    )
    if active is not None:
        stmt = stmt.where(Lease.is_active == active)
    if building_id is not None:
        stmt = stmt.where(Unit.building_id == building_id)
    if unit_id is not None:
        stmt = stmt.where(Lease.unit_id == unit_id)
    if tenant_id is not None:
        stmt = stmt.where(Lease.tenant_id == tenant_id)
    rows = db.execute(stmt.order_by(Lease.start_date.desc(), Lease.id)).all()
    org = db.get(Organization, auth.org_id)
    assert org is not None
    current = [lease for lease, *_ in rows if lease.is_active]
    states = load_lease_states(db, org.id, current, local_today(org.timezone), org.timezone)
    return [
        LeaseSummary(
            **LeaseOut.model_validate(lease).model_dump(),
            status=StatusOut.of(states[lease.id].visible) if lease.id in states else None,
            tenant_name=tenant.full_name,
            tenant_phone=tenant.phone,
            unit_code=unit.code,
            building_id=unit.building_id,
            building_name=building.name if building else None,
        )
        for lease, tenant, unit, building in rows
    ]


@router.post(
    "",
    response_model=LeaseWriteOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createLease",
    responses=CONFLICT,
)
def create_lease(data: LeaseCreate, auth: CurrentAuth, db: DbSession) -> LeaseWriteOut:
    unit = get_owned(db, Unit, data.unit_id, auth.org_id)
    _check_rule_set(db, data.rule_set_id, auth.org_id)
    if db.scalar(select(Lease.id).where(Lease.unit_id == unit.id, Lease.is_active)):
        raise conflict("unit_occupied", "Este apartamento ya tiene un contrato activo.")
    warnings: list[ApiWarning] = []
    if data.tenant_id is not None:
        tenant = get_owned(db, Tenant, data.tenant_id, auth.org_id)
    else:
        assert data.tenant is not None
        tenant = db.scalar(
            select(Tenant).where(
                Tenant.organization_id == auth.org_id, Tenant.phone == data.tenant.phone
            )
        )
        if tenant is None:
            tenant = Tenant(organization_id=auth.org_id, **data.tenant.model_dump())
            db.add(tenant)
            db.flush()
            record_event(
                db, auth.org_id, "tenant.created", user_id=auth.user.id, tenant_id=tenant.id
            )
        warnings += phone_warnings(tenant.phone, "tenant.phone")

    lease = Lease(
        organization_id=auth.org_id,
        unit_id=unit.id,
        tenant_id=tenant.id,
        rule_set_id=data.rule_set_id,
        rent_amount=data.rent_amount,
        due_day=data.due_day,
        deposit_amount=data.deposit_amount,
        late_fee_agreed=data.late_fee_agreed,
        start_date=data.start_date,
        end_date=data.end_date,
        is_active=True,
    )
    db.add(lease)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise conflict("unit_occupied", "Este apartamento ya tiene un contrato activo.") from None
    now = utc_now()
    db.add(
        ConsentRecord(
            organization_id=auth.org_id,
            lease_id=lease.id,
            tenant_id=tenant.id,
            method=ConsentMethod.CONTRACT_CLAUSE,
            evidence=data.consent_evidence or DEFAULT_CONSENT_EVIDENCE,
            granted_at=now,
        )
    )
    db.flush()
    record_event(
        db,
        auth.org_id,
        "lease.created",
        lease=lease,
        user_id=auth.user.id,
        rent=lease.rent_amount,
        due_day=lease.due_day,
        deposit=lease.deposit_amount,
        late_fee_agreed=lease.late_fee_agreed,
    )
    record_event(
        db,
        auth.org_id,
        "consent.granted",
        lease=lease,
        user_id=auth.user.id,
        method=ConsentMethod.CONTRACT_CLAUSE.value,
    )
    # Queued with the lease; the job is enqueued once this commit succeeds.
    send_welcome(db, lease, auth.user.id)
    db.commit()
    return LeaseWriteOut(
        lease=LeaseOut.model_validate(lease), warnings=warnings + _deposit_warnings(lease)
    )


def _timeline_page(
    db: DbSession, lease: Lease, cursor: str | None, limit: int = TIMELINE_PAGE_SIZE
) -> TimelinePage:
    stmt = select(TimelineEvent).where(
        TimelineEvent.organization_id == lease.organization_id,
        TimelineEvent.lease_id == lease.id,
    )
    if cursor:
        at, event_id = decode_cursor(cursor, 2)
        try:
            key = (dt.datetime.fromisoformat(at), uuid.UUID(event_id))
        except ValueError:
            raise api_error(422, "invalid_cursor", "Cursor inválido.") from None
        stmt = stmt.where(tuple_(TimelineEvent.occurred_at, TimelineEvent.id) < key)
    rows = db.scalars(
        stmt.order_by(TimelineEvent.occurred_at.desc(), TimelineEvent.id.desc()).limit(limit + 1)
    ).all()
    items = rows[:limit]
    next_cursor = encode_cursor(items[-1].occurred_at, items[-1].id) if len(rows) > limit else None
    return TimelinePage(
        items=[TimelineEventOut.model_validate(e) for e in items], next_cursor=next_cursor
    )


@router.get("/{lease_id}", response_model=LeaseDetail, operation_id="getLease")
def get_lease(lease_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> LeaseDetail:
    lease = get_owned(db, Lease, lease_id, auth.org_id)
    org = db.get(Organization, auth.org_id)
    assert org is not None
    tenant = db.get(Tenant, lease.tenant_id)
    unit = db.get(Unit, lease.unit_id)
    assert tenant is not None and unit is not None
    building = db.get(Building, unit.building_id) if unit.building_id else None
    state = load_lease_state(db, lease, local_today(org.timezone), org.timezone)
    months = state.punctuality()
    pending = db.scalar(
        select(InboxItem)
        .outerjoin(Message, Message.id == InboxItem.message_id)
        .where(
            InboxItem.lease_id == lease.id,
            InboxItem.status == InboxItemStatus.OPEN,
            visible_items(utc_now()),
        )
        .order_by(InboxItem.priority, InboxItem.created_at)
        .limit(1)
    )
    consent = db.scalar(
        select(ConsentRecord)
        .where(ConsentRecord.lease_id == lease.id)
        .order_by(ConsentRecord.revoked_at.is_(None).desc(), ConsentRecord.granted_at.desc())
        .limit(1)
    )
    return LeaseDetail(
        lease=LeaseOut.model_validate(lease),
        tenant=TenantOut.model_validate(tenant),
        unit=UnitOut(
            id=unit.id,
            building_id=unit.building_id,
            code=unit.code,
            address=unit.address,
            active_lease_id=lease.id if lease.is_active else None,
        ),
        building=BuildingOut(id=building.id, name=building.name, address=building.address)
        if building
        else None,
        status=StatusOut.of(state.visible),
        balance=BalanceOut(
            total=state.balance.total,
            credit_in_favour=state.balance.credit_in_favour,
            by_period=[
                PeriodBalanceOut(
                    period=p.period, charged=p.charged, paid=p.paid, outstanding=p.outstanding
                )
                for p in state.balance.by_period
            ],
        ),
        punctuality=PunctualityOut(
            months=[PunctualityMonth(period=m.period, result=m.result.value) for m in months],
            on_time_percent=on_time_percent(months),
        ),
        pending_action=InboxItemOut.model_validate(pending) if pending else None,
        consent=ConsentOut.model_validate(consent) if consent else None,
        active_promise=PromiseOut.model_validate(state.active_promise)
        if state.active_promise
        else None,
        next_due_on=state.next_due_on(),
        timeline=_timeline_page(db, lease, None),
    )


@router.get("/{lease_id}/timeline", response_model=TimelinePage, operation_id="getLeaseTimeline")
def get_lease_timeline(
    lease_id: uuid.UUID,
    auth: CurrentAuth,
    db: DbSession,
    cursor: str | None = None,
    limit: int = Query(default=TIMELINE_PAGE_SIZE, ge=1, le=100),
) -> TimelinePage:
    lease = get_owned(db, Lease, lease_id, auth.org_id)
    return _timeline_page(db, lease, cursor, limit)


@router.patch("/{lease_id}", response_model=LeaseWriteOut, operation_id="updateLease")
def update_lease(
    lease_id: uuid.UUID, data: LeaseUpdate, auth: CurrentAuth, db: DbSession
) -> LeaseWriteOut:
    lease = get_owned(db, Lease, lease_id, auth.org_id)
    changes = data.model_dump(exclude_unset=True)
    if "rule_set_id" in changes:
        _check_rule_set(db, changes["rule_set_id"], auth.org_id)
    before: dict[str, object] = {}
    for field, value in changes.items():
        if value is None and field not in {"end_date", "rule_set_id"}:
            continue
        before[field] = getattr(lease, field)
        setattr(lease, field, value)
    if lease.end_date is not None and lease.end_date < lease.start_date:
        raise api_error(422, "invalid_end_date", "La fecha de fin no puede ser antes del inicio.")
    db.flush()
    record_event(
        db,
        auth.org_id,
        "lease.updated",
        lease=lease,
        user_id=auth.user.id,
        changes={f: {"from": before[f], "to": getattr(lease, f)} for f in before},
    )
    db.commit()
    return LeaseWriteOut(lease=LeaseOut.model_validate(lease), warnings=_deposit_warnings(lease))


@router.post(
    "/{lease_id}/end", response_model=LeaseOut, operation_id="endLease", responses=CONFLICT
)
def end_lease(lease_id: uuid.UUID, data: LeaseEnd, auth: CurrentAuth, db: DbSession) -> LeaseOut:
    lease = get_owned(db, Lease, lease_id, auth.org_id)
    if not lease.is_active:
        raise conflict("lease_inactive", "Este contrato ya terminó.")
    if data.end_date < lease.start_date:
        raise api_error(422, "invalid_end_date", "La fecha de fin no puede ser antes del inicio.")
    lease.is_active = False
    lease.end_date = data.end_date
    db.flush()
    stop_lease_notices(db, lease, "lease_ended")
    portal.revoke(db, lease, "lease_ended", ActorType.OWNER, auth.user.id)
    record_event(
        db, auth.org_id, "lease.ended", lease=lease, user_id=auth.user.id, end_date=data.end_date
    )
    db.commit()
    return LeaseOut.model_validate(lease)


class ReminderOut(BaseModel):
    """``notice``: in assisted mode nothing was sent yet; the owner sends this one."""

    message_id: uuid.UUID
    status: str
    body: str
    notice: NoticeOut | None = None


class ReminderBlockedDetail(BaseModel):
    code: str
    message: str
    reasons: list[str]
    next_contact_time: dt.datetime | None


class ReminderBlockedResponse(BaseModel):
    detail: ReminderBlockedDetail


@router.post(
    "/{lease_id}/reminders",
    response_model=ReminderOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="sendReminderNow",
    responses={409: {"model": ReminderBlockedResponse}},
)
def send_reminder(
    lease_id: uuid.UUID, auth: CurrentAuth, db: DbSession, response: Response
) -> ReminderOut:
    lease = get_owned(db, Lease, lease_id, auth.org_id, for_update=True)
    if not lease.is_active:
        raise conflict("lease_inactive", "Este contrato ya terminó.")
    org = db.get(Organization, auth.org_id)
    assert org is not None
    try:
        message = reminder_service.send_reminder_now(db, lease, org, auth.user.id)
    except reminder_service.NothingToRemindError:
        raise conflict("nothing_to_remind", "Este inquilino no debe nada ahora mismo.") from None
    except reminder_service.ReminderBlockedError as blocked:
        db.rollback()
        raise conflict(
            "reminder_blocked",
            blocked.message(),
            reasons=[r.value for r in blocked.reasons],
            next_contact_time=blocked.next_contact_time.isoformat()
            if blocked.next_contact_time
            else None,
        ) from None
    view = find_notice(db, message)
    db.commit()
    response.headers["Cache-Control"] = "no-store"  # the text carries the owner's accounts
    return ReminderOut(
        message_id=message.id,
        status=message.status.value,
        body=message.body,
        notice=NoticeOut.of(view) if view else None,
    )


# -- WhatsApp y QR -----------------------------------------------------------------------------


@router.get(
    "/{lease_id}/whatsapp-link",
    response_model=WhatsAppLinkOut,
    operation_id="getWhatsAppLink",
    responses={409: {"model": ErrorResponse}},
)
def get_whatsapp_link(
    lease_id: uuid.UUID, auth: CurrentAuth, db: DbSession, response: Response
) -> WhatsAppLinkOut:
    """A chat with the owner's WhatsApp and a greeting ready to send, as a link and as a QR."""
    lease = get_owned(db, Lease, lease_id, auth.org_id)
    if not lease.is_active:
        raise conflict("lease_inactive", "Este contrato ya terminó.")
    try:
        link = contact_link(db, lease)
    except ContactPhoneMissingError:
        raise conflict(
            "contact_phone_missing", "Registra tu WhatsApp en Ajustes para crear el enlace."
        ) from None
    response.headers["Cache-Control"] = "no-store"
    return WhatsAppLinkOut(url=link.url, text=link.text, qr_png=link.qr_png)


# -- the tenant's portal link (off in v1) ------------------------------------------------------


def _active_lease(db: DbSession, lease_id: uuid.UUID, org_id: uuid.UUID) -> Lease:
    lease = get_owned(db, Lease, lease_id, org_id, for_update=True)
    if not lease.is_active:
        raise conflict("lease_inactive", "Este contrato ya terminó.")
    return lease


def _portal_link_out(link: PortalLink, response: Response) -> PortalLinkOut:
    response.headers["Cache-Control"] = "no-store"
    url = portal.url_for(link)
    return PortalLinkOut(
        url=url,
        qr_png=portal.qr_png_data_uri(url),
        created_at=link.created_at,
        last_opened_at=link.last_opened_at,
    )


@router.get(
    "/{lease_id}/portal-link",
    response_model=PortalLinkOut,
    operation_id="getPortalLink",
    include_in_schema=False,
    dependencies=PORTAL_ONLY,
    responses=CONFLICT,
)
def get_portal_link(
    lease_id: uuid.UUID, auth: CurrentAuth, db: DbSession, response: Response
) -> PortalLinkOut:
    """The working link and its QR; made now if the lease has none."""
    lease = _active_lease(db, lease_id, auth.org_id)
    link = portal.ensure_link(db, lease, ActorType.OWNER, auth.user.id)
    db.commit()
    return _portal_link_out(link, response)


@router.post(
    "/{lease_id}/portal-link/regenerate",
    response_model=PortalLinkOut,
    operation_id="regeneratePortalLink",
    include_in_schema=False,
    dependencies=PORTAL_ONLY,
    responses=CONFLICT,
)
def regenerate_portal_link(
    lease_id: uuid.UUID, auth: CurrentAuth, db: DbSession, response: Response
) -> PortalLinkOut:
    """A new link; the previous one stops working right away."""
    lease = _active_lease(db, lease_id, auth.org_id)
    link = portal.regenerate(db, lease, "regenerated_by_owner", ActorType.OWNER, auth.user.id)
    db.commit()
    return _portal_link_out(link, response)


@router.post(
    "/{lease_id}/portal-link/revoke",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="revokePortalLink",
    include_in_schema=False,
    dependencies=PORTAL_ONLY,
)
def revoke_portal_link(lease_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> Response:
    """Stop the link without replacing it. The next notice that needs one makes a new one."""
    lease = get_owned(db, Lease, lease_id, auth.org_id, for_update=True)
    portal.revoke(db, lease, "revoked_by_owner", ActorType.OWNER, auth.user.id)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# -- the tenant answered the owner directly ----------------------------------------------------


@router.post(
    "/{lease_id}/receipts",
    response_model=UploadedReceiptOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="uploadReceipt",
    include_in_schema=False,
    dependencies=AUTOMATION_ONLY,
    responses={413: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
def upload_receipt(
    lease_id: uuid.UUID,
    file: UploadFile,
    amount: Annotated[PositiveMoney, Form()],
    paid_on: Annotated[dt.date, Form()],
    auth: CurrentAuth,
    db: DbSession,
) -> UploadedReceiptOut:
    """A receipt the tenant sent to the owner's own WhatsApp. Reported, never confirmed here."""
    lease = get_owned(db, Lease, lease_id, auth.org_id, for_update=True)
    org = db.get(Organization, auth.org_id)
    assert org is not None
    if paid_on > local_today(org.timezone):
        raise api_error(422, "future_date", "La fecha del pago no puede ser en el futuro.")
    content = file.file.read(MAX_RECEIPT_BYTES + 1)
    try:
        payment = owner_receipts.upload(
            db,
            lease,
            content=content,
            declared_mime=file.content_type,
            amount=amount,
            paid_on=paid_on,
            user_id=auth.user.id,
        )
    except FileNotAcceptedError as rejected:
        raise file_rejected(rejected.reason) from None
    db.commit()
    return UploadedReceiptOut(
        payment_id=payment.id,
        status=payment.status,
        amount=payment.amount,
        paid_on=payment.paid_on,
    )


@router.post(
    "/{lease_id}/opt-out",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="recordOptOut",
)
def record_opt_out(lease_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> Response:
    """The tenant asked the owner to stop the notices. They stop at once."""
    lease = get_owned(db, Lease, lease_id, auth.org_id, for_update=True)
    tenant_actions.opt_out(
        db,
        recipient_for_lease(db, lease),
        by="owner",
        actor=ActorType.OWNER,
        user_id=auth.user.id,
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class OptInIn(BaseModel):
    """ "Me pidió volver a recibirlos": the owner says when the tenant asked for it."""

    confirmed: Literal[True]
    asked_on: dt.date
    note: str | None = Field(default=None, max_length=500)


@router.post(
    "/{lease_id}/opt-in",
    response_model=ConsentOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="recordOptIn",
    responses={409: {"model": ErrorResponse}},
)
def record_opt_in(
    lease_id: uuid.UUID, data: OptInIn, auth: CurrentAuth, db: DbSession
) -> ConsentOut:
    """The way back after an opt-out, only because the tenant asked for it (rule 6)."""
    lease = get_owned(db, Lease, lease_id, auth.org_id, for_update=True)
    if not lease.is_active:
        raise conflict("lease_inactive", "Este contrato ya terminó.")
    to = recipient_for_lease(db, lease)
    try:
        consent = tenant_actions.record_opt_in(
            db,
            to,
            asked_on=data.asked_on,
            note=(data.note or "").strip() or None,
            user_id=auth.user.id,
        )
    except tenant_actions.NotOptedOutError:
        raise conflict("not_opted_out", f"{to.full_name} no ha pedido dejar los avisos.") from None
    except tenant_actions.AskedOnError as wrong:
        raise api_error(
            422,
            "invalid_date",
            f"La fecha debe estar entre el {format_day_month(wrong.stopped_on)}, "
            "cuando pidió no recibirlos, y hoy.",
        ) from None
    db.commit()
    return ConsentOut.model_validate(consent)
