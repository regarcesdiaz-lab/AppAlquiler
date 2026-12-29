"""Properties ("Propiedades"): create, change, archive, and the rows the owner sees.

Every unit belongs to a property. A single house has exactly one, created with it. Whoever adds
or moves a unit locks the property first, so two requests can't leave a house with two.
"""

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.timezone import utc_now
from app.domain.ledger import ZERO
from app.domain.property_types import SINGLE_HOUSE_UNIT_CODE, PropertyType
from app.models import Building, Lease, LedgerEntry, Tenant, Unit
from app.services.timeline import record_event


class PropertyError(Exception):
    """Something the property doesn't allow. ``message`` is for the owner."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _name_taken() -> PropertyError:
    return PropertyError("property_name_taken", "Ya tienes una propiedad con ese nombre.")


def _unit_taken(building: Building, code: str) -> PropertyError:
    return PropertyError("unit_code_taken", f"Ya existe “{code}” en {building.name}.")


def _save(db: Session, error: PropertyError) -> None:
    """A name or a code that is taken. The caller rolls back."""
    try:
        db.flush()
    except IntegrityError:
        raise error from None


def _count_units(db: Session, building: Building) -> int:
    return db.scalar(select(func.count(Unit.id)).where(Unit.building_id == building.id)) or 0


def check_open(building: Building) -> None:
    if building.archived_at is not None:
        raise PropertyError(
            "property_archived", f"{building.name} está archivada. Restáurala para cambiarla."
        )


def check_room(db: Session, building: Building) -> None:
    """A new unit fits in this property. The caller holds its lock."""
    check_open(building)
    if building.type == PropertyType.SINGLE_HOUSE and _count_units(db, building) > 0:
        raise PropertyError(
            "single_house_full", f"{building.name} es una casa individual: no lleva más unidades."
        )


def add_unit(
    db: Session, building: Building, code: str, address: str | None, user_id: uuid.UUID
) -> Unit:
    """The caller holds the property's lock."""
    check_room(db, building)
    unit = Unit(
        organization_id=building.organization_id,
        building_id=building.id,
        code=code.strip(),
        address=address,
    )
    try:
        with db.begin_nested():
            db.add(unit)
            db.flush()
    except IntegrityError:
        raise _unit_taken(building, unit.code) from None
    record_event(
        db,
        building.organization_id,
        "unit.created",
        user_id=user_id,
        target_unit_id=unit.id,
        building_id=building.id,
        code=unit.code,
    )
    return unit


def change_unit(
    db: Session,
    unit: Unit,
    current: Building,
    *,
    code: str | None,
    target: Building | None,
    address: str | None,
) -> None:
    """The caller holds the locks of both properties."""
    check_open(current)
    if target is not None and target.id != unit.building_id:
        if current.type == PropertyType.SINGLE_HOUSE:
            raise PropertyError(
                "single_house_unit", f"{current.name} es una casa individual: no se puede separar."
            )
        check_room(db, target)
        unit.building_id = target.id
    if code is not None:
        unit.code = code.strip()
    unit.address = address
    _save(db, _unit_taken(target or current, unit.code))


def create_property(
    db: Session,
    org_id: uuid.UUID,
    *,
    name: str,
    type_: PropertyType,
    address: str | None,
    unit_codes: Sequence[str] = (),
    user_id: uuid.UUID,
) -> Building:
    """The property and its units, in the caller's transaction."""
    building = Building(organization_id=org_id, name=name, type=type_, address=address)
    try:
        with db.begin_nested():
            db.add(building)
            db.flush()
    except IntegrityError:
        raise _name_taken() from None
    record_event(
        db,
        org_id,
        "building.created",
        user_id=user_id,
        building_id=building.id,
        name=building.name,
        type=type_.value,
    )
    codes = [SINGLE_HOUSE_UNIT_CODE] if type_ == PropertyType.SINGLE_HOUSE else unit_codes
    for code in codes:
        add_unit(db, building, code, None, user_id)
    return building


