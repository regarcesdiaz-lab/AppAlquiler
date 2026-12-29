"""The month's collections. Inicio, Propiedades, Cobros and the PDF all read them from here, so
they always show the same numbers.

* ``rent``: only that month's rent, also of tenants who already left. Expected = collected with
  payments + forgiven with adjustments + still to collect.
* ``received``: every payment dated that month that wasn't voided, whatever it covered. It is
  what the bank statement should show. A month paid before using the app has no date: it counts
  as collected, never as received.
* ``other_debt``: late fees, other months and "Balance anterior". Apart, never in the totals.

States and other debts are today's, also when looking at a past month.
"""

import datetime as dt
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session

from app.core.timezone import local_today
from app.domain.ledger import ZERO
from app.domain.periods import due_date, period_of
from app.domain.property_types import unit_name
from app.domain.visible_status import VisibleStatus
from app.models import Building, Lease, LedgerEntry, Organization, Payment, Tenant, Unit
from app.models.enums import LedgerEntryType, PaymentStatus
from app.services.lease_state import LeaseState, RentOfMonth, load_lease_states
from app.services.properties import FormerDebt, former_debts


@dataclass(frozen=True)
class MonthPayment:
    payment: Payment
    applied: Decimal  # what it covered of the month's rent; 0 when voided

    @property
    def voided(self) -> bool:
        return self.payment.status == PaymentStatus.VOIDED


@dataclass
class TenantMonth:
    lease: Lease
    tenant: Tenant
    unit: Unit
    building: Building
    state: LeaseState
    rent: RentOfMonth
    received: Decimal
    other_debt: Decimal
    payments: list[MonthPayment]

    @property
    def unit_name(self) -> str:
        return unit_name(self.building.type, self.building.name, self.unit.code)

    @property
    def status(self) -> VisibleStatus | None:
        """None for a tenant who left: only today's tenants have a state."""
        return self.state.visible if self.lease.is_active else None

    @property
    def shows(self) -> bool:
        return self.rent.expected > ZERO or bool(self.payments)


@dataclass
class PropertyMonth:
    building: Building
    tenants: list[TenantMonth] = field(default_factory=list)
    rent: RentOfMonth = field(default_factory=RentOfMonth)
    received: Decimal = ZERO
    other_debt: Decimal = ZERO
    # Everything former tenants owe, and the part of those without a row this month.
    former_debt: FormerDebt = field(default_factory=FormerDebt)
    unlisted_former_debt: FormerDebt = field(default_factory=FormerDebt)


@dataclass
class MonthCollections:
    period: str
    today: dt.date
    properties: list[PropertyMonth]
    rent: RentOfMonth
    received: Decimal
    other_debt: Decimal
    # Today's tenants, by unit, for the screens that list units.
    current: dict[uuid.UUID, TenantMonth]


def _relevant(period: str) -> object:
    """Today's tenants, and the former ones with rent or payments of that month."""
    first, last = due_date(period, 1), due_date(period, 31)
    charged = exists().where(
        LedgerEntry.lease_id == Lease.id,
        LedgerEntry.period == period,
        LedgerEntry.type.in_([LedgerEntryType.CHARGE, LedgerEntryType.PAYMENT]),
    )
    paid = exists().where(Payment.lease_id == Lease.id, Payment.paid_on.between(first, last))
    return or_(Lease.is_active, charged, paid)


def _tenant_month(
    lease: Lease, tenant: Tenant, unit: Unit, building: Building, state: LeaseState, period: str
) -> TenantMonth:
    applied = state.applied_to_rent(period)
    payments: list[MonthPayment] = []
    received = ZERO
    for item in state.payments:
        payment = item.payment
        voided = payment.status == PaymentStatus.VOIDED
        covered = ZERO if voided else applied.get(item.entry_key, ZERO)
        in_month = payment.paid_on is not None and period_of(payment.paid_on) == period
        if in_month and not voided:
            received += payment.amount
        if in_month or covered > ZERO or (voided and item.period == period):
            payments.append(MonthPayment(payment, covered))
    payments.sort(key=lambda p: (p.payment.paid_on or dt.date.min, p.payment.created_at))
    rent = state.rent_of_month(period)
    return TenantMonth(
        lease=lease,
        tenant=tenant,
        unit=unit,
        building=building,
        state=state,
        rent=rent,
        received=received,
        other_debt=state.allocation.outstanding - rent.outstanding,
        payments=payments,
    )


def load_month(
    db: Session, org: Organization, period: str | None = None, property_id: uuid.UUID | None = None
) -> MonthCollections:
    """A fixed number of queries, whatever the number of properties and tenants.

    Only properties with something that month, or in use; the archived ones without anything that
    month stay out.
    """
    today = local_today(org.timezone)
    period = period or period_of(today)
    buildings = select(Building).where(Building.organization_id == org.id).order_by(Building.name)
    leases = (
        select(Lease, Tenant, Unit, Building)
        .join(Tenant, Tenant.id == Lease.tenant_id)
        .join(Unit, Unit.id == Lease.unit_id)
        .join(Building, Building.id == Unit.building_id)
        .where(Lease.organization_id == org.id, _relevant(period))
        .order_by(Unit.code, Lease.start_date, Lease.id)
    )
    if property_id is not None:
        buildings = buildings.where(Building.id == property_id)
        leases = leases.where(Building.id == property_id)
    rows = db.execute(leases).all()
    states = load_lease_states(db, org.id, [lease for lease, *_ in rows], today, org.timezone)
    debts = former_debts(db, org.id)

    by_property: dict[uuid.UUID, list[TenantMonth]] = defaultdict(list)
    current: dict[uuid.UUID, TenantMonth] = {}
    for lease, tenant, unit, building in rows:
        item = _tenant_month(lease, tenant, unit, building, states[lease.id], period)
        if lease.is_active:
            current[unit.id] = item
        if item.shows:
            by_property[building.id].append(item)

    result = MonthCollections(period, today, [], RentOfMonth(), ZERO, ZERO, current)
    for building in db.scalars(buildings).all():
        tenants = by_property.get(building.id, [])
        debt = debts.get(building.id, FormerDebt())
        if building.archived_at is not None and not tenants and not debt.lease_ids:
            continue
        listed = {t.lease.id: t.state.balance.total for t in tenants}
        month = PropertyMonth(building, tenants, former_debt=debt)
        month.unlisted_former_debt = FormerDebt(
            [i for i in debt.lease_ids if i not in listed],
            debt.amount - sum((listed.get(i, ZERO) for i in debt.lease_ids), ZERO),
        )
        for item in tenants:
            month.rent += item.rent
            month.received += item.received
            month.other_debt += item.other_debt
        result.properties.append(month)
        result.rent += month.rent
        result.received += month.received
        result.other_debt += month.other_debt
    return result
