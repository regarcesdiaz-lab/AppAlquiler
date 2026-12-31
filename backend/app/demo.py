"""Demo data: one organization with a property of each type and more (4), 10 units (2 vacant),
8 tenants and a former one.

Dates are relative to "today" in the business time zone, so the demo always shows the same
situation whenever it is loaded:

* paid (x3)   everything paid; one of them has a payment recorded twice and voided
* partial     due 2 days ago, still in grace; half paid yesterday, with its receipt attached
* promise     due 6 days ago; agreed to pay today
* upcoming    due in 5 days; the contract ends in 20 days
* overdue     due 12 days ago (past the 3-day grace); late fee posted, two notices sent
* previous    added this month with a contract from two years ago: this month was already paid
              ("Pagado antes de usar la app") and still owes from before ("Balance anterior")

The former tenant left last month owing nothing. Voiding one of their payments shows the debt of
somebody who is no longer there.

As in v1: the notices went out from the owner's WhatsApp and the owner recorded every payment.
Every contract has a real PDF attached.

Run inside Docker:  docker compose exec api python -m scripts.seed_demo [--reset]
"""

import datetime as dt
import re
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.channels.assisted import debt_text
from app.core.timezone import business_zone
from app.domain.formatting import format_days, format_dop, format_long_date
from app.domain.ledger import LateFeeRules, late_fee_for_charge
from app.domain.media import PDF
from app.domain.periods import add_months, due_date, period_of
from app.domain.property_types import SINGLE_HOUSE_UNIT_CODE, PropertyType
from app.domain.rule_templates import PRESETS, RulePreset, RuleTemplate
from app.models import (
    AssistantProfile,
    BankAccount,
    Building,
    ConsentRecord,
    Document,
    Lease,
    LedgerEntry,
    Message,
    Organization,
    Payment,
    PaymentPromise,
    Receipt,
    RuleSet,
    Tenant,
    TimelineEvent,
    Unit,
    User,
)
from app.models.enums import (
    AccountType,
    ActorType,
    AssistantTone,
    ConsentMethod,
    DocumentType,
    LedgerEntryType,
    MessageChannel,
    MessageContentType,
    MessageDirection,
    MessageKind,
    MessageStatus,
    PaymentMethod,
    PaymentSource,
    PaymentStatus,
    PromiseCreator,
    UserRole,
)
from app.services.leasing import PREVIOUS_BALANCE
from app.services.messaging import assisted_text, lease_params, recipient_for_lease, unit_label
from app.services.storage import get_storage, organization_prefix

DEMO_OWNER_EMAIL = "carmen.demo@example.com"
HISTORY_MONTHS = 3


def _pdf(*lines: str) -> bytes:
    """A small, real one-page PDF, so the attached files open."""
    shown = " ".join("({}) Tj T*".format(re.sub(r"([()\\])", r"\\\1", line)) for line in lines)
    text = f"BT /F1 14 Tf 20 TL 72 720 Td {shown} ET".encode("cp1252")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(text), text),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    pdf, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    size = len(objects) + 1
    return pdf + (
        b"xref\n0 %d\n0000000000 65535 f \n%strailer\n<< /Size %d /Root 1 0 R >>\n"
        b"startxref\n%d\n%%%%EOF\n" % (size, table, size, len(pdf))
    )


class DemoAlreadySeededError(RuntimeError):
    pass


class Scenario(StrEnum):
    PAID = "paid"
    PARTIAL = "partial"
    PROMISE = "promise"
    UPCOMING = "upcoming"
    OVERDUE = "overdue"
    PREVIOUS = "previous"


@dataclass(frozen=True)
class _TenantSpec:
    building: str
    unit: str
    name: str
    phone: str
    rent: Decimal
    scenario: Scenario
    # Days from today to the due date of the scenario's current charge (None: fixed due_day).
    due_offset: int | None = None
    due_day: int | None = None
    flexible_rules: bool = False
    ends_in: int | None = None  # days from today to the end of the contract
    recorded_twice: bool = False
    previous_balance: Decimal | None = None  # owed from before using the app
    left: bool = False  # a former tenant


