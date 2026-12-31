"""Minimal builders for model tests. Each helper adds and flushes, so ids are available."""

import datetime as dt
import itertools
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.domain.periods import period_of
from app.domain.rule_templates import PRESETS, RuleTemplate
from app.models import (
    Building,
    Lease,
    LedgerEntry,
    Organization,
    Payment,
    RuleSet,
    Tenant,
    TimelineEvent,
    Unit,
    User,
)
from app.models.enums import (
    ActorType,
    LedgerEntryType,
    NoticeChannel,
    PaymentMethod,
    PaymentSource,
    PropertyType,
)

_counter = itertools.count(1)


def _next() -> int:
    return next(_counter)


def add[T](db: Session, obj: T) -> T:
    db.add(obj)
    db.flush()
    return obj


def make_org(
    db: Session,
    name: str = "Organización de prueba",
    notice_channel: NoticeChannel = NoticeChannel.AUTOMATIC,
) -> Organization:
    """Automatic notices unless the test is about assisted mode (the real default)."""
    return add(db, Organization(name=f"{name} {_next()}", notice_channel=notice_channel))


def make_user(db: Session, org: Organization, **kwargs: Any) -> User:
    n = _next()
    return add(
        db,
        User(
            organization_id=org.id,
            email=kwargs.pop("email", f"owner{n}@example.com"),
            full_name=kwargs.pop("full_name", f"Propietario {n}"),
            **kwargs,
        ),
    )


def make_building(db: Session, org: Organization, **kwargs: Any) -> Building:
    values = {"name": f"Residencial {_next()}", "type": PropertyType.APARTMENTS, **kwargs}
    return add(db, Building(organization_id=org.id, **values))


def make_unit(db: Session, org: Organization, **kwargs: Any) -> Unit:
    building_id = kwargs.pop("building_id", None) or make_building(db, org).id
    code = kwargs.pop("code", f"U{_next()}")
    return add(db, Unit(organization_id=org.id, building_id=building_id, code=code, **kwargs))


def make_tenant(db: Session, org: Organization, **kwargs: Any) -> Tenant:
    n = _next()
    return add(
        db,
        Tenant(
            organization_id=org.id,
            full_name=kwargs.pop("full_name", f"Inquilino {n}"),
            phone=kwargs.pop("phone", f"+1809{n:07d}"),
            **kwargs,
        ),
    )


def make_lease(db: Session, org: Organization, **kwargs: Any) -> Lease:
    unit_id = kwargs.pop("unit_id", None) or make_unit(db, org).id
    tenant_id = kwargs.pop("tenant_id", None) or make_tenant(db, org).id
    start_date = kwargs.pop("start_date", dt.date(2026, 1, 1))
    return add(
        db,
        Lease(
            organization_id=kwargs.pop("organization_id", org.id),
            unit_id=unit_id,
            tenant_id=tenant_id,
            rent_amount=kwargs.pop("rent_amount", Decimal("25000.00")),
            due_day=kwargs.pop("due_day", 1),
            start_date=start_date,
            billed_from=kwargs.pop("billed_from", period_of(start_date)),
            **kwargs,
        ),
    )


def make_charge(db: Session, lease: Lease, period: str = "2026-11", **kwargs: Any) -> LedgerEntry:
    return add(
        db,
        LedgerEntry(
            organization_id=lease.organization_id,
            lease_id=lease.id,
            type=kwargs.pop("type", LedgerEntryType.CHARGE),
            amount=kwargs.pop("amount", lease.rent_amount),
            period=period,
            **kwargs,
        ),
    )


def make_payment(db: Session, lease: Lease, **kwargs: Any) -> Payment:
    return add(
        db,
        Payment(
            organization_id=lease.organization_id,
            lease_id=lease.id,
            amount=kwargs.pop("amount", lease.rent_amount),
            paid_on=kwargs.pop("paid_on", dt.date(2026, 11, 1)),
            source=kwargs.pop("source", PaymentSource.OWNER_RECORDED),
            method=kwargs.pop("method", PaymentMethod.CASH),
            **kwargs,
        ),
    )


def make_event(db: Session, lease: Lease, event_type: str = "test.event") -> TimelineEvent:
    return add(
        db,
        TimelineEvent(
            organization_id=lease.organization_id,
            lease_id=lease.id,
            unit_id=lease.unit_id,
            event_type=event_type,
            actor_type=ActorType.SYSTEM,
            payload={"n": _next()},
        ),
    )


def make_rule_set(
    db: Session, org: Organization, template: RuleTemplate = RuleTemplate.STANDARD, **kwargs: Any
) -> RuleSet:
    preset = PRESETS[template]
    values: dict[str, Any] = {
        "name": f"Reglas {_next()}",
        "template": template,
        "grace_days": preset.grace_days,
        "late_fee_type": preset.late_fee_type,
        "late_fee_value": preset.late_fee_value,
        "late_fee_frequency": preset.late_fee_frequency,
        "late_fee_cap_percent": preset.late_fee_cap_percent,
        "escalation_days": preset.escalation_days,
        "max_reminders_per_day": preset.max_reminders_per_day,
        "max_reminders_per_week": preset.max_reminders_per_week,
        "max_extension_days": preset.max_extension_days,
        "max_extensions_per_year": preset.max_extensions_per_year,
        "reminder_sequence": preset.reminder_sequence_json(),
    }
    values.update(kwargs)
    return add(db, RuleSet(organization_id=org.id, **values))
