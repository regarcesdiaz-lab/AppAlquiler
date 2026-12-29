"""Cobros: rows that add up exactly, what was received, and the PDF."""

import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Lease
from app.models.enums import PropertyType
from app.services.collections import load_month
from app.services.report import report_html, report_pdf
from tests.api_utils import Owner, adjust, make_owner, ok, record_payment
from tests.factories import (
    make_building,
    make_charge,
    make_lease,
    make_rule_set,
    make_tenant,
    make_unit,
)

SD = ZoneInfo("America/Santo_Domingo")
TODAY = dt.date(2026, 12, 26)
KEYS = ("expected", "collected", "adjusted", "outstanding", "received", "other_debt")


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(dt.datetime(2026, 12, 26, 10, 0, tzinfo=SD))
    owner = make_owner(db_session)
    make_rule_set(db_session, owner.org, is_default=True)
    return owner


def tenant(db: Session, owner: Owner, building, code: str, rent: str, *periods: str) -> Lease:
    unit = make_unit(db, owner.org, building_id=building.id, code=code)
    lease = make_lease(db, owner.org, unit_id=unit.id, rent_amount=Decimal(rent))
    for period in periods or ("2026-12",):
        make_charge(db, lease, period)
    db.commit()
    return lease


def pay(client: TestClient, owner: Owner, lease: Lease, amount: str, on: str) -> str:
    response = record_payment(client, owner, lease, amount=amount, paid_on=on)
    assert response.status_code == 201, response.text
    return response.json()["payment_id"]


def summary(client: TestClient, owner: Owner, month: str = "2026-12") -> dict:
    path = f"/v1/collections/summary?month={month}"
    return ok(client, "GET", path, owner.headers).json()


def money(item: dict) -> dict[str, Decimal]:
    return {k: Decimal(item[k]) for k in KEYS}


def check_sums(month: dict) -> None:
    """Every total is exactly the sum of its rows, and every row closes."""
    for whole, parts in [
        (month, month["properties"]),
        *((p, p["tenants"]) for p in month["properties"]),
    ]:
        for key in KEYS:
            assert Decimal(whole[key]) == sum((Decimal(x[key]) for x in parts), Decimal(0)), key
        m = money(whole)
        assert m["expected"] == m["collected"] + m["adjusted"] + m["outstanding"]
    for row in (t for p in month["properties"] for t in p["tenants"]):
        applied = sum((Decimal(x["applied"]) for x in row["payments"]), Decimal(0))
        assert applied == Decimal(row["collected"])


