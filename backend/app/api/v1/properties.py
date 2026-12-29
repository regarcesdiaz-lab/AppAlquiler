"""Propiedades: properties, their units and tenants, and "Agregar inquilino"."""

import datetime as dt
import uuid
from decimal import Decimal

from fastapi import APIRouter, Response, status
from fastapi.exceptions import HTTPException
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentAuth, DbSession, get_owned
from app.api.errors import COMMON_RESPONSES, ErrorResponse, api_error, conflict
from app.domain.deposit import deposit_warning
from app.domain.formatting import former_debt_text
from app.domain.ledger import ZERO
from app.domain.phones import phone_warning
from app.domain.property_types import TYPE_NAMES, PropertyType, unit_name
from app.domain.visible_status import LABELS, VACANT, VisibleState, most_urgent
from app.models import Building, Lease, Organization, RuleSet, Tenant, Unit
from app.schemas.common import ApiWarning
from app.schemas.properties import (
    LeaseOut,
    LeaseWriteOut,
    NewLeaseIn,
    PropertyIn,
    PropertyRef,
    PropertyTenantIn,
    PropertyUpdate,
    StatusOut,
    TenantIn,
    TenantOut,
    TenantUpdate,
    TenantWriteOut,
    UnitIn,
    UnitOut,
    UnitUpdate,
)
from app.services import leasing, portal
from app.services import properties as property_service
from app.services.collections import MonthCollections, PropertyMonth, load_month
from app.services.properties import FormerDebt, PropertyError
from app.services.timeline import record_event

router = APIRouter(tags=["properties"], responses=COMMON_RESPONSES)
CONFLICT = {409: {"model": ErrorResponse}}


def phone_warnings(phone: str, field: str = "phone") -> list[ApiWarning]:
    warning = phone_warning(phone)
    return [ApiWarning(code=warning.code, message=warning.message, field=field)] if warning else []


def deposit_warnings(lease: Lease) -> list[ApiWarning]:
    warning = deposit_warning(lease.deposit_amount, lease.rent_amount)
    if warning is None:
        return []
    return [
        ApiWarning(code="deposit_above_legal_max", message=warning.message, field="deposit_amount")
    ]


def _organization(db: DbSession, org_id: uuid.UUID) -> Organization:
    org = db.get(Organization, org_id)
    assert org is not None
    return org


def _refused(db: DbSession, error: PropertyError) -> HTTPException:
    db.rollback()
    return conflict(error.code, error.message)


# -- properties --------------------------------------------------------------------------------


class PropertyStateOut(BaseModel):
    """The most urgent of its units: "Vacío" only when all of them are."""

    state: VisibleState
    label: str


class FormerDebtOut(BaseModel):
    """Its own line on the screen: it never changes the state of the property or of a unit."""

    tenants: int
    amount: Decimal
    text: str

    @classmethod
    def of(cls, debt: FormerDebt) -> "FormerDebtOut | None":
        count = len(debt.lease_ids)
        if count == 0:
            return None
        return cls(tenants=count, amount=debt.amount, text=former_debt_text(count, debt.amount))


class PropertyOut(PropertyRef):
    type_name: str
    archived_at: dt.datetime | None
    units_total: int
    units_occupied: int
    status: PropertyStateOut
    # This month's rent: the same numbers as Inicio and Cobros.
    expected: Decimal
    collected: Decimal
    former_debt: FormerDebtOut | None


class PropertyUnitOut(BaseModel):
    unit_id: uuid.UUID
    code: str
    # "Apto 1A", "Casa 5", or the property's name for a single house.
    name: str
    lease_id: uuid.UUID | None
    tenant_id: uuid.UUID | None
    tenant_name: str | None
    tenant_phone: str | None
    rent_amount: Decimal | None
    next_due_on: dt.date | None
    status: StatusOut


class FormerTenantOut(BaseModel):
    lease_id: uuid.UUID
    tenant_id: uuid.UUID
    tenant_name: str
    unit_name: str
    start_date: dt.date
    moved_out_on: dt.date
    owed: Decimal
    credit_in_favour: Decimal


class PropertyDetailOut(PropertyOut):
    units: list[PropertyUnitOut]
    # "Inquilinos anteriores", the last one to leave first.
    former_tenants: list[FormerTenantOut]


