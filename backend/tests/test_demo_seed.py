"""The demo data loads on any date and shows each tenant state it promises."""

import datetime as dt
from collections import Counter
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.demo import DemoAlreadySeededError, Scenario, seed_demo
from app.domain.media import check_receipt_file
from app.domain.periods import due_date, period_of
from app.domain.rule_templates import PRESETS, RuleTemplate
from app.domain.visible_status import VisibleState
from app.jobs.runner import registered
from app.models import (
    Building,
    Document,
    InboxItem,
    Lease,
    LedgerEntry,
    Message,
    Organization,
    Payment,
    PaymentPromise,
    Receipt,
    Tenant,
    Unit,
)
from app.models.enums import (
    LedgerEntryType,
    MessageChannel,
    NoticeChannel,
    PaymentMethod,
    PaymentSource,
    PaymentStatus,
    PromiseStatus,
)
from app.services.collections import load_month
from app.services.lease_state import load_lease_state
from app.services.storage import LocalStorage

GRACE_DAYS = PRESETS[RuleTemplate.STANDARD].grace_days


def count(db: Session, model, org_id) -> int:
    return db.scalar(select(func.count()).select_from(model).where(model.organization_id == org_id))


def balance(db: Session, lease_id) -> Decimal:
    return db.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount), 0)).where(
            LedgerEntry.lease_id == lease_id
        )
    )


def unpaid_due_date(db: Session, lease: Lease) -> dt.date:
    """Due date of the most recent rent charge (the one still owed in these scenarios)."""
    period = db.scalar(
        select(func.max(LedgerEntry.period)).where(
            LedgerEntry.lease_id == lease.id, LedgerEntry.type == LedgerEntryType.CHARGE
        )
    )
    return due_date(period, lease.due_day)


# Mid-month, first and last days of a month, end of February and a year change.
DATES = [
    dt.date(2026, 11, 17),
    dt.date(2026, 3, 1),
    dt.date(2026, 1, 31),
    dt.date(2028, 2, 29),
    dt.date(2026, 12, 30),
]


@pytest.mark.parametrize("today", DATES, ids=str)
def test_demo_has_the_promised_shape(db_session: Session, today: dt.date) -> None:
    result = seed_demo(db_session, today)
    org_id = result.organization_id

    types = db_session.scalars(select(Building.type).where(Building.organization_id == org_id))
    assert Counter(types) == {"apartments": 2, "houses": 1, "single_house": 1}
    assert count(db_session, Unit, org_id) == 10
    assert count(db_session, Tenant, org_id) == 9
    active = db_session.scalars(
        select(Lease).where(Lease.organization_id == org_id, Lease.is_active)
    ).all()
    assert len(active) == 8
    assert result.vacant_unit_id not in {lease.unit_id for lease in active}
    assert sorted(result.leases.values()) == sorted(
        [
            Scenario.PAID,
            Scenario.PAID,
            Scenario.PAID,
            Scenario.PREVIOUS,
            Scenario.PARTIAL,
            Scenario.PROMISE,
            Scenario.UPCOMING,
            Scenario.OVERDUE,
        ]
    )


@pytest.mark.parametrize("today", DATES, ids=str)
def test_each_tenant_is_in_its_scenario(db_session: Session, today: dt.date) -> None:
    result = seed_demo(db_session, today)

    for lease_id, scenario in result.leases.items():
        lease = db_session.get(Lease, lease_id)
        owed = balance(db_session, lease_id)
        visible = load_lease_state(db_session, lease, today, "America/Santo_Domingo").visible
        promise = db_session.scalar(
            select(PaymentPromise).where(
                PaymentPromise.lease_id == lease_id,
                PaymentPromise.status == PromiseStatus.ACTIVE,
            )
        )

        if scenario == Scenario.PAID:
            assert owed == 0 and promise is None
            assert visible.state == VisibleState.UP_TO_DATE
        elif scenario == Scenario.PARTIAL:
            assert owed == lease.rent_amount / 2 and promise is None
            assert visible.state == VisibleState.PENDING and visible.in_grace
            assert visible.detail.startswith("faltan RD$14,000 · en gracia hasta")
        elif scenario == Scenario.PROMISE:
            assert owed > 0
            assert promise is not None and promise.promised_date == today
            assert (visible.state, visible.detail) == (VisibleState.PENDING, "acordó pagar hoy")
            assert unpaid_due_date(db_session, lease) < today
        elif scenario == Scenario.UPCOMING:
            assert owed == lease.rent_amount and promise is None
            assert visible.state == VisibleState.PENDING
            assert lease.end_date == today + dt.timedelta(days=20)
            assert unpaid_due_date(db_session, lease) > today
        elif scenario == Scenario.OVERDUE:
            assert owed > lease.rent_amount  # rent plus late fee
            assert promise is None and visible.state == VisibleState.OVERDUE
            assert unpaid_due_date(db_session, lease) + dt.timedelta(days=GRACE_DAYS) < today
        elif scenario == Scenario.PREVIOUS:
            assert owed == Decimal("6000.00") and lease.billed_from == period_of(today)
            assert visible.state == VisibleState.OVERDUE


