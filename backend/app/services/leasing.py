"""A tenant moves in: the contract, the consent and the first movements, in one transaction.

``open_lease`` is the only way to create a contract: "Agregar inquilino" from a property, the
contracts API and the Excel import all come through here.

A tenant who already lived there may have a contract from years ago. The app charges from the
month they are added (``billed_from``), never backwards. Two questions settle the past:

* "¿Este mes ya está pagado?": a payment recorded by the owner for this month's charge.
* "¿Te debe algo de antes?": one movement, "Balance anterior", with its own due date.
"""

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.timezone import local_today, utc_now
from app.domain.periods import add_months, due_date, period_of
from app.models import Building, ConsentRecord, Lease, LedgerEntry, Organization, Tenant, Unit
from app.models.enums import ConsentMethod, LedgerEntryType, PaymentMethod
from app.services import payments
from app.services.charges import post_missing_rent
from app.services.messaging import send_welcome
from app.services.timeline import record_event

DEFAULT_CONSENT_EVIDENCE = (
    "El contrato incluye una cláusula en la que el inquilino acepta recibir recordatorios de "
    "pago y recibos por WhatsApp. Puede pedir en cualquier momento no recibirlos más."
)
PREVIOUS_BALANCE = "Balance anterior"

OpeningField = Literal["current_month_paid", "current_month_payment", "previous_balance"]


class UnitOccupiedError(Exception):
    pass


class PropertyArchivedError(Exception):
    pass


