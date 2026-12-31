"""Propiedades: the three types, their units, "Agregar inquilino", archive and delete."""

import datetime as dt
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, func, select
from sqlalchemy.orm import Session

from app.models import Building, Lease, RuleSet, Tenant, TimelineEvent, Unit
from app.models.enums import PropertyType
from tests.api_utils import Owner, lease_payload, make_owner, make_portfolio, ok, tenant_payload
from tests.factories import make_building, make_charge, make_lease, make_rule_set, make_unit

SD = ZoneInfo("America/Santo_Domingo")
DECEMBER_26 = dt.datetime(2026, 12, 26, 10, 0, tzinfo=SD)


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(DECEMBER_26)
    owner = make_owner(db_session)
    make_rule_set(db_session, owner.org, is_default=True)
    return owner


def create(client: TestClient, owner: Owner, type_: str, name: str = "Los Pinos", **data):
    body = {"name": name, "type": type_, "address": "La Vega", **data}
    return client.post("/v1/properties", headers=owner.headers, json=body)


def created(client: TestClient, owner: Owner, type_: str, name: str = "Los Pinos", **data) -> dict:
    response = create(client, owner, type_, name, **data)
    assert response.status_code == 201, response.text
    return response.json()


def add_tenant(client: TestClient, owner: Owner, property_id: str, **data):
    path = f"/v1/properties/{property_id}/tenants"
    return client.post(path, headers=owner.headers, json=tenant_payload(**data))


def detail(client: TestClient, owner: Owner, property_id) -> dict:
    return ok(client, "GET", f"/v1/properties/{property_id}", owner.headers).json()


def error(response, status: int = 409) -> str:
    assert response.status_code == status, response.text
    return response.json()["detail"]["code"]


# -- the three types ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("type_", "units", "names", "type_name"),
    [
        ("apartments", ["1A", "Apto 2"], ["Apto 1A", "Apto 2"], "Residencial de apartamentos"),
        ("houses", ["5", "Casa 6"], ["Casa 5", "Casa 6"], "Residencial de casas"),
        ("single_house", [], ["Los Pinos"], "Casa individual"),
    ],
)
def test_each_type_names_its_units(
    client: TestClient, owner: Owner, type_: str, units: list, names: list, type_name: str
) -> None:
    body = created(client, owner, type_, units=units)
    assert body["type_name"] == type_name and body["address"] == "La Vega"
    assert [u["name"] for u in body["units"]] == names
    assert (body["units_total"], body["units_occupied"]) == (len(names), 0)
    assert body["status"]["label"] == "Vacío"


def test_units_can_wait_but_the_type_and_the_address_cannot(
    client: TestClient, owner: Owner
) -> None:
    assert created(client, owner, "apartments")["units"] == []
    good = {"name": "Otra", "type": "houses", "address": "Naco"}
    for wrong in (
        {"type": "castle"},
        {"type": None},
        {"address": " "},
        {"name": ""},
        {"units": ["1A", "1a"]},
    ):
        body = {**good, **wrong}
        response = client.post("/v1/properties", headers=owner.headers, json=body)
        assert response.status_code == 422, wrong
    assert error(create(client, owner, "houses")) == "property_name_taken"


