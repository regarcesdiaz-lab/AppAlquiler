""" "Desvincular", "Ajustar balance" and the debts of who already left."""

import datetime as dt
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.jobs.runner import registered, schedule
from app.main import create_app
from app.models import Lease, LedgerEntry, Message, TimelineEvent, Unit
from app.models.enums import LedgerEntryType, MessageStatus
from app.services.account import purge_organization
from app.services.charges import post_lease_rent
from tests.api_utils import (
    Owner,
    Portfolio,
    adjust,
    make_owner,
    make_portfolio,
    ok,
    record_payment,
    tenant_payload,
)
from tests.factories import make_building, make_charge

SD = ZoneInfo("America/Santo_Domingo")


def at(year: int, month: int, day: int) -> dt.datetime:
    return dt.datetime(year, month, day, 10, 0, tzinfo=SD)


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(at(2026, 12, 26))
    return make_owner(db_session)


@pytest.fixture
def p(db_session: Session, owner: Owner) -> Portfolio:
    """María owes December: RD$25,000, due on the 1st."""
    portfolio = make_portfolio(db_session, owner.org)
    db_session.commit()
    return portfolio


def preview(client: TestClient, owner: Owner, p: Portfolio, day: str = "2026-12-26") -> dict:
    path = f"/v1/leases/{p.lease.id}/unlink?moved_out_on={day}"
    return ok(client, "GET", path, owner.headers).json()


def unlink(client: TestClient, owner: Owner, p: Portfolio, day: str = "2026-12-26", **data):
    body = {"moved_out_on": day, **data}
    return client.post(f"/v1/leases/{p.lease.id}/unlink", headers=owner.headers, json=body)


def pay(client: TestClient, owner: Owner, p: Portfolio, amount: str, on: str = "2026-12-26"):
    response = record_payment(client, owner, p.lease, amount=amount, paid_on=on)
    assert response.status_code == 201, response.text
    return response.json()["payment_id"]


def problem(response, code: str) -> dict:
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == code
    return detail


def balance(db: Session, p: Portfolio) -> Decimal:
    total = select(func.coalesce(func.sum(LedgerEntry.amount), 0))
    return db.scalar(total.where(LedgerEntry.lease_id == p.lease.id))


def rows(db: Session, p: Portfolio) -> tuple[int, int]:
    """Movements and events of the contract: what "nothing changed" means."""
    return tuple(
        db.scalar(select(func.count()).select_from(m).where(m.lease_id == p.lease.id))
        for m in (LedgerEntry, TimelineEvent)
    )


def events(db: Session, p: Portfolio, name: str) -> list[dict]:
    stmt = select(TimelineEvent.payload).where(
        TimelineEvent.lease_id == p.lease.id, TimelineEvent.event_type == name
    )
    return list(db.scalars(stmt))


def property_of(client: TestClient, owner: Owner, p: Portfolio) -> dict:
    return ok(client, "GET", f"/v1/properties/{p.building.id}", owner.headers).json()


def charge_january(db: Session) -> None:
    schedule(db, "post_rent_charges")
    db.commit()


# -- desvincular -------------------------------------------------------------------------------


def test_with_debt_it_says_how_much_and_changes_nothing(
    client: TestClient, db_session: Session, owner: Owner, p: Portfolio
) -> None:
    make_charge(
        db_session, p.lease, "2026-12", type=LedgerEntryType.LATE_FEE, amount=Decimal("1250")
    )
    db_session.commit()
    before = rows(db_session, p)
    plan = preview(client, owner, p)
    assert plan["exit_month"] == "La renta de diciembre cuenta completa: RD$25,000."
    assert [(i["text"], Decimal(i["amount"])) for i in plan["pending"]] == [
        ("Renta de diciembre", 25_000),
        ("Mora de diciembre", 1_250),
    ]
    assert plan["can_unlink"] is False

    detail = problem(unlink(client, owner, p, confirm=True), "balance_owed")
    assert Decimal(detail["amount"]) == 26_250
    assert "debe RD$26,250. Para desvincularlo, registra su pago" in detail["message"]
    assert rows(db_session, p) == before
    db_session.refresh(p.lease)
    assert p.lease.is_active and p.lease.end_date is None