_BUILDINGS = {
    "palmas": (
        "Residencial Las Palmas",
        PropertyType.APARTMENTS,
        "Calle Las Palmas 12, Naco, Santo Domingo",
    ),
    "mirador": (
        "Torre Mirador",
        PropertyType.APARTMENTS,
        "Av. Juan Pablo Duarte 85, Santiago",
    ),
    "pinos": ("Residencial Los Pinos", PropertyType.HOUSES, "Carretera Los Pinos, La Vega"),
    "jarabacoa": (
        "Casa de Jarabacoa",
        PropertyType.SINGLE_HOUSE,
        "Calle del Río 4, Jarabacoa",
    ),
}

_UNITS = [
    ("palmas", "1A"),
    ("palmas", "1B"),
    ("palmas", "2A"),
    ("palmas", "2B"),
    ("mirador", "301"),
    ("mirador", "302"),
    ("mirador", "401"),  # vacant: its tenant left last month
    ("pinos", "1"),
    ("pinos", "2"),  # vacant
    ("jarabacoa", SINGLE_HOUSE_UNIT_CODE),
]

# 555 numbers are fictional in the North American Numbering Plan (+1 809/829/849).
_TENANTS = [
    _TenantSpec(
        "palmas",
        "1A",
        "María Fernández",
        "+18095550101",
        Decimal("25000.00"),
        Scenario.PAID,
        due_day=1,
        recorded_twice=True,
    ),
    _TenantSpec(
        "palmas",
        "1B",
        "José Martínez",
        "+18295550102",
        Decimal("22000.00"),
        Scenario.PAID,
        due_day=5,
        flexible_rules=True,
    ),
    _TenantSpec(
        "palmas",
        "2A",
        "Ana Peña",
        "+18495550103",
        Decimal("28000.00"),
        Scenario.PARTIAL,
        due_offset=-2,
    ),
    _TenantSpec(
        "palmas",
        "2B",
        "Luis Castillo",
        "+18095550104",
        Decimal("24000.00"),
        Scenario.PROMISE,
        due_offset=-6,
    ),
    _TenantSpec(
        "mirador",
        "301",
        "Rosa Jiménez",
        "+18295550105",
        Decimal("35000.00"),
        Scenario.UPCOMING,
        due_offset=5,
        ends_in=20,
    ),
    _TenantSpec(
        "mirador",
        "302",
        "Pedro Almonte",
        "+18095550106",
        Decimal("30000.00"),
        Scenario.OVERDUE,
        due_offset=-12,
    ),
    _TenantSpec(
        "pinos",
        "1",
        "Carlos Báez",
        "+18495550108",
        Decimal("18000.00"),
        Scenario.PREVIOUS,
        due_day=10,
        previous_balance=Decimal("6000.00"),
    ),
    _TenantSpec(
        "jarabacoa",
        SINGLE_HOUSE_UNIT_CODE,
        "Elena Santos",
        "+18295550109",
        Decimal("40000.00"),
        Scenario.PAID,
        due_day=15,
    ),
]

_FORMER = _TenantSpec(
    "mirador",
    "401",
    "Miguel Rosario",
    "+18095550107",
    Decimal("26000.00"),
    Scenario.PAID,
    due_day=5,
    left=True,
)


@dataclass
class DemoResult:
    organization_id: uuid.UUID
    owner_id: uuid.UUID
    vacant_unit_id: uuid.UUID
    former_lease_id: uuid.UUID | None = None
    leases: dict[uuid.UUID, Scenario] = field(default_factory=dict)


