""" "Registrar pago" and "Anular pago": only the owner does it, nothing is edited or deleted."""

import datetime as dt
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.main import create_app
from app.models import LedgerEntry, Payment, PaymentPromise, TimelineEvent
from app.models.enums import LedgerEntryType, PaymentSource, PaymentStatus, PromiseStatus
from app.services.account import purge_organization
from tests.api_utils import Owner, Portfolio, make_owner, make_portfolio, ok, record_payment
from tests.factories import make_charge

SD = ZoneInfo("America/Santo_Domingo")
MONDAY_10AM = dt.datetime(2026, 11, 23, 10, 0, tzinfo=SD)  # the rent was due on the 1st


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(MONDAY_10AM)
    return make_owner(db_session)


@pytest.fixture
def portfolio(db_session: Session, owner: Owner) -> Portfolio:
    p = make_portfolio(db_session, owner.org)
    db_session.commit()
    return p


def balance(db: Session, p: Portfolio) -> Decimal:
    return db.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount), 0)).where(
            LedgerEntry.lease_id == p.lease.id
        )
    )


def detail(client: TestClient, owner: Owner, p: Portfolio) -> dict:
    return ok(client, "GET", f"/v1/leases/{p.lease.id}", owner.headers).json()


def events(db: Session, p: Portfolio, name: str) -> list[TimelineEvent]:
    stmt = select(TimelineEvent).where(
        TimelineEvent.lease_id == p.lease.id, TimelineEvent.event_type == name
    )
    return list(db.scalars(stmt))


def recorded(client: TestClient, owner: Owner, p: Portfolio, **data) -> dict:
    response = record_payment(client, owner, p.lease, **data)
    assert response.status_code == 201, response.text
    return response.json()


def void(client: TestClient, owner: Owner, payment_id: str, reason: str = "Monto equivocado"):
    path = f"/v1/payments/{payment_id}/void"
    return client.post(path, headers=owner.headers, json={"reason": reason})


def error(response) -> str:
    assert response.status_code == 409, response.text
    return response.json()["detail"]["code"]


# -- record ------------------------------------------------------------------------------------