def test_a_partial_payment_is_not_enough(client: TestClient, owner: Owner, p: Portfolio) -> None:
    pay(client, owner, p, "10000")
    assert Decimal(problem(unlink(client, owner, p), "balance_owed")["amount"]) == 15_000


def test_with_nothing_owed_the_unit_is_vacant_and_the_history_stays(
    client: TestClient, db_session: Session, owner: Owner, p: Portfolio
) -> None:
    p.lease.end_date = dt.date(2027, 9, 30)
    db_session.commit()
    payment_id = pay(client, owner, p, "25000")
    plan = preview(client, owner, p)
    assert plan["can_unlink"] and Decimal(plan["owed"]) == 0 and plan["warning"] is None
    done = unlink(client, owner, p)
    assert done.status_code == 200, done.text
    assert done.json()["is_active"] is False and done.json()["end_date"] == "2026-12-26"

    (event,) = events(db_session, p, "lease.unlinked")
    assert event["contract_end_date"] == "2027-09-30"
    body = property_of(client, owner, p)
    assert {u["status"]["label"] for u in body["units"]} == {"Vacío"}
    (former,) = body["former_tenants"]
    assert former["tenant_name"] == "María Fernández" and former["moved_out_on"] == "2026-12-26"
    assert body["former_debt"] is None
    history = ok(client, "GET", "/v1/payments", owner.headers).json()["items"]
    assert payment_id in {i["id"] for i in history}
    problem(unlink(client, owner, p), "lease_inactive")
    # The unit takes the next tenant right away.
    path = f"/v1/properties/{p.building.id}/tenants"
    ok(client, "POST", path, owner.headers, json=tenant_payload(unit_id=str(p.unit.id)))


def test_an_expired_contract_keeps_its_own_end_in_the_event(
    client: TestClient, db_session: Session, owner: Owner, p: Portfolio
) -> None:
    p.lease.end_date = dt.date(2026, 11, 30)
    db_session.commit()
    pay(client, owner, p, "25000")
    assert unlink(client, owner, p).status_code == 200
    (event,) = events(db_session, p, "lease.unlinked")
    assert (event["contract_end_date"], event["moved_out_on"]) == ("2026-11-30", "2026-12-26")


def test_money_in_their_favour_is_warned_first(
    client: TestClient, db_session: Session, owner: Owner, p: Portfolio
) -> None:
    pay(client, owner, p, "30000")
    assert "RD$5,000 a favor" in preview(client, owner, p)["warning"]
    before = rows(db_session, p)
    detail = problem(unlink(client, owner, p), "credit_in_favour")
    assert Decimal(detail["amount"]) == 5_000 and rows(db_session, p) == before
    assert unlink(client, owner, p, confirm=True).status_code == 200
    (former,) = property_of(client, owner, p)["former_tenants"]
    assert Decimal(former["credit_in_favour"]) == 5_000


def test_leaving_on_the_2nd_owes_the_whole_month(
    client: TestClient, db_session: Session, owner: Owner, p: Portfolio
) -> None:
    pay(client, owner, p, "25000")
    p.lease.billed_from = "2026-12"
    db_session.commit()
    plan = preview(client, owner, p, "2026-12-02")
    assert Decimal(plan["exit_rent"]) == 25_000 and plan["can_unlink"]
    assert unlink(client, owner, p, "2026-12-02").status_code == 200