def _property_values(
    building: Building, units: list[Unit], month: MonthCollections, summary: PropertyMonth | None
) -> dict:
    tenants = [month.current[u.id] for u in units if u.id in month.current]
    states = [t.state.visible for t in tenants]
    if len(tenants) < len(units):
        states.append(VACANT)
    state = most_urgent(states)
    return {
        **PropertyRef.model_validate(building).model_dump(),
        "type_name": TYPE_NAMES[building.type],
        "archived_at": building.archived_at,
        "units_total": len(units),
        "units_occupied": len(tenants),
        "status": PropertyStateOut(state=state, label=LABELS[state]),
        "expected": summary.rent.expected if summary else ZERO,
        "collected": summary.rent.collected if summary else ZERO,
        "former_debt": FormerDebtOut.of(summary.former_debt) if summary else None,
    }


def _property_out(db: DbSession, building: Building, org: Organization) -> PropertyDetailOut:
    month = load_month(db, org, property_id=building.id)
    units = list(
        db.scalars(select(Unit).where(Unit.building_id == building.id).order_by(Unit.code)).all()
    )
    rows = []
    for unit in units:
        current = month.current.get(unit.id)
        rows.append(
            PropertyUnitOut(
                unit_id=unit.id,
                code=unit.code,
                name=unit_name(building.type, building.name, unit.code),
                lease_id=current.lease.id if current else None,
                tenant_id=current.tenant.id if current else None,
                tenant_name=current.tenant.full_name if current else None,
                tenant_phone=current.tenant.phone if current else None,
                rent_amount=current.lease.rent_amount if current else None,
                next_due_on=current.state.next_due_on() if current else None,
                status=StatusOut.of(current.state.visible if current else VACANT),
            )
        )
    former = [
        FormerTenantOut(
            lease_id=f.lease.id,
            tenant_id=f.tenant.id,
            tenant_name=f.tenant.full_name,
            unit_name=unit_name(building.type, building.name, f.unit.code),
            start_date=f.lease.start_date,
            moved_out_on=f.lease.end_date or f.lease.start_date,
            owed=max(f.balance, ZERO),
            credit_in_favour=max(-f.balance, ZERO),
        )
        for f in property_service.former_tenants(db, building)
    ]
    summary = month.properties[0] if month.properties else None
    return PropertyDetailOut(
        **_property_values(building, units, month, summary), units=rows, former_tenants=former
    )


@router.get("/properties", response_model=list[PropertyOut], operation_id="listProperties")
def list_properties(
    auth: CurrentAuth, db: DbSession, response: Response, archived: bool = False
) -> list[PropertyOut]:
    """One row per property. An archived one still shows while a former tenant owes money;
    ``archived=true`` shows all of them."""
    org = _organization(db, auth.org_id)
    month = load_month(db, org)
    summaries = {p.building.id: p for p in month.properties}
    units: dict[uuid.UUID, list[Unit]] = {}
    for unit in db.scalars(select(Unit).where(Unit.organization_id == org.id)).all():
        units.setdefault(unit.building_id, []).append(unit)
    rows = []
    for building in db.scalars(
        select(Building).where(Building.organization_id == org.id).order_by(Building.name)
    ).all():
        summary = summaries.get(building.id)
        owed = summary is not None and bool(summary.former_debt.lease_ids)
        if building.archived_at is not None and not archived and not owed:
            continue
        values = _property_values(building, units.get(building.id, []), month, summary)
        rows.append(PropertyOut(**values))
    response.headers["Cache-Control"] = "no-store"
    return rows


@router.post(
    "/properties",
    response_model=PropertyDetailOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createProperty",
    responses=CONFLICT,
)
def create_property(data: PropertyIn, auth: CurrentAuth, db: DbSession) -> PropertyDetailOut:
    """The property and its units, all or nothing. A single house gets its only one."""
    try:
        building = property_service.create_property(
            db,
            auth.org_id,
            name=data.name,
            type_=data.type,
            address=data.address,
            unit_codes=data.units,
            user_id=auth.user.id,
        )
    except PropertyError as error:
        raise _refused(db, error) from None
    db.commit()
    return _property_out(db, building, _organization(db, auth.org_id))


@router.get(
    "/properties/{property_id}", response_model=PropertyDetailOut, operation_id="getProperty"
)
def get_property(
    property_id: uuid.UUID, auth: CurrentAuth, db: DbSession, response: Response
) -> PropertyDetailOut:
    building = get_owned(db, Building, property_id, auth.org_id)
    response.headers["Cache-Control"] = "no-store"
    return _property_out(db, building, _organization(db, auth.org_id))


