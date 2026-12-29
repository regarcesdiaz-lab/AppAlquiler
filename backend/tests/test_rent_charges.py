"""The monthly charge: from the month the tenant is added until the owner unlinks them."""

import datetime as dt
import uuid
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.jobs import daily
from app.jobs.runner import registered, schedule
from app.models import Lease, LedgerEntry, Payment, TimelineEvent
from app.models.enums import LedgerEntryType, PaymentSource
from tests.api_utils import Owner, make_owner, ok, record_payment, tenant_payload
from tests.factories import make_charge, make_lease, make_rule_set

SD = ZoneInfo("America/Santo_Domingo")
OLD = {"start_date": "2024-03-01", "end_date": None}


def at(year: int, month: int, day: int, hour: int = 10, minute: int = 0) -> dt.datetime:
    return dt.datetime(year, month, day, hour, minute, tzinfo=SD)


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(at(2026, 12, 26))
    owner = make_owner(db_session)
    make_rule_set(db_session, owner.org, is_default=True)
    db_session.commit()
    return owner


def add_tenant(client: TestClient, owner: Owner, **data):
    house = {"name": f"Casa {uuid.uuid4().hex[:6]}", "type": "single_house", "address": "Naco"}
    made = ok(client, "POST", "/v1/properties", owner.headers, json=house).json()
    path = f"/v1/properties/{made['id']}/tenants"
    return client.post(path, headers=owner.headers, json=tenant_payload(**data))


def added(client: TestClient, db: Session, owner: Owner, **data) -> Lease:
    response = add_tenant(client, owner, **data)
    assert response.status_code == 201, response.text
    return db.get(Lease, uuid.UUID(response.json()["lease"]["id"]))


def entries(db: Session, lease: Lease) -> list[tuple[str, str, Decimal]]:
    rows = db.scalars(
        select(LedgerEntry).where(LedgerEntry.lease_id == lease.id).order_by(LedgerEntry.period)
    ).all()
    order = {"adjustment": 0, "charge": 1, "payment": 2}
    return sorted(
        ((e.period, e.type.value, e.amount) for e in rows), key=lambda e: (e[0], order[e[1]])
    )


def periods(db: Session, lease: Lease) -> list[str]:
    return [p for p, kind, _ in entries(db, lease) if kind == "charge"]


def run(db: Session) -> None:
    schedule(db, "post_rent_charges")
    db.commit()


def status(client: TestClient, owner: Owner, lease: Lease) -> dict:
    return ok(client, "GET", f"/v1/leases/{lease.id}", owner.headers).json()["status"]


# -- agregar a quien ya vivía ahí --------------------------------------------------------------