def test_the_charge_still_missing_counts(
    client: TestClient, db_session: Session, owner: Owner, p: Portfolio, freeze_time
) -> None:
    """The job hasn't run yet this month: the preview shows its rent anyway."""
    pay(client, owner, p, "25000")
    freeze_time(at(2027, 1, 2))
    before = rows(db_session, p)
    plan = preview(client, owner, p, "2027-01-02")
    assert plan["exit_month"] == "La renta de enero cuenta completa: RD$25,000."
    assert Decimal(plan["owed"]) == 25_000
    problem(unlink(client, owner, p, "2027-01-02"), "balance_owed")
    assert rows(db_session, p) == before


def test_half_a_month_with_an_adjustment(
    client: TestClient, db_session: Session, owner: Owner, p: Portfolio
) -> None:
    done = adjust(client, owner, p.lease.id, "12500", "Acordamos medio mes")
    assert done.status_code == 201 and Decimal(done.json()["balance"]) == 12_500
    assert Decimal(preview(client, owner, p, "2026-12-15")["owed"]) == 12_500
    pay(client, owner, p, "12500")
    assert unlink(client, owner, p, "2026-12-15").status_code == 200
    month = ok(client, "GET", "/v1/collections/summary?month=2026-12", owner.headers).json()
    shown = [Decimal(month[k]) for k in ("expected", "collected", "adjusted", "outstanding")]
    assert shown == [25_000, 12_500, 12_500, 0]


@pytest.mark.parametrize("january_paid", [False, True])
def test_a_december_exit_recorded_in_january(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    p: Portfolio,
    freeze_time,
    january_paid: bool,
) -> None:
    pay(client, owner, p, "25000")
    freeze_time(at(2027, 1, 10))
    charge_january(db_session)
    make_charge(
        db_session, p.lease, "2027-01", type=LedgerEntryType.LATE_FEE, amount=Decimal("1250")
    )
    db_session.commit()
    if january_paid:
        pay(client, owner, p, "26250", "2027-01-10")

    plan = preview(client, owner, p, "2026-12-20")
    assert [(i["text"], Decimal(i["amount"])) for i in plan["cancelled"]] == [
        ("Renta de enero", 25_000),
        ("Mora de enero", 1_250),
    ]
    first = unlink(client, owner, p, "2026-12-20")
    if january_paid:
        assert Decimal(problem(first, "credit_in_favour")["amount"]) == 26_250
        assert events(db_session, p, "charge.cancelled") == []
        first = unlink(client, owner, p, "2026-12-20", confirm=True)
    assert first.status_code == 200, first.text
    assert balance(db_session, p) == (-26_250 if january_paid else 0)
    # Nothing is deleted: the charges stay, with their contrary movements.
    kinds = db_session.scalars(
        select(LedgerEntry.type).where(
            LedgerEntry.lease_id == p.lease.id, LedgerEntry.period == "2027-01"
        )
    ).all()
    assert kinds.count(LedgerEntryType.CHARGE) == 1
    assert kinds.count(LedgerEntryType.ADJUSTMENT) == 2
    january = ok(client, "GET", "/v1/collections/summary?month=2027-01", owner.headers).json()
    assert Decimal(january["expected"]) == Decimal(january["collected"]) == 0


@pytest.mark.parametrize("day", ["2026-12-27", "2020-01-01"])
def test_an_impossible_exit_date(client: TestClient, owner: Owner, p: Portfolio, day: str) -> None:
    response = unlink(client, owner, p, day)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_exit_date"


def test_the_prepared_notices_are_cancelled(
    client: TestClient, db_session: Session, owner: Owner, p: Portfolio
) -> None:
    ok(client, "PUT", "/v1/settings/notices", owner.headers, json={"channel": "assisted"})
    ok(client, "POST", f"/v1/leases/{p.lease.id}/reminders", owner.headers)
    assert adjust(client, owner, p.lease.id, "25000", "Se fue sin pagar").status_code == 201
    assert unlink(client, owner, p).status_code == 200
    waiting = select(func.count()).where(
        Message.lease_id == p.lease.id,
        Message.status.in_([MessageStatus.READY, MessageStatus.QUEUED]),
    )
    assert db_session.scalar(waiting) == 0