@router.patch(
    "/properties/{property_id}",
    response_model=PropertyDetailOut,
    operation_id="updateProperty",
    responses=CONFLICT,
)
def update_property(
    property_id: uuid.UUID, data: PropertyUpdate, auth: CurrentAuth, db: DbSession
) -> PropertyDetailOut:
    building = get_owned(db, Building, property_id, auth.org_id, for_update=True)
    try:
        property_service.update_property(
            db,
            building,
            name=data.name,
            type_=data.type,
            address=data.address,
            user_id=auth.user.id,
        )
    except PropertyError as error:
        raise _refused(db, error) from None
    db.commit()
    return _property_out(db, building, _organization(db, auth.org_id))


@router.delete(
    "/properties/{property_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="deleteProperty",
    responses=CONFLICT,
)
def delete_property(property_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> Response:
    """Only one that never had a tenant. With history it is archived instead."""
    building = get_owned(db, Building, property_id, auth.org_id, for_update=True)
    try:
        property_service.delete_property(db, building, auth.user.id)
    except PropertyError as error:
        raise _refused(db, error) from None
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/properties/{property_id}/archive",
    response_model=PropertyDetailOut,
    operation_id="archiveProperty",
    responses=CONFLICT,
)
def archive_property(property_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> PropertyDetailOut:
    building = get_owned(db, Building, property_id, auth.org_id, for_update=True)
    try:
        property_service.archive_property(db, building, auth.user.id)
    except PropertyError as error:
        raise _refused(db, error) from None
    db.commit()
    return _property_out(db, building, _organization(db, auth.org_id))


@router.post(
    "/properties/{property_id}/restore",
    response_model=PropertyDetailOut,
    operation_id="restoreProperty",
)
def restore_property(property_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> PropertyDetailOut:
    building = get_owned(db, Building, property_id, auth.org_id, for_update=True)
    property_service.restore_property(db, building, auth.user.id)
    db.commit()
    return _property_out(db, building, _organization(db, auth.org_id))


# -- a new contract, from here or from /leases -------------------------------------------------


def open_lease(
    db: DbSession,
    org: Organization,
    unit: Unit,
    tenant: Tenant,
    data: NewLeaseIn,
    user_id: uuid.UUID,
) -> LeaseWriteOut:
    """Creates and commits. Every refusal leaves nothing behind."""
    if data.rule_set_id is not None:
        get_owned(db, RuleSet, data.rule_set_id, org.id)
    paid = data.current_month_payment
    previous = data.previous_balance
    try:
        lease = leasing.open_lease(
            db,
            org,
            unit,
            tenant,
            leasing.LeaseTerms(
                rent_amount=data.rent_amount,
                due_day=data.due_day,
                deposit_amount=data.deposit_amount,
                late_fee_agreed=data.late_fee_agreed,
                start_date=data.start_date,
                end_date=data.end_date,
                rule_set_id=data.rule_set_id,
            ),
            leasing.Opening(
                current_month_paid=data.current_month_paid,
                paid_on=paid.paid_on if paid else None,
                method=paid.method if paid else None,
                previous_balance=previous.amount if previous else None,
                previous_due_on=previous.due_on if previous else None,
            ),
            user_id=user_id,
            consent_evidence=data.consent_evidence,
        )
    except leasing.OpeningError as error:
        db.rollback()
        raise api_error(422, error.code, error.message, field=error.field) from None
    except leasing.UnitOccupiedError:
        db.rollback()
        raise conflict("unit_occupied", "Ya hay un inquilino ahí. Desvincúlalo primero.") from None
    except leasing.PropertyArchivedError:
        db.rollback()
        raise conflict(
            "property_archived", "Esa propiedad está archivada. Restáurala primero."
        ) from None
    db.commit()
    return LeaseWriteOut(lease=LeaseOut.model_validate(lease), warnings=deposit_warnings(lease))


def new_tenant(
    db: DbSession, data: TenantIn, org_id: uuid.UUID, user_id: uuid.UUID
) -> tuple[Tenant, list[ApiWarning]]:
    tenant, _ = leasing.find_or_create_tenant(
        db,
        org_id,
        full_name=data.full_name,
        phone=data.phone,
        email=data.email,
        user_id=user_id,
    )
    return tenant, phone_warnings(tenant.phone, "tenant.phone")


def _unit_for_tenant(
    db: DbSession, building: Building, data: PropertyTenantIn, user_id: uuid.UUID
) -> Unit:
    """The caller holds the property's lock."""
    if building.type == PropertyType.SINGLE_HOUSE:
        unit = db.scalars(select(Unit).where(Unit.building_id == building.id)).one()
        if data.new_unit_code is not None or data.unit_id not in (None, unit.id):
            raise PropertyError(
                "single_house_full",
                f"{building.name} es una casa individual: no lleva más unidades.",
            )
        return unit
    if data.unit_id is not None:
        unit = get_owned(db, Unit, data.unit_id, building.organization_id)
        if unit.building_id != building.id:
            raise PropertyError("unit_elsewhere", f"Esa unidad no es de {building.name}.")
        return unit
    if data.new_unit_code is None:
        raise PropertyError("unit_missing", "Elige una unidad vacía o crea una nueva.")
    return property_service.add_unit(db, building, data.new_unit_code, None, user_id)


@router.post(
    "/properties/{property_id}/tenants",
    response_model=LeaseWriteOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="addTenant",
    responses=CONFLICT,
)
def add_tenant(
    property_id: uuid.UUID, data: PropertyTenantIn, auth: CurrentAuth, db: DbSession
) -> LeaseWriteOut:
    """ "Agregar inquilino": the person, the contract and, if it is new, the unit. All or
    nothing."""
    building = get_owned(db, Building, property_id, auth.org_id, for_update=True)
    try:
        property_service.check_open(building)
        unit = _unit_for_tenant(db, building, data, auth.user.id)
    except PropertyError as error:
        raise _refused(db, error) from None
    tenant, warnings = new_tenant(db, data.tenant, auth.org_id, auth.user.id)
    org = _organization(db, auth.org_id)
    created = open_lease(db, org, unit, tenant, data, auth.user.id)
    return LeaseWriteOut(lease=created.lease, warnings=warnings + created.warnings)


# -- units -------------------------------------------------------------------------------------


def _unit_out(db: DbSession, unit: Unit) -> UnitOut:
    lease_id = db.scalar(select(Lease.id).where(Lease.unit_id == unit.id, Lease.is_active))
    return UnitOut(
        id=unit.id,
        building_id=unit.building_id,
        code=unit.code,
        address=unit.address,
        active_lease_id=lease_id,
    )


@router.get("/units", response_model=list[UnitOut], operation_id="listUnits")
def list_units(
    auth: CurrentAuth, db: DbSession, building_id: uuid.UUID | None = None
) -> list[UnitOut]:
    stmt = (
        select(Unit, Lease.id)
        .outerjoin(Lease, (Lease.unit_id == Unit.id) & Lease.is_active)
        .where(Unit.organization_id == auth.org_id)
    )
    if building_id is not None:
        stmt = stmt.where(Unit.building_id == building_id)
    rows = db.execute(stmt.order_by(Unit.code)).all()
    return [
        UnitOut(
            id=u.id,
            building_id=u.building_id,
            code=u.code,
            address=u.address,
            active_lease_id=lease_id,
        )
        for u, lease_id in rows
    ]


@router.post(
    "/units",
    response_model=UnitOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createUnit",
    responses=CONFLICT,
)
def create_unit(data: UnitIn, auth: CurrentAuth, db: DbSession) -> UnitOut:
    building = get_owned(db, Building, data.building_id, auth.org_id, for_update=True)
    try:
        unit = property_service.add_unit(db, building, data.code, data.address, auth.user.id)
    except PropertyError as error:
        raise _refused(db, error) from None
    db.commit()
    return _unit_out(db, unit)


@router.get("/units/{unit_id}", response_model=UnitOut, operation_id="getUnit")
def get_unit(unit_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> UnitOut:
    return _unit_out(db, get_owned(db, Unit, unit_id, auth.org_id))


@router.patch(
    "/units/{unit_id}", response_model=UnitOut, operation_id="updateUnit", responses=CONFLICT
)
def update_unit(unit_id: uuid.UUID, data: UnitUpdate, auth: CurrentAuth, db: DbSession) -> UnitOut:
    unit = get_owned(db, Unit, unit_id, auth.org_id)
    # Always in the same order, so two moves in opposite directions don't block each other.
    ids = sorted({unit.building_id, data.building_id or unit.building_id})
    locked = {i: get_owned(db, Building, i, auth.org_id, for_update=True) for i in ids}
    changes = data.model_dump(exclude_unset=True)
    try:
        property_service.change_unit(
            db,
            unit,
            locked[unit.building_id],
            code=data.code,
            target=locked[data.building_id] if data.building_id else None,
            address=data.address if "address" in changes else unit.address,
        )
    except PropertyError as error:
        raise _refused(db, error) from None
    record_event(
        db,
        auth.org_id,
        "unit.updated",
        target_unit_id=unit.id,
        user_id=auth.user.id,
        fields=sorted(changes),
    )
    db.commit()
    return _unit_out(db, unit)


@router.delete(
    "/units/{unit_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="deleteUnit",
    responses=CONFLICT,
)
def delete_unit(unit_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> Response:
    unit = get_owned(db, Unit, unit_id, auth.org_id)
    building = get_owned(db, Building, unit.building_id, auth.org_id, for_update=True)
    if building.type == PropertyType.SINGLE_HOUSE:
        raise conflict(
            "single_house_unit",
            f"{building.name} es una casa individual. Borra o archiva la propiedad.",
        )
    if db.scalar(select(func.count()).where(Lease.unit_id == unit.id)):
        raise conflict(
            "unit_has_leases",
            "Esta unidad tiene contratos y su historial se conserva. No se puede borrar.",
        )
    db.delete(unit)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# -- tenants -----------------------------------------------------------------------------------


def _tenant_conflict() -> Exception:
    return conflict("phone_taken", "Ya tienes un inquilino con ese teléfono.")


@router.get("/tenants", response_model=list[TenantOut], operation_id="listTenants")
def list_tenants(auth: CurrentAuth, db: DbSession, q: str | None = None) -> list[TenantOut]:
    stmt = select(Tenant).where(Tenant.organization_id == auth.org_id)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(or_(Tenant.full_name.ilike(pattern), Tenant.phone.ilike(pattern)))
    return [TenantOut.model_validate(t) for t in db.scalars(stmt.order_by(Tenant.full_name))]


@router.post(
    "/tenants",
    response_model=TenantWriteOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createTenant",
    responses=CONFLICT,
)
def create_tenant(data: TenantIn, auth: CurrentAuth, db: DbSession) -> TenantWriteOut:
    tenant = Tenant(organization_id=auth.org_id, **data.model_dump())
    db.add(tenant)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise _tenant_conflict() from None
    record_event(db, auth.org_id, "tenant.created", user_id=auth.user.id, tenant_id=tenant.id)
    db.commit()
    return TenantWriteOut(
        tenant=TenantOut.model_validate(tenant), warnings=phone_warnings(tenant.phone)
    )


@router.get("/tenants/{tenant_id}", response_model=TenantOut, operation_id="getTenant")
def get_tenant(tenant_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> TenantOut:
    return TenantOut.model_validate(get_owned(db, Tenant, tenant_id, auth.org_id))


@router.patch(
    "/tenants/{tenant_id}",
    response_model=TenantWriteOut,
    operation_id="updateTenant",
    responses=CONFLICT,
)
def update_tenant(
    tenant_id: uuid.UUID, data: TenantUpdate, auth: CurrentAuth, db: DbSession
) -> TenantWriteOut:
    tenant = get_owned(db, Tenant, tenant_id, auth.org_id)
    changes = data.model_dump(exclude_unset=True)
    if changes.get("full_name") is not None:
        tenant.full_name = changes["full_name"]
    phone_changed = changes.get("phone") is not None and changes["phone"] != tenant.phone
    if phone_changed:
        tenant.phone = changes["phone"]
    if "email" in changes:
        tenant.email = changes["email"]
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise _tenant_conflict() from None
    if phone_changed:
        portal.phone_changed(db, tenant, auth.user.id)
    record_event(
        db,
        auth.org_id,
        "tenant.updated",
        user_id=auth.user.id,
        tenant_id=tenant.id,
        fields=sorted(changes),
    )
    db.commit()
    warnings = phone_warnings(tenant.phone) if "phone" in changes else []
    return TenantWriteOut(tenant=TenantOut.model_validate(tenant), warnings=warnings)


@router.delete(
    "/tenants/{tenant_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="deleteTenant",
    responses=CONFLICT,
)
def delete_tenant(tenant_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> Response:
    tenant = get_owned(db, Tenant, tenant_id, auth.org_id)
    if db.scalar(select(func.count()).where(Lease.tenant_id == tenant.id)):
        raise conflict(
            "tenant_has_leases",
            "Este inquilino tiene contratos y su historial se conserva. No se puede borrar.",
        )
    db.delete(tenant)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