def test_a_single_house_has_exactly_one_unit(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    assert create(client, owner, "single_house", units=["1"]).status_code == 422
    house = created(client, owner, "single_house")
    other = created(client, owner, "apartments", "Torre", units=["1A"])
    h = owner.headers
    second = {"building_id": house["id"], "code": "2"}
    assert error(client.post("/v1/units", headers=h, json=second)) == "single_house_full"
    # Not by moving another one in, nor by taking its own out or deleting it.
    moved = client.patch(
        f"/v1/units/{other['units'][0]['unit_id']}", headers=h, json={"building_id": house["id"]}
    )
    assert error(moved) == "single_house_full"
    own = f"/v1/units/{house['units'][0]['unit_id']}"
    assert error(client.patch(own, headers=h, json={"building_id": other["id"]}))
    assert error(client.delete(own, headers=h))
    # Nor by changing the type of a property with several.
    ok(client, "POST", "/v1/units", h, json={"building_id": other["id"], "code": "1B"})
    change = client.patch(f"/v1/properties/{other['id']}", headers=h, json={"type": "single_house"})
    assert error(change)
    assert db_session.scalar(select(func.count()).select_from(Unit)) == 3


def test_a_single_house_takes_one_tenant_and_never_says_unit(
    client: TestClient, owner: Owner
) -> None:
    house = created(client, owner, "single_house", "Casa de Jarabacoa")
    assert error(add_tenant(client, owner, house["id"], new_unit_code="2")) == "single_house_full"
    lease = add_tenant(client, owner, house["id"])
    assert lease.status_code == 201, lease.text
    again = add_tenant(client, owner, house["id"], name="Otra", phone="8095550199")
    assert error(again) == "unit_occupied"
    lease_id = lease.json()["lease"]["id"]
    reminder = ok(client, "POST", f"/v1/leases/{lease_id}/reminders", owner.headers).json()
    text = reminder["notice"]["text"]
    assert "Casa de Jarabacoa" in text and "Apto" not in text and "Casa Casa" not in text


# -- editing -----------------------------------------------------------------------------------


def test_editing_a_property_leaves_what_is_not_sent(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    made = created(client, owner, "apartments", units=["1", "2"])
    path = f"/v1/properties/{made['id']}"
    body = ok(client, "PATCH", path, owner.headers, json={"type": "houses"}).json()
    assert (body["name"], body["address"], body["type"]) == ("Los Pinos", "La Vega", "houses")
    assert [u["name"] for u in body["units"]] == ["Casa 1", "Casa 2"]
    created(client, owner, "houses", "Otra")
    taken = client.patch(path, headers=owner.headers, json={"name": "Otra"})
    assert error(taken) == "property_name_taken"


def test_a_property_with_history_is_archived_not_deleted(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    default_rules = db_session.scalars(select(RuleSet)).one()
    empty = created(client, owner, "houses", "Vacía", units=["1"])
    ok(client, "DELETE", f"/v1/properties/{empty['id']}", owner.headers)
    assert db_session.get(Building, uuid.UUID(empty["id"])) is None

    default_rules.is_default = False  # the portfolio brings its own
    db_session.flush()
    p = make_portfolio(db_session, owner.org)
    db_session.commit()
    path = f"/v1/properties/{p.building.id}"
    assert error(client.delete(path, headers=owner.headers)) == "property_has_history"
    assert error(client.post(f"{path}/archive", headers=owner.headers)) == "property_has_tenants"
    p.lease.is_active = False
    db_session.commit()
    assert error(client.delete(path, headers=owner.headers)) == "property_has_history"

    assert ok(client, "POST", f"{path}/archive", owner.headers).json()["archived_at"]
    refused = add_tenant(client, owner, str(p.building.id), new_unit_code="9")
    assert error(refused) == "property_archived"
    lease = client.post("/v1/leases", headers=owner.headers, json=lease_payload(p.vacant_unit.id))
    assert error(lease) == "property_archived"
    # Its units are out of use, so Inicio doesn't count them as vacant.
    home = ok(client, "GET", "/v1/home", owner.headers).json()
    assert home["rows"] == [] and home["counts"]["vacant"] == 0
    # It still shows while a former tenant owes money.
    (row,) = ok(client, "GET", "/v1/properties", owner.headers).json()
    assert row["former_debt"]["text"] == "1 inquilino anterior debe RD$25,000"
    ok(client, "POST", f"{path}/restore", owner.headers)
    assert detail(client, owner, p.building.id)["archived_at"] is None


def test_an_archived_property_without_debts_is_only_in_the_full_list(
    client: TestClient, owner: Owner
) -> None:
    made = created(client, owner, "houses")
    ok(client, "POST", f"/v1/properties/{made['id']}/archive", owner.headers)
    assert ok(client, "GET", "/v1/properties", owner.headers).json() == []
    assert len(ok(client, "GET", "/v1/properties?archived=true", owner.headers).json()) == 1


# -- agregar inquilino -------------------------------------------------------------------------


def test_add_a_tenant_to_a_vacant_or_a_new_unit(client: TestClient, owner: Owner) -> None:
    made = created(client, owner, "houses", units=["1"])
    vacant = made["units"][0]["unit_id"]
    first = add_tenant(client, owner, made["id"], unit_id=vacant)
    assert first.status_code == 201, first.text
    second = add_tenant(
        client, owner, made["id"], new_unit_code="2", name="Luisa", phone="8095550199"
    )
    assert second.status_code == 201, second.text
    body = detail(client, owner, made["id"])
    assert [(u["name"], u["tenant_name"]) for u in body["units"]] == [
        ("Casa 1", "Carlos Báez"),
        ("Casa 2", "Luisa"),
    ]
    rents = [Decimal(u["rent_amount"]) for u in body["units"]]
    assert body["units_occupied"] == 2
    assert Decimal(body["expected"]) == sum(rents) > 0 and Decimal(body["collected"]) == 0


def test_adding_a_tenant_is_all_or_nothing(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    made = created(client, owner, "houses", units=["1"])
    other = make_unit(db_session, owner.org)
    db_session.commit()
    vacant = made["units"][0]["unit_id"]
    path = f"/v1/properties/{made['id']}/tenants"
    refused = [
        add_tenant(client, owner, made["id"]),  # no unit at all
        add_tenant(client, owner, made["id"], unit_id=str(other.id)),  # of another property
        add_tenant(client, owner, made["id"], new_unit_code="1"),  # taken
        add_tenant(client, owner, made["id"], unit_id=vacant, new_unit_code="3"),
        add_tenant(client, owner, made["id"], unit_id=vacant, consent_confirmed=False),
        # The unit was new and the answers don't fit: neither the unit nor the person stay.
        add_tenant(
            client,
            owner,
            made["id"],
            new_unit_code="3",
            start_date="2027-02-01",
            end_date=None,
            current_month_paid=True,
        ),
    ]
    for missing in ("consent_confirmed", "late_fee_agreed", "current_month_paid"):
        payload = tenant_payload(unit_id=vacant)
        del payload[missing]
        refused.append(client.post(path, headers=owner.headers, json=payload))
    assert {r.status_code for r in refused} <= {404, 409, 422}, [r.text for r in refused]
    assert db_session.scalar(select(func.count()).select_from(Tenant)) == 0
    assert db_session.scalar(select(func.count()).select_from(Lease)) == 0
    assert db_session.scalar(select(func.count()).select_from(Unit)) == 2


# -- the list ----------------------------------------------------------------------------------


def test_the_state_is_the_most_urgent_of_the_units(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    building = make_building(db_session, owner.org)
    states = []
    make_unit(db_session, owner.org, building_id=building.id)
    for due_day in (None, 28, 1):  # nothing owed, still on time, late
        unit = make_unit(db_session, owner.org, building_id=building.id)
        lease = make_lease(db_session, owner.org, unit_id=unit.id, due_day=due_day or 1)
        if due_day:
            make_charge(db_session, lease, period="2026-12")
        db_session.commit()
        (row,) = ok(client, "GET", "/v1/properties", owner.headers).json()
        states.append((row["status"]["label"], row["units_occupied"], row["units_total"]))
    assert states == [("Al día", 1, 2), ("Pendiente", 2, 3), ("Atrasado", 3, 4)]


@contextmanager
def queries(engine: Engine) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(conn, cursor, statement, *args) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_the_lists_make_the_same_queries_with_2_and_with_20_tenants(
    client: TestClient, db_session: Session, test_engine: Engine, owner: Owner
) -> None:
    def fill(count: int) -> uuid.UUID:
        building = make_building(db_session, owner.org, type=PropertyType.HOUSES)
        for _ in range(count):
            unit = make_unit(db_session, owner.org, building_id=building.id)
            lease = make_lease(db_session, owner.org, unit_id=unit.id, rent_amount=Decimal("100"))
            make_charge(db_session, lease, period="2026-12")
        db_session.commit()
        return building.id

    def count(path: str) -> int:
        db_session.expire_all()
        with queries(test_engine) as seen:
            ok(client, "GET", path, owner.headers)
        assert seen
        return len(seen)

    lists = ["/v1/properties", "/v1/collections/summary"]
    small = fill(2)
    before = [count(p) for p in [*lists, f"/v1/properties/{small}"]]
    big = fill(20)
    assert [count(p) for p in [*lists, f"/v1/properties/{big}"]] == before


def test_editing_leaves_a_trace(client: TestClient, db_session: Session, owner: Owner) -> None:
    made = created(client, owner, "houses")
    ok(client, "PATCH", f"/v1/properties/{made['id']}", owner.headers, json={"address": "Bonao"})
    ok(client, "POST", f"/v1/properties/{made['id']}/archive", owner.headers)
    types = db_session.scalars(
        select(TimelineEvent.event_type).where(TimelineEvent.organization_id == owner.org.id)
    ).all()
    assert len(types) >= 2