def update_property(
    db: Session,
    building: Building,
    *,
    name: str | None,
    type_: PropertyType | None,
    address: str | None,
    user_id: uuid.UUID,
) -> None:
    """The caller holds the property's lock. None leaves a field as it is."""
    check_open(building)
    changes: dict[str, object] = {}
    if type_ is not None and type_ != building.type:
        if type_ == PropertyType.SINGLE_HOUSE and _count_units(db, building) != 1:
            raise PropertyError(
                "not_a_single_house", "Una casa individual tiene una sola unidad. Esta no."
            )
        changes["type"] = {"from": building.type.value, "to": type_.value}
        building.type = type_
    if name is not None and name != building.name:
        changes["name"] = {"from": building.name, "to": name}
        building.name = name
    if address is not None and address != building.address:
        changes["address"] = {"from": building.address, "to": address}
        building.address = address
    if not changes:
        return
    _save(db, _name_taken())
    record_event(
        db,
        building.organization_id,
        "building.updated",
        user_id=user_id,
        building_id=building.id,
        changes=changes,
    )


def _leases_of(building: Building):
    return (
        select(func.count(Lease.id))
        .join(Unit, Unit.id == Lease.unit_id)
        .where(Unit.building_id == building.id)
    )


def delete_property(db: Session, building: Building, user_id: uuid.UUID) -> None:
    if db.scalar(_leases_of(building)):
        raise PropertyError(
            "property_has_history",
            f"{building.name} tiene historial y se conserva. Si ya no la usas, archívala.",
        )
    record_event(
        db,
        building.organization_id,
        "building.deleted",
        user_id=user_id,
        building_id=building.id,
        name=building.name,
    )
    for unit in db.scalars(select(Unit).where(Unit.building_id == building.id)).all():
        db.delete(unit)
    db.flush()
    db.delete(building)
    db.flush()


def archive_property(db: Session, building: Building, user_id: uuid.UUID) -> None:
    if building.archived_at is not None:
        return
    if db.scalar(_leases_of(building).where(Lease.is_active)):
        raise PropertyError(
            "property_has_tenants",
            f"{building.name} tiene inquilinos. Desvincúlalos antes de archivarla.",
        )
    building.archived_at = utc_now()
    db.flush()
    record_event(
        db,
        building.organization_id,
        "building.archived",
        user_id=user_id,
        building_id=building.id,
    )


def restore_property(db: Session, building: Building, user_id: uuid.UUID) -> None:
    if building.archived_at is None:
        return
    building.archived_at = None
    db.flush()
    record_event(
        db,
        building.organization_id,
        "building.restored",
        user_id=user_id,
        building_id=building.id,
    )


# -- former tenants ----------------------------------------------------------------------------


@dataclass(frozen=True)
class FormerTenant:
    lease: Lease
    tenant: Tenant
    unit: Unit
    balance: Decimal  # positive: still owes; negative: a credit in their favour


@dataclass
class FormerDebt:
    """ "1 inquilino anterior debe RD$26,000". Its own line: it never changes a state."""

    lease_ids: list[uuid.UUID] = field(default_factory=list)
    amount: Decimal = ZERO


def former_tenants(db: Session, building: Building) -> list[FormerTenant]:
    """Contracts that ended, latest first, with what was left."""
    owed = func.coalesce(func.sum(LedgerEntry.amount), 0)
    rows = db.execute(
        select(Lease, Tenant, Unit, owed)
        .join(Tenant, Tenant.id == Lease.tenant_id)
        .join(Unit, Unit.id == Lease.unit_id)
        .outerjoin(LedgerEntry, LedgerEntry.lease_id == Lease.id)
        .where(
            Lease.organization_id == building.organization_id,
            Unit.building_id == building.id,
            Lease.is_active.is_(False),
        )
        .group_by(Lease.id, Tenant.id, Unit.id)
        .order_by(Lease.end_date.desc(), Lease.id)
    ).all()
    return [
        FormerTenant(lease, tenant, unit, Decimal(total)) for lease, tenant, unit, total in rows
    ]


def former_debts(db: Session, org_id: uuid.UUID) -> dict[uuid.UUID, FormerDebt]:
    """What former tenants still owe, by property. One query for the whole organization."""
    owed = func.sum(LedgerEntry.amount)
    rows = db.execute(
        select(Unit.building_id, Lease.id, owed)
        .join(Unit, Unit.id == Lease.unit_id)
        .join(LedgerEntry, LedgerEntry.lease_id == Lease.id)
        .where(Lease.organization_id == org_id, Lease.is_active.is_(False))
        .group_by(Unit.building_id, Lease.id)
        .having(owed > 0)
    ).all()
    debts: dict[uuid.UUID, FormerDebt] = defaultdict(FormerDebt)
    for building_id, lease_id, amount in rows:
        debts[building_id].lease_ids.append(lease_id)
        debts[building_id].amount += amount
    return debts