# -- ajustar balance ---------------------------------------------------------------------------


def test_an_adjustment_always_has_a_reason(
    client: TestClient, db_session: Session, owner: Owner, p: Portfolio
) -> None:
    before = rows(db_session, p)
    for reason in ("", "   ", "x"):
        assert adjust(client, owner, p.lease.id, "100", reason).status_code == 422
    for amount in ("0", "-5", "1.005"):
        assert adjust(client, owner, p.lease.id, amount, "Se fue sin pagar").status_code == 422
    assert rows(db_session, p) == before


def test_an_adjustment_is_a_movement_with_its_author_in_the_timeline(
    client: TestClient, db_session: Session, owner: Owner, p: Portfolio
) -> None:
    key = uuid.uuid4()
    first = adjust(client, owner, p.lease.id, "25000", "Se fue sin pagar", key=key)
    again = adjust(client, owner, p.lease.id, "25000", "Se fue sin pagar", key=key)
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["entry_id"] == again.json()["entry_id"]
    other = adjust(client, owner, p.lease.id, "1", "Se fue sin pagar", key=key)
    problem(other, "idempotency_conflict")

    entry = db_session.get(LedgerEntry, uuid.UUID(first.json()["entry_id"]))
    assert (entry.amount, entry.reason) == (-25_000, "Se fue sin pagar")
    assert entry.created_by_user_id == owner.user.id and balance(db_session, p) == 0
    (event,) = events(db_session, p, "balance.adjusted")
    assert event["reason"] == "Se fue sin pagar"
    # Forgiven isn't collected.
    home = ok(client, "GET", "/v1/home", owner.headers).json()
    assert Decimal(home["collected"]) == 0


def test_an_adjustment_can_also_add_debt(client: TestClient, owner: Owner, p: Portfolio) -> None:
    more = adjust(client, owner, p.lease.id, "500", "Rompió una ventana", direction="increase")
    assert Decimal(more.json()["balance"]) == 25_500


# -- quien ya se fue ---------------------------------------------------------------------------


@pytest.fixture
def former(client: TestClient, owner: Owner, p: Portfolio) -> tuple[Portfolio, str]:
    payment_id = pay(client, owner, p, "25000")
    assert unlink(client, owner, p).status_code == 200
    return p, payment_id


def test_voiding_the_payment_of_someone_who_left_warns_and_then_shows_the_debt(
    client: TestClient, db_session: Session, owner: Owner, former: tuple[Portfolio, str]
) -> None:
    p, payment_id = former
    state = property_of(client, owner, p)["status"]
    before = rows(db_session, p)
    path = f"/v1/payments/{payment_id}/void"
    asked = client.post(path, headers=owner.headers, json={"reason": "Cheque devuelto"})
    assert Decimal(problem(asked, "lease_ended_debt")["amount"]) == 25_000
    assert rows(db_session, p) == before
    body = {"reason": "Cheque devuelto", "confirm": True}
    ok(client, "POST", path, owner.headers, json=body)

    db_session.refresh(p.lease)
    assert p.lease.is_active is False
    shown = property_of(client, owner, p)
    assert shown["former_debt"]["text"] == "1 inquilino anterior debe RD$25,000"
    # In its own line: neither the property nor the unit changes its state.
    assert shown["status"] == state
    assert {u["status"]["label"] for u in shown["units"]} == {"Vacío"}

    # Closed with a payment, or with an adjustment.
    pay(client, owner, p, "5000")
    assert adjust(client, owner, p.lease.id, "20000", "No va a pagar").status_code == 201
    assert property_of(client, owner, p)["former_debt"] is None