def test_the_whole_rent(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    body = recorded(client, owner, portfolio, reference="  TRX-88 ", note="Pagó desde Azul")
    assert body["status"] == "confirmed" and body["reference"] == "TRX-88"
    assert body["lease_status"]["label"] == "Al día"
    payment = db_session.get(Payment, body["payment_id"])
    assert payment.source == PaymentSource.OWNER_RECORDED
    assert payment.confirmed_by_user_id == owner.user.id and payment.confirmed_at is not None
    assert balance(db_session, portfolio) == 0
    (event,) = events(db_session, portfolio, "payment.recorded")
    assert event.payload["amount"] == "25000.00" and event.payload["method"] == "transfer"
    assert event.payload["note"] == "Pagó desde Azul"


def test_a_partial_payment(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    body = recorded(client, owner, portfolio, amount="10000.00", method="cash")
    assert body["lease_status"]["label"] == "Atrasado"
    assert body["lease_status"]["detail"] == "22 días · faltan RD$15,000"
    assert balance(db_session, portfolio) == Decimal("15000.00")
    home = ok(client, "GET", "/v1/home", owner.headers).json()
    assert Decimal(home["collected"]) == Decimal("10000.00")


def test_a_payment_goes_to_the_oldest_debt_and_the_rest_stays_in_favour(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    make_charge(db_session, portfolio.lease, period="2026-10")
    db_session.commit()
    recorded(client, owner, portfolio, amount="30000.00")
    months = {
        m["period"]: m["outstanding"]
        for m in detail(client, owner, portfolio)["balance"]["by_period"]
    }
    assert months == {"2026-10": "0.00", "2026-11": "20000.00"}
    recorded(client, owner, portfolio, amount="21000.00")
    body = detail(client, owner, portfolio)
    assert body["status"]["state"] == "up_to_date"
    assert body["balance"]["credit_in_favour"] == "1000.00"
    assert balance(db_session, portfolio) == Decimal("-1000.00")


@pytest.mark.parametrize(
    "wrong",
    [
        {"paid_on": "2026-11-24"},  # tomorrow
        {"amount": "0"},
        {"amount": "-5.00"},
        {"amount": "1.001"},
        {"method": "cheque"},
        {"method": None},
    ],
)
def test_what_it_does_not_accept(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, wrong: dict
) -> None:
    assert record_payment(client, owner, portfolio.lease, **wrong).status_code == 422
    assert balance(db_session, portfolio) == Decimal("25000.00")


def test_the_key_is_mandatory(client: TestClient, owner: Owner, portfolio: Portfolio) -> None:
    path = f"/v1/leases/{portfolio.lease.id}/payments"
    data = {"amount": "1.00", "paid_on": "2026-11-23", "method": "cash"}
    assert client.post(path, headers=owner.headers, json=data).status_code == 422
    bad = {**owner.headers, "Idempotency-Key": "1"}
    assert client.post(path, headers=bad, json=data).status_code == 422


def test_a_double_tap_records_one_payment(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    key = uuid.uuid4()
    first = record_payment(client, owner, portfolio.lease, key)
    second = record_payment(client, owner, portfolio.lease, key)
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json() == second.json()
    assert balance(db_session, portfolio) == 0
    assert len(events(db_session, portfolio, "payment.recorded")) == 1
    # The same key with other data is not the same tap.
    other = record_payment(client, owner, portfolio.lease, key, amount="1.00")
    assert error(other) == "idempotency_conflict"


def test_a_key_of_another_contract_is_a_conflict(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    other = make_owner(db_session)
    theirs = make_portfolio(db_session, other.org, phone="+18095550188")
    db_session.commit()
    key = uuid.uuid4()
    assert record_payment(client, owner, portfolio.lease, key).status_code == 201
    # Keys belong to each organization: another owner can't bump into it.
    assert record_payment(client, other, theirs.lease, key).status_code == 201


def test_the_same_amount_and_day_asks_first(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    first = recorded(client, owner, portfolio, amount="5000.00")
    again = record_payment(client, owner, portfolio.lease, amount="5000.00", method="cash")
    assert error(again) == "possible_duplicate"
    assert again.json()["detail"]["message"] == (
        "Ya registraste un pago de RD$5,000 el 23 de noviembre. ¿Es otro pago?"
    )
    assert again.json()["detail"]["payment_id"] == first["payment_id"]
    assert balance(db_session, portfolio) == Decimal("20000.00")  # nothing was saved
    recorded(client, owner, portfolio, amount="5000.00", method="cash", confirm=True)
    assert balance(db_session, portfolio) == Decimal("15000.00")
    # Another amount or another day is simply another payment.
    recorded(client, owner, portfolio, amount="5000.00", paid_on="2026-11-22")


def test_a_voided_payment_is_not_a_duplicate(
    client: TestClient, owner: Owner, portfolio: Portfolio
) -> None:
    first = recorded(client, owner, portfolio)
    assert void(client, owner, first["payment_id"]).status_code == 200
    recorded(client, owner, portfolio)


# -- void --------------------------------------------------------------------------------------


def test_voiding_brings_the_debt_back(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    before = detail(client, owner, portfolio)
    body = recorded(client, owner, portfolio)
    voided = void(client, owner, body["payment_id"], "  Era de otro inquilino ").json()
    assert voided["status"] == "voided" and voided["void_reason"] == "Era de otro inquilino"

    after = detail(client, owner, portfolio)
    assert after["status"] == before["status"]  # the same debt, from the same day
    assert after["balance"] == before["balance"]
    assert after["punctuality"] == before["punctuality"]
    assert balance(db_session, portfolio) == Decimal("25000.00")
    home = ok(client, "GET", "/v1/home", owner.headers).json()
    assert Decimal(home["collected"]) == 0

    # Both movements stay, and so does the payment.
    rows = db_session.scalars(
        select(LedgerEntry).where(LedgerEntry.payment_id == uuid.UUID(body["payment_id"]))
    ).all()
    assert {(r.type, r.amount) for r in rows} == {
        (LedgerEntryType.PAYMENT, Decimal("-25000.00")),
        (LedgerEntryType.ADJUSTMENT, Decimal("25000.00")),
    }
    listed = ok(client, "GET", f"/v1/payments?lease_id={portfolio.lease.id}", owner.headers).json()
    shown = next(i for i in listed["items"] if i["id"] == body["payment_id"])
    assert shown["status"] == "voided" and shown["void_reason"] == "Era de otro inquilino"
    (event,) = events(db_session, portfolio, "payment.voided")
    assert event.payload["reason"] == "Era de otro inquilino"
    assert len(events(db_session, portfolio, "payment.recorded")) == 1


def test_voiding_one_of_two_payments_moves_the_other_to_the_oldest_debt(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    make_charge(db_session, portfolio.lease, period="2026-10")
    db_session.commit()
    first = recorded(client, owner, portfolio, amount="25000.00", paid_on="2026-10-01")
    recorded(client, owner, portfolio, amount="25000.00")
    void(client, owner, first["payment_id"])
    body = detail(client, owner, portfolio)
    months = {m["period"]: m["outstanding"] for m in body["balance"]["by_period"]}
    assert months == {"2026-10": "0.00", "2026-11": "25000.00"}


def test_a_payment_is_voided_once_and_with_a_reason(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    payment_id = recorded(client, owner, portfolio)["payment_id"]
    assert void(client, owner, payment_id, "   ").status_code == 422
    assert void(client, owner, payment_id).status_code == 200
    assert error(void(client, owner, payment_id)) == "payment_already_voided"
    assert balance(db_session, portfolio) == Decimal("25000.00")
    # A payment that never counted has nothing to void.
    assert error(void(client, owner, str(portfolio.payment.id))) == "payment_not_confirmed"
    # Not even around the service: the database allows one contrary movement per payment.
    db_session.add(
        LedgerEntry(
            organization_id=owner.org.id,
            lease_id=portfolio.lease.id,
            payment_id=uuid.UUID(payment_id),
            type=LedgerEntryType.ADJUSTMENT,
            amount=Decimal("25000.00"),
            period="2026-11",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_the_excel_shows_the_method_and_the_voided_ones(
    client: TestClient, owner: Owner, portfolio: Portfolio
) -> None:
    payment_id = recorded(client, owner, portfolio, method="deposit")["payment_id"]
    void(client, owner, payment_id)
    recorded(client, owner, portfolio, method="cash", amount="100.00")
    content = ok(client, "GET", "/v1/payments/export.xlsx", owner.headers).content
    rows = [tuple(c.value for c in row) for row in load_workbook(BytesIO(content)).active]
    status, method, source = (rows[0].index(t) for t in ("Estado", "Método", "Origen"))
    shown = {(r[status], r[method], r[source]) for r in rows[1:]}
    assert ("Anulado", "Depósito", "Registrado por ti") in shown
    assert ("Confirmado", "Efectivo", "Registrado por ti") in shown


# -- the notice that was waiting ---------------------------------------------------------------


def notices(client: TestClient, owner: Owner) -> list[dict]:
    return ok(client, "GET", "/v1/notices", owner.headers).json()


@pytest.fixture
def notice(client: TestClient, owner: Owner, portfolio: Portfolio) -> dict:
    path = f"/v1/leases/{portfolio.lease.id}/reminders"
    return ok(client, "POST", path, owner.headers).json()["notice"]


def test_paying_everything_cancels_the_notice(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, notice: dict
) -> None:
    recorded(client, owner, portfolio)
    assert notices(client, owner) == []
    (event,) = events(db_session, portfolio, "notice.cancelled")
    assert event.payload["reason"] == "payment_recorded"


def test_a_partial_payment_updates_the_notice(
    client: TestClient, owner: Owner, portfolio: Portfolio, notice: dict
) -> None:
    assert "balance pendiente es RD$25,000." in notice["text"]
    payment_id = recorded(client, owner, portfolio, amount="10000.00")["payment_id"]
    (now,) = notices(client, owner)
    assert now["message_id"] == notice["message_id"]
    assert "balance pendiente es RD$15,000." in now["text"]
    void(client, owner, payment_id)
    (again,) = notices(client, owner)
    assert again["text"] == notice["text"]


def test_a_partial_payment_in_the_grace_days(
    client: TestClient, owner: Owner, portfolio: Portfolio, freeze_time
) -> None:
    freeze_time(dt.datetime(2026, 11, 3, 10, 0, tzinfo=SD))
    path = f"/v1/leases/{portfolio.lease.id}/reminders"
    first = ok(client, "POST", path, owner.headers).json()["notice"]
    assert "La renta de Apto 1A, por RD$25,000, venció" in first["text"]
    recorded(client, owner, portfolio, amount="10000.00", paid_on="2026-11-03")
    (now,) = notices(client, owner)
    assert "Lo que falta de la renta de Apto 1A, RD$15,000, venció" in now["text"]


def test_paying_the_late_month_cancels_the_notice_even_if_the_next_one_is_coming(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, notice: dict
) -> None:
    make_charge(db_session, portfolio.lease, period="2026-12")
    db_session.commit()
    body = recorded(client, owner, portfolio)
    assert body["lease_status"]["detail"] == "vence el 1 dic"
    assert notices(client, owner) == []


# -- agreed date -------------------------------------------------------------------------------


def agree(client: TestClient, owner: Owner, p: Portfolio, date: str, **data):
    path = f"/v1/leases/{p.lease.id}/promises"
    return client.post(path, headers=owner.headers, json={"promised_date": date, **data})


@pytest.fixture
def due_friday(db_session: Session, portfolio: Portfolio) -> Portfolio:
    """Due on Friday 20 November; the standard rules give up to 5 more days."""
    portfolio.lease.due_day = 20
    db_session.commit()
    return portfolio


def active(db: Session, p: Portfolio) -> list[PaymentPromise]:
    stmt = select(PaymentPromise).where(
        PaymentPromise.lease_id == p.lease.id, PaymentPromise.status == PromiseStatus.ACTIVE
    )
    return list(db.scalars(stmt))


def test_agreeing_a_date(
    client: TestClient, db_session: Session, owner: Owner, due_friday: Portfolio
) -> None:
    path = f"/v1/leases/{due_friday.lease.id}/reminders"
    ok(client, "POST", path, owner.headers)
    response = agree(client, owner, due_friday, "2026-11-25", note="Cobra el miércoles")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["lease_status"]["label"] == "Pendiente"
    assert body["lease_status"]["detail"] == "acordó pagar el 25 nov"
    assert body["promise"]["note"] == "Cobra el miércoles"
    assert notices(client, owner) == []  # the notice that was ready is gone
    blocked = client.post(path, headers=owner.headers)
    assert blocked.json()["detail"]["reasons"] == ["active_promise"]
    assert "tiene una fecha de pago acordada" in blocked.json()["detail"]["message"]
    assert detail(client, owner, due_friday)["active_promise"]["promised_date"] == "2026-11-25"
    (event,) = events(db_session, due_friday, "promise.created")
    assert event.payload["promised_date"] == "2026-11-25"
    # A double tap is the same agreement.
    twice = agree(client, owner, due_friday, "2026-11-25", note="Cobra el miércoles")
    assert twice.json() == body and len(active(db_session, due_friday)) == 1


def test_a_new_date_replaces_the_old_one_without_deleting_it(
    client: TestClient, db_session: Session, owner: Owner, due_friday: Portfolio
) -> None:
    first = agree(client, owner, due_friday, "2026-11-24").json()["promise"]["id"]
    second = agree(client, owner, due_friday, "2026-11-25").json()["promise"]["id"]
    assert db_session.get(PaymentPromise, first).status == PromiseStatus.REPLACED
    assert [str(p.id) for p in active(db_session, due_friday)] == [second]
    (event,) = events(db_session, due_friday, "promise.replaced")
    assert event.payload["promise_id"] == first
    assert event.payload["promised_date"] == "2026-11-24"


def test_past_the_limit_it_warns_and_the_owner_decides(
    client: TestClient, db_session: Session, owner: Owner, due_friday: Portfolio
) -> None:
    response = agree(client, owner, due_friday, "2026-12-04")
    assert error(response) == "extension_over_limit"
    info = response.json()["detail"]
    max_days = info["max_days"]
    assert info["days"] == 14 and max_days < 14
    assert info["message"] == (
        f"Esa fecha es 14 días después del vencimiento y tu máximo es {max_days} días. "
        "¿La acuerdas de todas formas?"
    )
    assert active(db_session, due_friday) == []
    assert agree(client, owner, due_friday, "2026-12-04", confirm=True).status_code == 201
    (event,) = events(db_session, due_friday, "promise.created")
    assert event.payload["over_limit"] is True


def test_dates_that_make_no_sense(
    client: TestClient, db_session: Session, owner: Owner, due_friday: Portfolio
) -> None:
    past = agree(client, owner, due_friday, "2026-11-22")
    assert past.status_code == 422 and past.json()["detail"]["code"] == "date_in_past"
    recorded(client, owner, due_friday)
    assert error(agree(client, owner, due_friday, "2026-11-25")) == "nothing_owed"
    due_friday.lease.is_active = False
    due_friday.lease.end_date = dt.date(2026, 11, 22)
    db_session.commit()
    assert error(agree(client, owner, due_friday, "2026-11-25")) == "lease_inactive"


def test_paying_in_time_keeps_the_agreement_and_voiding_reopens_it(
    client: TestClient, db_session: Session, owner: Owner, due_friday: Portfolio
) -> None:
    agree(client, owner, due_friday, "2026-11-25")
    (promise,) = active(db_session, due_friday)
    recorded(client, owner, due_friday, amount="5000.00")
    assert promise.status == PromiseStatus.ACTIVE  # a part is not the agreement
    payment_id = recorded(client, owner, due_friday, amount="20000.00")["payment_id"]
    db_session.refresh(promise)
    assert promise.status == PromiseStatus.KEPT
    assert len(events(db_session, due_friday, "promise.kept")) == 1

    void(client, owner, payment_id)
    db_session.refresh(promise)
    assert promise.status == PromiseStatus.ACTIVE and promise.closed_by_payment_id is None
    assert len(events(db_session, due_friday, "promise.reopened")) == 1
    state = detail(client, owner, due_friday)["status"]
    assert state["detail"] == "faltan RD$20,000 · acordó pagar el 25 nov"


def test_paying_late_does_not_keep_it(
    client: TestClient, db_session: Session, owner: Owner, due_friday: Portfolio, freeze_time
) -> None:
    agree(client, owner, due_friday, "2026-11-25")
    freeze_time(MONDAY_10AM + dt.timedelta(days=3))
    recorded(client, owner, due_friday, paid_on="2026-11-26")
    assert len(active(db_session, due_friday)) == 1
    assert detail(client, owner, due_friday)["status"]["label"] == "Al día"


def test_paid_in_time_but_recorded_later_keeps_it(
    client: TestClient, db_session: Session, owner: Owner, due_friday: Portfolio, freeze_time
) -> None:
    agree(client, owner, due_friday, "2026-11-25")
    freeze_time(MONDAY_10AM + dt.timedelta(days=3))
    assert detail(client, owner, due_friday)["status"]["label"] == "Atrasado"
    recorded(client, owner, due_friday, paid_on="2026-11-25")
    assert active(db_session, due_friday) == []


def test_voiding_does_not_reopen_an_agreement_when_there_is_a_newer_one(
    client: TestClient, db_session: Session, owner: Owner, due_friday: Portfolio
) -> None:
    agree(client, owner, due_friday, "2026-11-24")
    payment_id = recorded(client, owner, due_friday)["payment_id"]
    make_charge(db_session, due_friday.lease, period="2026-12")
    db_session.commit()
    newer = agree(client, owner, due_friday, "2026-12-22").json()["promise"]["id"]
    void(client, owner, payment_id)
    assert [str(p.id) for p in active(db_session, due_friday)] == [newer]


# -- two taps at the same time, with real transactions -----------------------------------------


@pytest.fixture
def committed(test_engine: Engine) -> Iterator[tuple[TestClient, Session, Owner, Portfolio]]:
    """Outside the usual rolled-back transaction: each request has its own connection."""
    session = Session(test_engine)
    owner = make_owner(session)
    portfolio = make_portfolio(session, owner.org, phone="+18095550166")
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


@pytest.mark.parametrize("same_key", [True, False])
def test_two_taps_at_the_same_time(committed, same_key: bool) -> None:
    client, db, owner, p = committed
    lease = SimpleNamespace(id=p.lease.id)  # plain values: the session is not for threads
    keys = [uuid.uuid4()] * 4 if same_key else [uuid.uuid4() for _ in range(4)]
    today = dt.datetime.now(SD).date().isoformat()

    def tap(key: uuid.UUID) -> int:
        return record_payment(client, owner, lease, key, paid_on=today).status_code

    with ThreadPoolExecutor(4) as pool:
        codes = sorted(pool.map(tap, keys))
    # With another key the lock still makes the second one see the first: a possible duplicate.
    assert codes == ([200, 200, 200, 201] if same_key else [201, 409, 409, 409])
    paid = select(func.count()).where(
        Payment.lease_id == p.lease.id, Payment.status == PaymentStatus.CONFIRMED
    )
    assert db.scalar(paid) == 1
