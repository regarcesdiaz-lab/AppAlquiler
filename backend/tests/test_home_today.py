"""Inicio in v1: the four visible states and what there is to do today."""

import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import InboxItem, Lease, PaymentPromise, Tenant
from app.models.enums import InboxItemType, PromiseCreator
from tests.api_utils import Owner, make_owner, ok
from tests.factories import add, make_charge, make_lease, make_rule_set, make_tenant, make_unit

SD = ZoneInfo("America/Santo_Domingo")
MONDAY_10AM = dt.datetime(2026, 11, 23, 10, 0, tzinfo=SD)
TODAY = MONDAY_10AM.date()


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(MONDAY_10AM)
    owner = make_owner(db_session)
    make_rule_set(db_session, owner.org, is_default=True)  # 3 days of grace, escalates on day 10
    return owner


def tenant_owing(db: Session, owner: Owner, name: str, due_day: int, **lease) -> Lease:
    tenant = make_tenant(db, owner.org, full_name=name)
    row = make_lease(db, owner.org, tenant_id=tenant.id, due_day=due_day, **lease)
    make_charge(db, row, period="2026-11")
    return row


def promise(db: Session, lease: Lease, date: dt.date) -> PaymentPromise:
    return add(
        db,
        PaymentPromise(
            organization_id=lease.organization_id,
            lease_id=lease.id,
            promised_date=date,
            created_by=PromiseCreator.OWNER,
        ),
    )


def home(client: TestClient, owner: Owner, query: str = "") -> dict:
    return ok(client, "GET", f"/v1/home{query}", owner.headers).json()


def test_rows_and_counts_use_the_four_visible_states(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    tenant_owing(db_session, owner, "Atrasada", 11)
    tenant_owing(db_session, owner, "Por vencer", 26)
    tenant_owing(db_session, owner, "En gracia", 21)
    agreed = tenant_owing(db_session, owner, "Con fecha", 1)
    promise(db_session, agreed, dt.date(2026, 11, 27))
    make_lease(
        db_session, owner.org, tenant_id=make_tenant(db_session, owner.org, full_name="Al día").id
    )
    make_unit(db_session, owner.org)
    db_session.commit()

    body = home(client, owner)
    assert body["counts"] == {"overdue": 1, "pending": 3, "up_to_date": 1, "vacant": 1}
    shown = [
        (r["tenant_name"], r["status"]["label"], r["status"]["detail"], r["status"]["days_late"])
        for r in body["rows"]
    ]
    assert shown == [
        ("Atrasada", "Atrasado", "12 días", 12),
        ("En gracia", "Pendiente", "venció el 21 nov · en gracia hasta el 24 nov", 2),
        ("Con fecha", "Pendiente", "acordó pagar el 27 nov", 22),
        ("Por vencer", "Pendiente", "vence el 26 nov", 0),
        ("Al día", "Al día", None, 0),
        (None, "Vacío", None, 0),
    ]
    pending = home(client, owner, "?state=pending")
    assert len(pending["rows"]) == 3 and pending["counts"] == body["counts"]

    # The list of contracts says the same.
    leases = ok(client, "GET", "/v1/leases", owner.headers).json()
    assert {x["tenant_name"]: x["status"]["label"] for x in leases}["En gracia"] == "Pendiente"


def test_today_lists_agreed_dates_ending_leases_and_long_delays(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    due_today = tenant_owing(db_session, owner, "Luis Castillo", 5)
    promise(db_session, due_today, TODAY)
    tomorrow = tenant_owing(db_session, owner, "Ana Peña", 5)
    promise(db_session, tomorrow, TODAY + dt.timedelta(days=1))
    tenant_owing(db_session, owner, "Pedro Almonte", 13)  # 10 days: escalation_days
    tenant_owing(db_session, owner, "José Martínez", 14)  # 9 days: not yet
    for name, days in (("Rosa", 30), ("Marta", 31), ("Elena", 0), ("Julio", -4)):
        end = TODAY + dt.timedelta(days=days)
        make_lease(
            db_session,
            owner.org,
            tenant_id=make_tenant(db_session, owner.org, full_name=name).id,
            end_date=end,
        )
    db_session.commit()

    today = home(client, owner)["today"]
    assert [i["summary"] for i in today["agreed_dates"]] == [
        "Luis Castillo acordó pagar hoy. Debe RD$25,000."
    ]
    assert Decimal(today["agreed_dates"][0]["amount_due"]) == Decimal("25000")
    assert [i["summary"] for i in today["long_overdue"]] == [
        "Pedro Almonte lleva 10 días de atraso. Debe RD$25,000."
    ]
    assert [i["summary"] for i in today["leases_ending"]] == [
        "El contrato de Julio terminó el 19 de noviembre y sigue activo.",
        "El contrato de Elena termina hoy.",
        "El contrato de Rosa termina el 23 de diciembre, en 30 días.",
    ]
    assert today["notices"] == [] and today["total"] == 5


def test_an_agreed_date_with_nothing_owed_is_not_listed(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    promise(db_session, make_lease(db_session, owner.org), TODAY)
    db_session.commit()
    assert home(client, owner)["today"]["agreed_dates"] == []


def test_the_day_after_the_agreed_date_it_is_overdue_even_if_nobody_marked_it(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    lease = tenant_owing(db_session, owner, "Luis Castillo", 5)
    promise(db_session, lease, TODAY - dt.timedelta(days=1))
    db_session.commit()
    body = home(client, owner)
    assert body["rows"][0]["status"]["state"] == "overdue"
    assert len(body["today"]["long_overdue"]) == 1


def test_old_items_from_inbound_messages_do_not_show(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    lease = tenant_owing(db_session, owner, "Luis Castillo", 26)
    for kind in (InboxItemType.TENANT_MESSAGE, InboxItemType.PAYMENT_TO_CONFIRM):
        add(
            db_session,
            InboxItem(
                organization_id=owner.org.id, lease_id=lease.id, type=kind, summary="x", priority=1
            ),
        )
    db_session.commit()
    body = home(client, owner)
    assert "inbox" not in body and body["today"]["total"] == 0
    detail = ok(client, "GET", f"/v1/leases/{lease.id}", owner.headers).json()
    assert detail["pending_action"] is None


def test_home_is_never_cached(client: TestClient, db_session: Session, owner: Owner) -> None:
    db_session.commit()
    response = ok(client, "GET", "/v1/home", owner.headers)
    assert response.headers["cache-control"] == "no-store"


def test_only_the_own_organization(client: TestClient, db_session: Session, owner: Owner) -> None:
    other = make_owner(db_session)
    make_rule_set(db_session, other.org, is_default=True)
    lease = tenant_owing(db_session, other, "De otra", 5)
    promise(db_session, lease, TODAY)
    db_session.commit()
    body = home(client, owner)
    assert body["rows"] == [] and body["today"]["total"] == 0
    assert db_session.get(Tenant, lease.tenant_id).full_name not in str(body)