class OpeningError(Exception):
    """The answers about the past don't fit the contract. ``message`` is for the owner."""

    def __init__(self, field: OpeningField, code: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LeaseTerms:
    rent_amount: Decimal
    due_day: int
    deposit_amount: Decimal
    late_fee_agreed: bool
    start_date: dt.date
    end_date: dt.date | None = None
    rule_set_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Opening:
    """How the account starts."""

    current_month_paid: bool
    # Only when the owner said when and how; both or none.
    paid_on: dt.date | None = None
    method: PaymentMethod | None = None
    previous_balance: Decimal | None = None
    previous_due_on: dt.date | None = None  # None: when last month's rent was due


def check_opening(terms: LeaseTerms, opening: Opening, today: dt.date) -> None:
    if opening.previous_due_on is not None and opening.previous_balance is None:
        raise OpeningError(
            "previous_balance", "previous_balance_missing", "Escribe cuánto te debe de antes."
        )
    if terms.start_date > today:
        if opening.current_month_paid:
            raise OpeningError(
                "current_month_paid",
                "lease_not_started",
                "El contrato todavía no empieza: este mes no se le cobra renta.",
            )
        if opening.previous_balance is not None:
            raise OpeningError(
                "previous_balance",
                "lease_not_started",
                "El contrato todavía no empieza: no puede deber de antes.",
            )
    if opening.paid_on is not None and opening.paid_on > today:
        raise OpeningError(
            "current_month_payment", "future_date", "La fecha del pago no puede ser en el futuro."
        )
    due = opening.previous_due_on
    if due is not None and not terms.start_date <= due <= today:
        raise OpeningError(
            "previous_balance",
            "invalid_date",
            "La fecha de lo que te debe va entre el inicio del contrato y hoy.",
        )


def find_or_create_tenant(
    db: Session,
    org_id: uuid.UUID,
    *,
    full_name: str,
    phone: str,
    email: str | None,
    user_id: uuid.UUID,
) -> tuple[Tenant, bool]:
    """The phone identifies the person: a former tenant who comes back keeps their record."""
    by_phone = select(Tenant).where(Tenant.organization_id == org_id, Tenant.phone == phone)
    tenant = db.scalar(by_phone)
    if tenant is not None:
        return tenant, False
    tenant = Tenant(organization_id=org_id, full_name=full_name, phone=phone, email=email)
    try:
        with db.begin_nested():
            db.add(tenant)
            db.flush()
    except IntegrityError:  # another request added them a moment ago
        return db.scalars(by_phone).one(), False
    record_event(db, org_id, "tenant.created", user_id=user_id, tenant_id=tenant.id)
    return tenant, True


def _previous_balance(
    db: Session, lease: Lease, opening: Opening, today: dt.date, user_id: uuid.UUID
) -> None:
    assert opening.previous_balance is not None
    last_month = due_date(add_months(period_of(today), -1), lease.due_day)
    due_on = opening.previous_due_on or max(last_month, lease.start_date)
    db.add(
        LedgerEntry(
            organization_id=lease.organization_id,
            lease_id=lease.id,
            type=LedgerEntryType.ADJUSTMENT,
            amount=opening.previous_balance,
            period=period_of(due_on),
            due_on=due_on,
            reference=PREVIOUS_BALANCE,
            reason=PREVIOUS_BALANCE,
            created_by_user_id=user_id,
        )
    )
    db.flush()
    record_event(
        db,
        lease.organization_id,
        "previous_balance.added",
        lease=lease,
        user_id=user_id,
        amount=opening.previous_balance,
        due_on=due_on,
    )


def open_lease(
    db: Session,
    org: Organization,
    unit: Unit,
    tenant: Tenant,
    terms: LeaseTerms,
    opening: Opening,
    *,
    user_id: uuid.UUID,
    consent_evidence: str | None = None,
    source: str | None = None,
) -> Lease:
    """The caller checked that the tenant accepted the messages (rule 6), and commits."""
    today = local_today(org.timezone)
    check_opening(terms, opening, today)
    # Two people adding a tenant, or archiving the property meanwhile, wait for each other.
    building = db.scalars(
        select(Building)
        .where(Building.id == unit.building_id, Building.organization_id == org.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    if building.archived_at is not None:
        raise PropertyArchivedError
    if db.scalar(select(Lease.id).where(Lease.unit_id == unit.id, Lease.is_active)):
        raise UnitOccupiedError
    lease = Lease(
        organization_id=org.id,
        unit_id=unit.id,
        tenant_id=tenant.id,
        rule_set_id=terms.rule_set_id,
        rent_amount=terms.rent_amount,
        due_day=terms.due_day,
        deposit_amount=terms.deposit_amount,
        late_fee_agreed=terms.late_fee_agreed,
        start_date=terms.start_date,
        end_date=terms.end_date,
        billed_from=period_of(max(terms.start_date, today)),
        is_active=True,
    )
    db.add(lease)
    db.flush()
    db.add(
        ConsentRecord(
            organization_id=org.id,
            lease_id=lease.id,
            tenant_id=tenant.id,
            method=ConsentMethod.CONTRACT_CLAUSE,
            evidence=consent_evidence or DEFAULT_CONSENT_EVIDENCE,
            granted_at=utc_now(),
        )
    )
    db.flush()
    origin = {"source": source} if source else {}
    record_event(
        db,
        org.id,
        "lease.created",
        lease=lease,
        user_id=user_id,
        rent=lease.rent_amount,
        due_day=lease.due_day,
        deposit=lease.deposit_amount,
        late_fee_agreed=lease.late_fee_agreed,
        billed_from=lease.billed_from,
        **origin,
    )
    record_event(
        db,
        org.id,
        "consent.granted",
        lease=lease,
        user_id=user_id,
        method=ConsentMethod.CONTRACT_CLAUSE.value,
        **origin,
    )
    if opening.previous_balance is not None:
        _previous_balance(db, lease, opening, today, user_id)
    charges = post_missing_rent(db, lease, today)
    if opening.current_month_paid:
        (charge,) = charges  # billed_from is this month
        payments.record_month_paid(
            db,
            lease,
            org,
            charge,
            paid_on=opening.paid_on,
            method=opening.method,
            user_id=user_id,
        )
    # Queued with the lease; the job is enqueued once this commit succeeds.
    send_welcome(db, lease, user_id)
    return lease