@pytest.mark.parametrize("today", DATES, ids=str)
def test_the_former_tenant_left_owing_nothing(db_session: Session, today: dt.date) -> None:
    result = seed_demo(db_session, today)
    former = db_session.get(Lease, result.former_lease_id)
    assert former.is_active is False and former.unit_id == result.vacant_unit_id
    assert former.end_date == today.replace(day=1) - dt.timedelta(days=1)
    assert balance(db_session, former.id) == 0


def test_the_daily_job_only_adds_what_is_missing(db_session: Session, freeze_time) -> None:
    today = dt.date(2026, 12, 26)
    freeze_time(dt.datetime.combine(today, dt.time(14), tzinfo=dt.UTC))
    result = seed_demo(db_session, today)
    before = count(db_session, LedgerEntry, result.organization_id)
    registered("post_rent_charges")(db_session)
    assert count(db_session, LedgerEntry, result.organization_id) == before


def test_the_example_report_of_december(db_session: Session, freeze_time) -> None:
    """The numbers the owner approved for the PDF."""
    today = dt.date(2026, 12, 26)
    freeze_time(dt.datetime.combine(today, dt.time(14), tzinfo=dt.UTC))
    org = db_session.get(Organization, seed_demo(db_session, today).organization_id)
    month = load_month(db_session, org)
    shown = (month.rent.expected, month.rent.collected, month.rent.outstanding)
    assert shown == (222_000, 119_000, 103_000) and month.rent.adjusted == 0
    assert (month.received, month.other_debt) == (76_000, 7_500)


def test_receipts_are_numbered_without_gaps(db_session: Session) -> None:
    result = seed_demo(db_session, dt.date(2026, 11, 17))
    org = db_session.get(Organization, result.organization_id)

    numbers = db_session.scalars(
        select(Receipt.number).where(Receipt.organization_id == org.id).order_by(Receipt.number)
    ).all()
    confirmed = db_session.scalar(
        select(func.count()).where(
            Payment.organization_id == org.id,
            Payment.status == PaymentStatus.CONFIRMED,
            Payment.source != PaymentSource.BEFORE_APP,
        )
    )

    assert numbers == list(range(1, confirmed + 1))
    assert org.next_receipt_number == confirmed + 1


def test_nothing_in_the_demo_belongs_to_what_v1_turned_off(
    db_session: Session, storage: LocalStorage
) -> None:
    result = seed_demo(db_session, dt.date(2026, 11, 17))
    org_id = result.organization_id
    assert db_session.get(Organization, org_id).notice_channel == NoticeChannel.ASSISTED
    assert count(db_session, InboxItem, org_id) == 0

    payments = db_session.scalars(select(Payment).where(Payment.organization_id == org_id)).all()
    assert {p.source for p in payments} == {
        PaymentSource.OWNER_RECORDED,
        PaymentSource.BEFORE_APP,
    }
    assert {p.method for p in payments} >= {PaymentMethod.TRANSFER, PaymentMethod.CASH}
    (voided,) = [p for p in payments if p.status == PaymentStatus.VOIDED]
    assert voided.void_reason and len(payments) > 1

    messages = db_session.scalars(select(Message).where(Message.organization_id == org_id)).all()
    assert len(messages) == 3
    for message in messages:
        assert message.channel == MessageChannel.ASSISTED
        assert "Te escribe Carmen, de Inversiones Rodríguez." in message.body
        assert "Lucía" not in message.body and "Banco Popular" in message.body

    files = db_session.scalars(select(Document).where(Document.organization_id == org_id)).all()
    assert len(files) == 10 and len([f for f in files if f.payment_id]) == 1
    for file in files:
        assert check_receipt_file(storage.read(file.file_key), file.content_type).accepted


def test_demo_cannot_be_loaded_twice(db_session: Session) -> None:
    seed_demo(db_session, dt.date(2026, 11, 17))
    with pytest.raises(DemoAlreadySeededError):
        seed_demo(db_session, dt.date(2026, 11, 17))