def test_someone_who_left_gets_no_notices_charges_or_late_fees(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    former: tuple[Portfolio, str],
    freeze_time,
) -> None:
    p, payment_id = former
    body = {"reason": "Cheque devuelto", "confirm": True}
    ok(client, "POST", f"/v1/payments/{payment_id}/void", owner.headers, json=body)
    freeze_time(at(2027, 2, 22))
    charge_january(db_session)
    registered("post_lease_rent")(db_session, str(p.lease.id))
    assert balance(db_session, p) == 25_000

    path, h = f"/v1/leases/{p.lease.id}", owner.headers
    assert client.post(f"{path}/reminders", headers=h).status_code == 409
    agreed = client.post(f"{path}/promises", headers=h, json={"promised_date": "2027-02-25"})
    assert agreed.status_code == 409
    problem(client.patch(path, headers=h, json={"rent_amount": "1"}), "lease_inactive")
    home = ok(client, "GET", "/v1/home", h).json()
    assert str(p.lease.id) not in str(home["today"]) and home["counts"]["overdue"] == 0
    waiting = select(func.count()).where(
        Message.lease_id == p.lease.id, Message.status == MessageStatus.READY
    )
    assert db_session.scalar(waiting) == 0


# -- at the same time, with real transactions --------------------------------------------------


@pytest.fixture
def committed(test_engine: Engine) -> Iterator[tuple[TestClient, Session, Owner, Portfolio]]:
    session = Session(test_engine)
    owner = make_owner(session)
    portfolio = make_portfolio(session, owner.org, phone="+18095550167")
    session.commit()
    application = create_app()

    def own_session() -> Iterator[Session]:
        with Session(test_engine) as db:
            yield db

    application.dependency_overrides[get_db] = own_session
    try:
        with TestClient(application) as client:
            yield client, session, owner, portfolio
    finally:
        session.rollback()
        purge_organization(session, owner.org.id)
        session.commit()
        session.close()


def test_a_charge_at_the_same_time_waits_and_finds_the_contract_ended(
    committed, test_engine: Engine
) -> None:
    client, db, owner, p = committed
    lease_id, today = p.lease.id, dt.datetime.now(SD).date().isoformat()
    assert adjust(client, owner, lease_id, "25000", "Se fue sin pagar").status_code == 201

    def leave() -> int:
        body = {"moved_out_on": today}
        path = f"/v1/leases/{lease_id}/unlink"
        return client.post(path, headers=owner.headers, json=body).status_code

    def charge() -> None:
        with Session(test_engine) as other:
            post_lease_rent(other, str(lease_id))
            other.commit()

    # The job got the lock first: the owner's request waits for it.
    with Session(test_engine) as holder, ThreadPoolExecutor(2) as pool:
        holder.scalar(select(Lease).where(Lease.id == lease_id).with_for_update())
        waiting = pool.submit(leave)
        with pytest.raises(TimeoutError):
            waiting.result(timeout=0.5)
        holder.commit()
        assert waiting.result(timeout=10) == 200
        pool.submit(charge).result(timeout=10)
    db.expire_all()
    total = select(func.sum(LedgerEntry.amount)).where(LedgerEntry.lease_id == lease_id)
    assert db.get(Lease, lease_id).is_active is False and db.scalar(total) == 0


def test_two_units_at_the_same_time_never_enter_a_single_house(committed) -> None:
    client, db, owner, _ = committed
    house = make_building(db, owner.org, name="Casa Naco", type="single_house")
    db.commit()
    house_id = str(house.id)

    def add_unit(code: str) -> int:
        body = {"building_id": house_id, "code": code}
        return client.post("/v1/units", headers=owner.headers, json=body).status_code

    with ThreadPoolExecutor(4) as pool:
        codes = sorted(pool.map(add_unit, ["1", "2", "3", "4"]))
    assert codes == [201, 409, 409, 409]
    count = select(func.count()).select_from(Unit).where(Unit.building_id == house.id)
    assert db.scalar(count) == 1