def test_a_contract_from_2024_is_charged_from_the_month_it_is_added(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    lease = added(client, db_session, owner, **OLD)
    assert lease.billed_from == "2026-12"
    assert entries(db_session, lease) == [("2026-12", "charge", 22_000)]
    run(db_session)
    assert periods(db_session, lease) == ["2026-12"]


def test_what_they_owed_before_is_one_movement_with_its_date(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    before = {"amount": "44000", "due_on": "2026-10-05"}
    lease = added(client, db_session, owner, **OLD, previous_balance=before)
    (previous, _) = db_session.scalars(
        select(LedgerEntry).where(LedgerEntry.lease_id == lease.id).order_by(LedgerEntry.period)
    ).all()
    assert (previous.type, previous.amount) == (LedgerEntryType.ADJUSTMENT, 44_000)
    assert (previous.reference, previous.due_on) == ("Balance anterior", dt.date(2026, 10, 5))
    shown = status(client, owner, lease)
    assert (shown["label"], shown["days_late"]) == ("Atrasado", 82)
    assert Decimal(shown["amount_due"]) == 66_000
    assert periods(db_session, lease) == ["2026-12"]


def test_without_a_date_it_was_due_the_month_before(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    lease = added(client, db_session, owner, **OLD, previous_balance={"amount": "100"})
    due = db_session.scalar(
        select(LedgerEntry.due_on).where(
            LedgerEntry.lease_id == lease.id, LedgerEntry.type == LedgerEntryType.ADJUSTMENT
        )
    )
    assert due == dt.date(2026, 11, 5)


@pytest.mark.parametrize("owes_from_before", [False, True])
def test_this_month_already_paid(
    client: TestClient, db_session: Session, owner: Owner, owes_from_before: bool
) -> None:
    """With an older debt too, the payment still covers this month and not the old debt."""
    before = {"previous_balance": {"amount": "6000"}} if owes_from_before else {}
    lease = added(client, db_session, owner, **OLD, current_month_paid=True, **before)
    payment = db_session.scalars(select(Payment).where(Payment.lease_id == lease.id)).one()
    assert (payment.source, payment.paid_on, payment.method) == (
        PaymentSource.BEFORE_APP,
        None,
        None,
    )
    month = ok(client, "GET", "/v1/collections/summary", owner.headers).json()
    assert Decimal(month["collected"]) == 22_000 and Decimal(month["outstanding"]) == 0
    assert Decimal(month["other_debt"]) == (6_000 if owes_from_before else 0)
    (row,) = month["properties"][0]["tenants"]
    assert [p["text"] for p in row["payments"]] == ["Pagado antes de usar la app"]
    assert row["status"]["label"] == ("Atrasado" if owes_from_before else "Al día")


def test_this_month_paid_with_its_date_is_a_normal_payment(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    paid = {"paid_on": "2026-12-03", "method": "transfer"}
    lease = added(
        client, db_session, owner, **OLD, current_month_paid=True, current_month_payment=paid
    )
    payment = db_session.scalars(select(Payment).where(Payment.lease_id == lease.id)).one()
    assert payment.source == PaymentSource.OWNER_RECORDED
    assert payment.paid_on == dt.date(2026, 12, 3)
    month = ok(client, "GET", "/v1/collections/summary", owner.headers).json()
    assert Decimal(month["received"]) == 22_000


# -- the daily job -----------------------------------------------------------------------------


def test_the_job_catches_up_after_days_off_and_never_repeats(
    client: TestClient, db_session: Session, owner: Owner, freeze_time
) -> None:
    lease = added(client, db_session, owner, **OLD)
    freeze_time(at(2027, 2, 9))  # it didn't run on the 1st of January nor of February
    run(db_session)
    run(db_session)
    registered("post_lease_rent")(db_session, str(lease.id))
    assert periods(db_session, lease) == ["2026-12", "2027-01", "2027-02"]
    posted = select(TimelineEvent).where(
        TimelineEvent.lease_id == lease.id, TimelineEvent.event_type == "charge.posted"
    )
    assert len(db_session.scalars(posted).all()) == 3


def test_a_contract_that_has_not_started_is_not_charged(
    client: TestClient, db_session: Session, owner: Owner, freeze_time
) -> None:
    same_month = added(client, db_session, owner, start_date="2026-12-30", end_date=None)
    later = added(
        client, db_session, owner, start_date="2027-02-01", end_date=None, phone="8095550111"
    )
    run(db_session)
    assert periods(db_session, same_month) == periods(db_session, later) == []
    freeze_time(at(2026, 12, 30))
    run(db_session)
    assert (periods(db_session, same_month), periods(db_session, later)) == (["2026-12"], [])
    freeze_time(at(2027, 2, 1))
    run(db_session)
    assert periods(db_session, later) == ["2027-02"]


def test_an_ended_contract_is_not_charged(db_session: Session, owner: Owner) -> None:
    ended = make_lease(db_session, owner.org, is_active=False)
    run(db_session)
    registered("post_lease_rent")(db_session, str(ended.id))  # it ended while the job waited
    assert entries(db_session, ended) == []


def test_a_contract_past_its_end_is_still_charged(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    """It expired three months ago and nobody unlinked the tenant: they still live there."""
    lease = make_lease(db_session, owner.org, end_date=dt.date(2026, 9, 26), billed_from="2026-08")
    run(db_session)
    assert periods(db_session, lease) == ["2026-08", "2026-09", "2026-10", "2026-11", "2026-12"]
    endings = ok(client, "GET", "/v1/home", owner.headers).json()["today"]["leases_ending"]
    assert [e["lease_id"] for e in endings] == [str(lease.id)]


def test_a_tenant_can_be_added_with_an_expired_contract(
    client: TestClient, db_session: Session, owner: Owner, freeze_time
) -> None:
    lease = added(client, db_session, owner, start_date="2024-03-01", end_date="2025-03-01")
    freeze_time(at(2027, 1, 1))
    run(db_session)
    assert periods(db_session, lease) == ["2026-12", "2027-01"]
    assert lease.end_date == dt.date(2025, 3, 1)


def test_a_new_charge_uses_what_was_paid_in_advance(
    client: TestClient, db_session: Session, owner: Owner, freeze_time
) -> None:
    lease = added(client, db_session, owner, **OLD)
    paid = record_payment(client, owner, lease, amount="44000", paid_on="2026-12-26")
    assert paid.status_code == 201, paid.text
    freeze_time(at(2027, 1, 1))
    run(db_session)
    assert status(client, owner, lease)["label"] == "Al día"


def test_one_contract_that_fails_does_not_stop_the_others(
    db_session: Session, owner: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each contract is a job of its own.
    names = []
    monkeypatch.setattr(
        "app.services.charges.schedule", lambda db, name, *args, **kw: names.append((name, args))
    )
    leases = {str(make_lease(db_session, owner.org).id) for _ in range(3)}
    registered("post_rent_charges")(db_session)
    assert {name for name, _ in names} == {"post_lease_rent"}
    assert {args[0] for _, args in names} == leases


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (at(2026, 12, 31, 0, 1), at(2026, 12, 31, 0, 5)),
        (at(2026, 12, 31, 0, 5), at(2027, 1, 1, 0, 5)),
        (at(2026, 12, 31, 23, 59), at(2027, 1, 1, 0, 5)),
    ],
)
def test_the_job_runs_every_night_in_santo_domingo(now: dt.datetime, expected) -> None:
    assert daily.next_run(now.astimezone(dt.UTC)) == expected


def test_the_next_night_is_booked_before_doing_anything(
    monkeypatch: pytest.MonkeyPatch, freeze_time
) -> None:
    freeze_time(at(2026, 12, 31, 0, 5))
    done = []

    class Queue:
        def enqueue_at(self, when, work, **options) -> None:
            done.append(options["job_id"])

    monkeypatch.setattr(daily, "get_queue", Queue)
    monkeypatch.setattr(daily, "run_job", lambda name: done.append(name))
    daily.run_daily()
    assert done == ["daily-2027-01-01", "post_rent_charges"]


def test_a_charge_from_before_is_not_repeated(db_session: Session, owner: Owner) -> None:
    lease = make_lease(db_session, owner.org, billed_from="2026-11")
    make_charge(db_session, lease, period="2026-11")
    run(db_session)
    assert periods(db_session, lease) == ["2026-11", "2026-12"]