def test_rows_add_up_with_partial_voided_and_adjusted(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    sol = make_building(db_session, owner.org, name="Sol")
    luna = make_building(db_session, owner.org, name="Luna", type=PropertyType.HOUSES)
    whole = tenant(db_session, owner, sol, "1", "25000.33")
    partial = tenant(db_session, owner, sol, "2", "20000")
    forgiven = tenant(db_session, owner, luna, "3", "10000")
    advance = tenant(db_session, owner, luna, "4", "7000")
    pay(client, owner, whole, "25000.33", "2026-12-01")
    twice = pay(client, owner, partial, "8000", "2026-12-02")
    pay(client, owner, partial, "5000.01", "2026-12-03")
    body = {"reason": "Lo registré dos veces"}
    ok(client, "POST", f"/v1/payments/{twice}/void", owner.headers, json=body)
    assert adjust(client, owner, forgiven.id, "4000", "Arregló el techo").status_code == 201
    pay(client, owner, advance, "9000", "2026-12-05")

    month = summary(client, owner)
    check_sums(month)
    assert money(month) == {
        "expected": Decimal("62000.33"),
        "collected": Decimal("37000.34"),  # not the voided one, nor the 2,000 paid in advance
        "adjusted": Decimal("4000.00"),
        "outstanding": Decimal("20999.99"),
        "received": Decimal("39000.34"),
        "other_debt": Decimal("0.00"),
    }
    (_, row) = month["properties"][1]["tenants"]
    assert [(p["status"], Decimal(p["applied"])) for p in row["payments"]] == [
        ("voided", 0),
        ("confirmed", Decimal("5000.01")),
    ]
    # The same numbers in the three screens.
    home = ok(client, "GET", "/v1/home", owner.headers).json()
    listed = ok(client, "GET", "/v1/properties", owner.headers).json()
    for key in ("expected", "collected"):
        assert Decimal(home[key]) == Decimal(month[key])
        assert Decimal(month[key]) == sum(Decimal(p[key]) for p in listed)


def test_november_paid_in_december_is_received_but_not_collected(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    lease = tenant(
        db_session, owner, make_building(db_session, owner.org), "1", "25000", "2026-11", "2026-12"
    )
    before = summary(client, owner)
    assert Decimal(before["other_debt"]) == 25_000
    pay(client, owner, lease, "25000", "2026-12-10")
    december, november = summary(client, owner), summary(client, owner, "2026-11")
    check_sums(december)
    check_sums(november)
    assert (money(december)["received"], money(december)["collected"]) == (25_000, 0)
    assert (money(november)["received"], money(november)["collected"]) == (0, 25_000)
    # The payment is in both lists: what it covered, and when it came in.
    (listed,) = december["properties"][0]["tenants"][0]["payments"]
    assert (Decimal(listed["amount"]), Decimal(listed["applied"])) == (25_000, 0)
    (listed,) = november["properties"][0]["tenants"][0]["payments"]
    assert (listed["text"], Decimal(listed["applied"])) == ("10 dic, Transferencia", 25_000)


def test_the_month_is_checked(client: TestClient, owner: Owner) -> None:
    for month in ("2026-13", "2026-1", "diciembre"):
        for path in ("summary", "report.pdf"):
            response = client.get(f"/v1/collections/{path}?month={month}", headers=owner.headers)
            assert response.status_code == 422


# -- the report --------------------------------------------------------------------------------


def is_pdf(content: bytes) -> bool:
    return content.startswith(b"%PDF-") and content.rstrip().endswith(b"%%EOF")


def test_the_report_of_an_empty_month(client: TestClient, db_session, owner: Owner) -> None:
    response = ok(client, "GET", "/v1/collections/report.pdf?month=2026-02", owner.headers)
    assert response.headers["content-type"] == "application/pdf"
    assert is_pdf(response.content)
    html = report_html(owner.org.name, load_month(db_session, owner.org, "2026-02"), TODAY)
    assert "No hay cobros en este mes" in html and "febrero" in html


def test_the_report_with_20_units(client: TestClient, db_session: Session, owner: Owner) -> None:
    building = make_building(db_session, owner.org, name="Torre Alta")
    for number in range(20):
        tenant(db_session, owner, building, f"{number:02d}", "1000")
    response = ok(client, "GET", "/v1/collections/report.pdf", owner.headers)
    assert is_pdf(response.content)
    month = load_month(db_session, owner.org)
    html = report_html(owner.org.name, month, TODAY)
    assert html.count("Inquilino ") >= 20 and "RD$20,000" in html
    assert owner.org.name in html and "26 de diciembre de 2026" in html
    assert "Recibido en diciembre" in html


def test_the_report_of_one_property(client: TestClient, db_session: Session, owner: Owner) -> None:
    sol = make_building(db_session, owner.org, name="Torre Sol")
    luna = make_building(db_session, owner.org, name="Torre Luna")
    tenant(db_session, owner, sol, "1", "1000")
    tenant(db_session, owner, luna, "1", "2000")
    path = f"/v1/collections/report.pdf?property_id={sol.id}"
    assert is_pdf(ok(client, "GET", path, owner.headers).content)
    month = load_month(db_session, owner.org, None, sol.id)
    html = report_html(owner.org.name, month, TODAY)
    assert "Torre Sol" in html and "Torre Luna" not in html and month.rent.expected == 1_000


def test_text_from_the_owner_is_never_html(db_session: Session, owner: Owner) -> None:
    evil = "<img src='file:///etc/passwd'><script>alert(1)</script> & Co"
    building = make_building(db_session, owner.org, name=evil[:100], address=evil)
    unit = make_unit(db_session, owner.org, building_id=building.id, code="<b>1</b>")
    lease = make_lease(
        db_session,
        owner.org,
        unit_id=unit.id,
        tenant_id=make_tenant(db_session, owner.org, full_name=evil).id,
    )
    make_charge(db_session, lease, "2026-12")
    db_session.commit()
    month = load_month(db_session, owner.org)
    html = report_html(evil, month, TODAY)
    for tag in ("<img", "<script", "<b>1"):
        assert tag not in html
    assert "&lt;script&gt;" in html
    assert is_pdf(report_pdf(evil, month, TODAY))
