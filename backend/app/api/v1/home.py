"""Inicio: collected vs expected this month, counts by state, what to do today and the tenant list
ordered by urgency. Summary numbers cover the whole organization; filters apply to the list."""

import datetime as dt
import uuid
from decimal import Decimal

from fastapi import APIRouter, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import AUTOMATION_ONLY, CurrentAuth, DbSession, get_owned
from app.api.errors import COMMON_RESPONSES, ErrorResponse, api_error, conflict
from app.core.timezone import local_today, utc_now
from app.domain.ledger import ZERO
from app.domain.periods import period_of
from app.domain.visible_status import VACANT, HomeRow, VisibleState, sort_by_urgency
from app.models import Building, InboxItem, Lease, Message, Organization, Tenant, Unit
from app.models.enums import ActorType, InboxItemStatus, InboxItemType
from app.schemas.common import ApiModel
from app.schemas.notices import NoticeOut
from app.schemas.properties import InboxItemOut, StatusOut
from app.services.lease_state import load_lease_states
from app.services.messaging import apartment_label, cancel_notice
from app.services.notices import list_notices
from app.services.timeline import record_event
from app.services.today import things_to_do

router = APIRouter(tags=["home"], responses=COMMON_RESPONSES)


class StateCounts(BaseModel):
    overdue: int = 0
    pending: int = 0
    up_to_date: int = 0
    vacant: int = 0


class HomeRowOut(BaseModel):
    unit_id: uuid.UUID
    unit_code: str
    building_id: uuid.UUID | None
    building_name: str | None
    lease_id: uuid.UUID | None
    tenant_id: uuid.UUID | None
    tenant_name: str | None
    tenant_phone: str | None
    rent_amount: Decimal | None
    status: StatusOut
    next_due_on: dt.date | None


class TodayItemOut(ApiModel):
    lease_id: uuid.UUID
    tenant_name: str
    apartment: str
    summary: str
    date: dt.date
    amount_due: Decimal


class TodayOut(ApiModel):
    """What to do today: it replaces the old list of pending items."""

    total: int
    # Notices ready to send, the same as GET /v1/notices.
    notices: list[NoticeOut]
    # Agreed dates that are today, with something still owed.
    agreed_dates: list[TodayItemOut]
    # Contracts that end in 30 days or less, or ended and are still active.
    leases_ending: list[TodayItemOut]
    # Still unpaid after the rules' escalation days.
    long_overdue: list[TodayItemOut]


class HomeOut(BaseModel):
    period: str
    expected: Decimal
    collected: Decimal
    counts: StateCounts
    today: TodayOut
    rows: list[HomeRowOut]