class _Builder:
    def __init__(self, db: Session, today: dt.date) -> None:
        self.db = db
        self.today = today
        self.zone = business_zone()
        self.org: Organization
        self.owner: User
        self._confirmed: list[Payment] = []

    # -- helpers -----------------------------------------------------------------------------

    def add[T](self, obj: T) -> T:
        self.db.add(obj)
        self.db.flush()
        return obj

    def at(self, day: dt.date, hour: int, minute: int = 0) -> dt.datetime:
        """A local wall-clock time in Santo Domingo, as a UTC timestamp."""
        return dt.datetime.combine(day, dt.time(hour, minute), tzinfo=self.zone).astimezone(dt.UTC)

    def event(
        self,
        lease: Lease | None,
        event_type: str,
        actor: ActorType,
        when: dt.datetime,
        **payload: Any,
    ) -> None:
        self.add(
            TimelineEvent(
                organization_id=self.org.id,
                lease_id=lease.id if lease else None,
                unit_id=lease.unit_id if lease else None,
                event_type=event_type,
                actor_type=actor,
                payload=payload,
                occurred_at=when,
                created_at=when,
            )
        )

    def notice(self, lease: Lease, template: str, when: dt.datetime, **params: str) -> None:
        """A notice the owner already sent from their own WhatsApp, with the catalog's text."""
        to = recipient_for_lease(self.db, lease)
        message = Message(
            organization_id=self.org.id,
            lease_id=lease.id,
            tenant_id=lease.tenant_id,
            channel=MessageChannel.ASSISTED,
            direction=MessageDirection.OUTBOUND,
            kind=MessageKind.COLLECTION_REMINDER,
            contact_phone=to.phone,
            content_type=MessageContentType.TEXT,
            payload={
                "template_key": template,
                "template": {"params": lease_params(self.db, to)},
                "assisted": params,
            },
            status=MessageStatus.SENT,
            sent_at=when,
            status_updated_at=when,
            created_at=when,
            updated_at=when,
        )
        message.body = assisted_text(self.db, message, to)
        self.add(message)
        self.event(
            lease,
            "notice.sent_by_owner",
            ActorType.OWNER,
            when,
            message_id=str(message.id),
            kind=MessageKind.COLLECTION_REMINDER.value,
            template=template,
        )

    def attach(
        self,
        lease: Lease,
        type_: DocumentType,
        filename: str,
        when: dt.datetime,
        *lines: str,
        payment: Payment | None = None,
        note: str | None = None,
    ) -> None:
        document_id = uuid.uuid4()
        key = f"{organization_prefix(self.org.id)}/documents/{document_id}.pdf"
        get_storage().save(key, _pdf(*lines), PDF)
        self.add(
            Document(
                id=document_id,
                organization_id=self.org.id,
                lease_id=lease.id,
                type=type_,
                payment_id=payment.id if payment else None,
                note=note,
                file_key=key,
                original_filename=filename,
                content_type=PDF,
                uploaded_by_user_id=self.owner.id,
                uploaded_at=when,
                created_at=when,
            )
        )
        self.event(
            lease,
            "attachment.added",
            ActorType.OWNER,
            when,
            attachment_id=str(document_id),
            type=type_.value,
            payment_id=str(payment.id) if payment else None,
        )

    def unit_name(self, unit: Unit) -> str:
        building = self.db.get(Building, unit.building_id)
        assert building is not None
        return unit_label(unit, building)

    def charge(self, lease: Lease, period: str, when: dt.datetime | None = None) -> LedgerEntry:
        when = when or self.at(due_date(period, lease.due_day) - dt.timedelta(days=7), 9)
        entry = self.add(
            LedgerEntry(
                organization_id=self.org.id,
                lease_id=lease.id,
                type=LedgerEntryType.CHARGE,
                amount=lease.rent_amount,
                period=period,
                reference=f"Renta {period}",
                created_at=when,
            )
        )
        self.event(
            lease,
            "charge.posted",
            ActorType.SYSTEM,
            when,
            period=period,
            amount=str(lease.rent_amount),
        )
        return entry

    def payment(
        self,
        lease: Lease,
        period: str,
        amount: Decimal,
        paid_on: dt.date,
        method: PaymentMethod,
        recorded_at: dt.datetime,
    ) -> Payment:
        """ "Registrar pago": confirmed at once, because the owner recorded it."""
        reference = None if method == PaymentMethod.CASH else f"{uuid.uuid4().int % 10**10:010d}"
        payment = self.add(
            Payment(
                organization_id=self.org.id,
                lease_id=lease.id,
                amount=amount,
                paid_on=paid_on,
                method=method,
                reference=reference,
                status=PaymentStatus.CONFIRMED,
                source=PaymentSource.OWNER_RECORDED,
                confirmed_by_user_id=self.owner.id,
                confirmed_at=recorded_at,
                created_at=recorded_at,
                updated_at=recorded_at,
            )
        )
        self.add(
            LedgerEntry(
                organization_id=self.org.id,
                lease_id=lease.id,
                payment_id=payment.id,
                type=LedgerEntryType.PAYMENT,
                amount=-amount,
                period=period,
                reference=f"Pago {period}",
                created_at=recorded_at,
            )
        )
        self.event(
            lease,
            "payment.recorded",
            ActorType.OWNER,
            recorded_at,
            payment_id=str(payment.id),
            amount=str(amount),
            paid_on=paid_on.isoformat(),
            method=method.value,
            reference=reference,
        )
        self._confirmed.append(payment)
        return payment

    def rent_payment(self, lease: Lease, period: str, method: PaymentMethod) -> Payment:
        """The whole rent, the day before it was due."""
        paid_on = min(
            due_date(period, lease.due_day) - dt.timedelta(days=1),
            self.today - dt.timedelta(days=1),
        )
        when = self.at(paid_on, 18)
        return self.payment(lease, period, lease.rent_amount, paid_on, method, when)

    def recorded_twice(self, lease: Lease, period: str, original: Payment) -> None:
        """ "Anular pago": the second one stays in the history, with its contrary movement."""
        assert original.confirmed_at and original.method and original.paid_on
        reason = "Lo registré dos veces."
        when = original.confirmed_at + dt.timedelta(minutes=2)
        payment = self.payment(
            lease, period, original.amount, original.paid_on, original.method, when
        )
        self._confirmed.remove(payment)  # no receipt for it
        voided_at = when + dt.timedelta(minutes=5)
        payment.status = PaymentStatus.VOIDED
        payment.voided_at = payment.updated_at = voided_at
        payment.voided_by_user_id = self.owner.id
        payment.void_reason = reason
        self.add(
            LedgerEntry(
                organization_id=self.org.id,
                lease_id=lease.id,
                payment_id=payment.id,
                type=LedgerEntryType.ADJUSTMENT,
                amount=payment.amount,
                period=period,
                reference=f"Anulación del pago {period}",
                created_at=voided_at,
            )
        )
        self.event(
            lease,
            "payment.voided",
            ActorType.OWNER,
            voided_at,
            payment_id=str(payment.id),
            amount=str(payment.amount),
            reason=reason,
        )

    def issue_receipts(self) -> None:
        """Number receipts in the order payments were confirmed, as production would."""
        number = self.org.next_receipt_number
        for payment in sorted(self._confirmed, key=lambda p: (p.confirmed_at, str(p.id))):
            issued_at = payment.confirmed_at
            receipt = self.add(
                Receipt(
                    organization_id=self.org.id,
                    payment_id=payment.id,
                    number=number,
                    pdf_key=f"demo/receipts/recibo-{number:05d}.pdf",
                    issued_at=issued_at,
                    created_at=issued_at,
                )
            )
            lease = self.db.get(Lease, payment.lease_id)
            self.event(
                lease,
                "receipt.issued",
                ActorType.SYSTEM,
                issued_at,
                receipt_id=str(receipt.id),
                number=number,
            )
            number += 1
        self.org.next_receipt_number = number
        self.db.flush()

    def rule_set(self, name: str, preset: RulePreset, *, is_default: bool) -> RuleSet:
        return self.add(
            RuleSet(
                organization_id=self.org.id,
                name=name,
                template=preset.template,
                is_default=is_default,
                grace_days=preset.grace_days,
                late_fee_type=preset.late_fee_type,
                late_fee_value=preset.late_fee_value,
                late_fee_frequency=preset.late_fee_frequency,
                late_fee_cap_percent=preset.late_fee_cap_percent,
                escalation_days=preset.escalation_days,
                max_reminders_per_day=preset.max_reminders_per_day,
                max_reminders_per_week=preset.max_reminders_per_week,
                max_extension_days=preset.max_extension_days,
                max_extensions_per_year=preset.max_extensions_per_year,
                contact_start=preset.contact_start,
                contact_end=preset.contact_end,
                contact_days=list(preset.contact_days),
                reminder_sequence=preset.reminder_sequence_json(),
            )
        )

    # -- the demo ----------------------------------------------------------------------------

    def build(self) -> DemoResult:
        today = self.today
        # Assisted, like every organization in v1. The tenants write to Carmen's own number.
        self.org = self.add(Organization(name="Inversiones Rodríguez"))
        self.owner = self.add(
            User(
                organization_id=self.org.id,
                email=DEMO_OWNER_EMAIL,
                full_name="Carmen Rodríguez",
                whatsapp_phone="+18095550100",
                role=UserRole.OWNER,
            )
        )
        self.add(
            AssistantProfile(
                organization_id=self.org.id, display_name="Lucía", tone=AssistantTone.CORDIAL
            )
        )
        standard = PRESETS[RuleTemplate.STANDARD]
        # Leases without rule_set_id use the organization's default rule set.
        self.rule_set("Estándar", standard, is_default=True)
        flexible_rules = self.rule_set("Flexible", PRESETS[RuleTemplate.FLEXIBLE], is_default=False)
        self.add(
            BankAccount(
                organization_id=self.org.id,
                bank_name="Banco Popular",
                account_type=AccountType.SAVINGS,
                account_number="7801234567",
                holder_name="Carmen Rodríguez",
                alias="Popular ahorros",
            )
        )

        buildings = {
            key: self.add(
                Building(organization_id=self.org.id, name=name, type=type_, address=address)
            )
            for key, (name, type_, address) in _BUILDINGS.items()
        }
        units = {
            (b, code): self.add(
                Unit(organization_id=self.org.id, building_id=buildings[b].id, code=code)
            )
            for b, code in _UNITS
        }

        result = DemoResult(
            organization_id=self.org.id,
            owner_id=self.owner.id,
            vacant_unit_id=units[("mirador", "401")].id,
        )

        for spec in _TENANTS:
            lease = self._tenant_with_lease(
                spec,
                units[(spec.building, spec.unit)],
                flexible_rules if spec.flexible_rules else None,
            )
            result.leases[lease.id] = spec.scenario
            if spec.previous_balance is not None:
                self._added_this_month(lease, spec.previous_balance)
                continue

            if spec.due_offset is None:
                current_period = period_of(today)
            else:
                current_period = period_of(today + dt.timedelta(days=spec.due_offset))

            period = period_of(lease.start_date)
            methods = [PaymentMethod.TRANSFER, PaymentMethod.DEPOSIT, PaymentMethod.CASH]
            last: Payment | None = None
            while period <= current_period:
                self.charge(lease, period)
                if spec.scenario == Scenario.PAID or period != current_period:
                    last = self.rent_payment(lease, period, methods[0])
                methods.append(methods.pop(0))
                period = add_months(period, 1)
            if spec.recorded_twice:
                assert last is not None
                self.recorded_twice(lease, current_period, last)

            self._scenario_details(spec, lease, current_period, standard)

        result.former_lease_id = self._former_tenant(units[(_FORMER.building, _FORMER.unit)]).id
        self.issue_receipts()
        return result

    def _added_at(self) -> dt.datetime:
        """When a tenant with an old contract was added: this month, two days ago if possible."""
        first = self.today.replace(day=1)
        return self.at(max(first, self.today - dt.timedelta(days=2)), 8)

    def _added_this_month(self, lease: Lease, previous: Decimal) -> None:
        """The two questions: "¿Te debe algo de antes?" and "¿Este mes ya está pagado?"."""
        when = self._added_at()
        period = lease.billed_from
        due_on = due_date(add_months(period, -1), lease.due_day)
        self.add(
            LedgerEntry(
                organization_id=self.org.id,
                lease_id=lease.id,
                type=LedgerEntryType.ADJUSTMENT,
                amount=previous,
                period=period_of(due_on),
                due_on=due_on,
                reference=PREVIOUS_BALANCE,
                reason=PREVIOUS_BALANCE,
                created_by_user_id=self.owner.id,
                created_at=when,
            )
        )
        self.event(
            lease,
            "previous_balance.added",
            ActorType.OWNER,
            when,
            amount=str(previous),
            due_on=due_on.isoformat(),
        )
        charge = self.charge(lease, period, when)
        payment = self.add(
            Payment(
                organization_id=self.org.id,
                lease_id=lease.id,
                amount=lease.rent_amount,
                status=PaymentStatus.CONFIRMED,
                source=PaymentSource.BEFORE_APP,
                confirmed_by_user_id=self.owner.id,
                confirmed_at=when,
                created_at=when,
                updated_at=when,
            )
        )
        self.add(
            LedgerEntry(
                organization_id=self.org.id,
                lease_id=lease.id,
                payment_id=payment.id,
                type=LedgerEntryType.PAYMENT,
                amount=-payment.amount,
                period=period,
                applies_to_entry_id=charge.id,
                reference=f"Pago {period}",
                created_at=when,
            )
        )
        self.event(
            lease,
            "payment.recorded",
            ActorType.OWNER,
            when,
            payment_id=str(payment.id),
            amount=str(payment.amount),
            paid_on=None,
            method=None,
            period=period,
            before_app=True,
        )

    def _former_tenant(self, unit: Unit) -> Lease:
        """Everything paid, and gone on the last day of last month."""
        lease = self._tenant_with_lease(_FORMER, unit, None)
        contract_end_date = lease.end_date
        moved_out_on = self.today.replace(day=1) - dt.timedelta(days=1)
        period = period_of(lease.start_date)
        while period <= period_of(moved_out_on):
            self.charge(lease, period)
            self.rent_payment(lease, period, PaymentMethod.TRANSFER)
            period = add_months(period, 1)
        lease.is_active = False
        lease.end_date = moved_out_on
        self.event(
            lease,
            "lease.unlinked",
            ActorType.OWNER,
            self.at(moved_out_on, 17),
            moved_out_on=moved_out_on.isoformat(),
            contract_end_date=contract_end_date.isoformat() if contract_end_date else None,
            credit_in_favour="0.00",
        )
        return lease

    def _tenant_with_lease(
        self,
        spec: _TenantSpec,
        unit: Unit,
        rule_set: RuleSet | None,
    ) -> Lease:
        tenant = self.add(
            Tenant(organization_id=self.org.id, full_name=spec.name, phone=spec.phone)
        )
        if spec.due_offset is None:
            assert spec.due_day is not None
            due_day = spec.due_day
        else:
            due_day = (self.today + dt.timedelta(days=spec.due_offset)).day
        # A contract about to end started a year ago; the others, a few months ago.
        months = HISTORY_MONTHS if spec.ends_in is None else 11
        if spec.previous_balance is not None:
            months = 24
        start = due_date(add_months(period_of(self.today), -months), 1)
        end: dt.date | None = add_years(start, 1)
        signed_at = self.at(start - dt.timedelta(days=10), 11)
        billed_from = period_of(start)
        if spec.previous_balance is not None:  # renewed without a date
            end, signed_at, billed_from = None, self._added_at(), period_of(self.today)
        if spec.ends_in is not None:
            end = self.today + dt.timedelta(days=spec.ends_in)
        lease = self.add(
            Lease(
                organization_id=self.org.id,
                unit_id=unit.id,
                tenant_id=tenant.id,
                rule_set_id=rule_set.id if rule_set else None,
                rent_amount=spec.rent,
                due_day=due_day,
                deposit_amount=spec.rent * 2,
                late_fee_agreed=True,
                start_date=start,
                end_date=end,
                billed_from=billed_from,
                is_active=True,
            )
        )
        self.event(
            lease, "lease.created", ActorType.OWNER, signed_at, rent=str(spec.rent), due_day=due_day
        )
        self.add(
            ConsentRecord(
                organization_id=self.org.id,
                lease_id=lease.id,
                tenant_id=tenant.id,
                method=ConsentMethod.CONTRACT_CLAUSE,
                evidence=(
                    "Cláusula 12: el inquilino acepta recibir recordatorios de pago y recibos "
                    "por WhatsApp. Puede pedir en cualquier momento no recibirlos más."
                ),
                granted_at=signed_at,
            )
        )
        self.event(
            lease,
            "consent.granted",
            ActorType.OWNER,
            signed_at,
            method=ConsentMethod.CONTRACT_CLAUSE.value,
        )
        self.attach(
            lease,
            DocumentType.LEASE_CONTRACT,
            f"Contrato {unit.code} - {spec.name}.pdf",
            signed_at,
            "Contrato de alquiler (datos de prueba)",
            f"{self.unit_name(unit)}: {spec.name}",
            f"Renta: {format_dop(spec.rent)}",
        )
        return lease

    def _scenario_details(
        self,
        spec: _TenantSpec,
        lease: Lease,
        period: str,
        standard: RulePreset,
    ) -> None:
        today = self.today
        due = due_date(period, lease.due_day)
        unit = self.db.get(Unit, lease.unit_id)
        assert unit is not None
        debt = debt_text(self.unit_name(unit), lease.rent_amount, partial=False)

        if spec.scenario == Scenario.PARTIAL:
            yesterday = today - dt.timedelta(days=1)
            recorded_at = self.at(yesterday, 16, 40)
            payment = self.payment(
                lease,
                period,
                lease.rent_amount / 2,
                yesterday,
                PaymentMethod.TRANSFER,
                recorded_at,
            )
            self.attach(
                lease,
                DocumentType.RECEIPT,
                "Comprobante de transferencia.pdf",
                recorded_at + dt.timedelta(minutes=1),
                "Comprobante de transferencia (datos de prueba)",
                f"{spec.name}: {format_dop(payment.amount)}",
                payment=payment,
                note="Me lo mandó por WhatsApp.",
            )

        elif spec.scenario == Scenario.PROMISE:
            reminder_at = self.at(due + dt.timedelta(days=1), 9)
            self.notice(
                lease,
                "aviso_gracia_mora",
                reminder_at,
                deuda=debt,
                fecha=format_long_date(due),
                hasta=format_long_date(due + dt.timedelta(days=standard.grace_days)),
            )
            agreed_at = reminder_at + dt.timedelta(hours=2)
            note = "Me escribió que cobra ese día."
            promise = self.add(
                PaymentPromise(
                    organization_id=self.org.id,
                    lease_id=lease.id,
                    promised_date=today,
                    note=note,
                    created_by=PromiseCreator.OWNER,
                    created_at=agreed_at,
                    updated_at=agreed_at,
                )
            )
            self.event(
                lease,
                "promise.created",
                ActorType.OWNER,
                agreed_at,
                promise_id=str(promise.id),
                promised_date=today.isoformat(),
                note=note,
            )

        elif spec.scenario == Scenario.OVERDUE:
            fee_at = self.at(due + dt.timedelta(days=standard.grace_days + 1), 8)
            fee = late_fee_for_charge(
                rent_amount=lease.rent_amount,
                due_on=due,
                rules=LateFeeRules(
                    grace_days=standard.grace_days,
                    fee_type=standard.late_fee_type,
                    value=standard.late_fee_value,
                    frequency=standard.late_fee_frequency,
                    cap_percent=standard.late_fee_cap_percent,
                ),
                agreed=lease.late_fee_agreed,
                as_of=today,
            )
            self.add(
                LedgerEntry(
                    organization_id=self.org.id,
                    lease_id=lease.id,
                    type=LedgerEntryType.LATE_FEE,
                    amount=fee,
                    period=period,
                    reference=f"Mora {period}",
                    created_at=fee_at,
                )
            )
            self.event(
                lease, "late_fee.posted", ActorType.SYSTEM, fee_at, period=period, amount=str(fee)
            )
            owed = format_dop(lease.rent_amount + fee)
            for days in (4, 8):
                self.notice(
                    lease,
                    "aviso_firme",
                    self.at(due + dt.timedelta(days=days), 9),
                    dias=format_days(days),
                    monto=owed,
                )


def add_years(day: dt.date, years: int) -> dt.date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February
        return day.replace(year=day.year + years, day=28)


def seed_demo(db: Session, today: dt.date) -> DemoResult:
    """Create the demo organization. The caller commits."""
    if db.scalar(select(User.id).where(User.email == DEMO_OWNER_EMAIL)) is not None:
        raise DemoAlreadySeededError(
            f"Demo data already exists ({DEMO_OWNER_EMAIL}); use --reset to recreate it."
        )
    return _Builder(db, today).build()


def demo_organization_id(db: Session) -> uuid.UUID | None:
    return db.scalar(select(User.organization_id).where(User.email == DEMO_OWNER_EMAIL))