@router.get("/home", response_model=HomeOut, operation_id="getHome")
def get_home(
    auth: CurrentAuth,
    db: DbSession,
    response: Response,
    state: VisibleState | None = None,
    building_id: uuid.UUID | None = None,
    q: str | None = None,
) -> HomeOut:
    org = db.get(Organization, auth.org_id)
    assert org is not None
    today = local_today(org.timezone)
    period = period_of(today)

    units = db.execute(
        select(Unit, Building)
        .outerjoin(Building, Building.id == Unit.building_id)
        .where(Unit.organization_id == org.id)
    ).all()
    active = db.execute(
        select(Lease, Tenant)
        .join(Tenant, Tenant.id == Lease.tenant_id)
        .where(Lease.organization_id == org.id, Lease.is_active)
    ).all()
    lease_by_unit = {lease.unit_id: (lease, tenant) for lease, tenant in active}
    states = load_lease_states(db, org.id, [lease for lease, _ in active], today, org.timezone)

    expected = collected = ZERO
    counts = StateCounts()
    rows: list[HomeRow[HomeRowOut]] = []
    current: list[tuple[Lease, str, str]] = []
    for unit, building in units:
        lease, tenant = lease_by_unit.get(unit.id, (None, None))
        lease_state = states.get(lease.id) if lease else None
        visible = lease_state.visible if lease_state else VACANT
        if lease_state:
            exp, col = lease_state.expected_and_collected(period)
            expected += exp
            collected += col
        setattr(counts, visible.state.value, getattr(counts, visible.state.value) + 1)
        if lease and tenant:
            current.append((lease, tenant.full_name, apartment_label(unit, building)))
        item = HomeRowOut(
            unit_id=unit.id,
            unit_code=unit.code,
            building_id=unit.building_id,
            building_name=building.name if building else None,
            lease_id=lease.id if lease else None,
            tenant_id=tenant.id if tenant else None,
            tenant_name=tenant.full_name if tenant else None,
            tenant_phone=tenant.phone if tenant else None,
            rent_amount=lease.rent_amount if lease else None,
            status=StatusOut.of(visible),
            next_due_on=lease_state.next_due_on() if lease_state else None,
        )
        rows.append(HomeRow(visible, item, tiebreak=f"{item.tenant_name or ''}|{unit.code}"))

    def keep(row: HomeRowOut) -> bool:
        if state is not None and row.status.state != state:
            return False
        if building_id is not None and row.building_id != building_id:
            return False
        if q and q.strip():
            needle = q.strip().lower()
            haystack = " ".join(
                filter(None, [row.tenant_name, row.tenant_phone, row.unit_code, row.building_name])
            ).lower()
            return needle in haystack
        return True

    notices = [NoticeOut.of(view) for view in list_notices(db, org.id)]
    todo = things_to_do(current, states, today)
    response.headers["Cache-Control"] = "no-store"  # tenants, balances and account numbers
    return HomeOut(
        period=period,
        expected=expected,
        collected=collected,
        counts=counts,
        today=TodayOut(
            total=len(notices)
            + len(todo.agreed_dates)
            + len(todo.leases_ending)
            + len(todo.long_overdue),
            notices=notices,
            agreed_dates=[TodayItemOut.model_validate(i) for i in todo.agreed_dates],
            leases_ending=[TodayItemOut.model_validate(i) for i in todo.leases_ending],
            long_overdue=[TodayItemOut.model_validate(i) for i in todo.long_overdue],
        ),
        rows=[r.item for r in sort_by_urgency(rows) if keep(r.item)],
    )


class InboxResolveIn(BaseModel):
    status: InboxItemStatus
    note: str | None = Field(default=None, max_length=500)


@router.post(
    "/inbox/{inbox_item_id}/resolve",
    response_model=InboxItemOut,
    operation_id="resolveInboxItem",
    include_in_schema=False,
    dependencies=AUTOMATION_ONLY,
    responses={409: {"model": ErrorResponse}},
)
def resolve_inbox_item(
    inbox_item_id: uuid.UUID, data: InboxResolveIn, auth: CurrentAuth, db: DbSession
) -> InboxItemOut:
    if data.status == InboxItemStatus.OPEN:
        raise api_error(422, "invalid_status", "Elige resuelto o descartado.")
    item = get_owned(db, InboxItem, inbox_item_id, auth.org_id, for_update=True)
    if item.status != InboxItemStatus.OPEN:
        raise conflict("inbox_item_closed", "Este pendiente ya estaba cerrado.")
    lease = db.get(Lease, item.lease_id) if item.lease_id else None
    if item.type == InboxItemType.NOTICE_READY:
        # "Quitar de la lista". Saying it was sent is another action, with its own evidence.
        if data.status != InboxItemStatus.DISMISSED:
            raise conflict(
                "use_mark_sent", "Si ya lo enviaste, usa “Marcar como enviado” en el aviso."
            )
        message = db.get(Message, item.message_id)
        assert message is not None
        cancel_notice(
            db,
            message,
            lease,
            "removed_by_owner",
            actor=ActorType.OWNER,
            user_id=auth.user.id,
        )
        db.commit()
        return InboxItemOut.model_validate(item)
    item.status = data.status
    item.resolved_at = utc_now()
    db.flush()
    record_event(
        db,
        auth.org_id,
        "inbox.resolved",
        lease=lease,
        user_id=auth.user.id,
        inbox_item_id=item.id,
        type=item.type.value,
        status=data.status.value,
        note=data.note,
    )
    db.commit()
    return InboxItemOut.model_validate(item)
