"""Rule 6: the notices stop when the tenant asks, and come back only when the tenant asks."""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import ConsentRecord, InboxItem, TimelineEvent
from app.models.enums import ActorType, ConsentMethod, InboxItemType
from tests.api_utils import Owner, Portfolio, lease_payload, make_owner, make_portfolio, ok

SD = ZoneInfo("America/Santo_Domingo")
MONDAY = dt.datetime(2026, 11, 23, 15, 0, tzinfo=SD)
WEDNESDAY = dt.datetime(2026, 11, 25, 9, 0, tzinfo=SD)


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(MONDAY)
    return make_owner(db_session)


@pytest.fixture
def portfolio(db_session: Session, owner: Owner) -> Portfolio:
    p = make_portfolio(db_session, owner.org)
    db_session.commit()
    return p


def post(client: TestClient, owner: Owner, p: Portfolio, what: str, body: dict | None = None):
    return client.post(f"/v1/leases/{p.lease.id}/{what}", headers=owner.headers, json=body)


def yes(date: str, **extra) -> dict:
    return {"confirmed": True, "asked_on": date, **extra}


def reasons(response) -> list[str]:
    assert response.status_code == 409, response.text
    return response.json()["detail"]["reasons"]


def test_stop_and_come_back(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, freeze_time
) -> None:
    assert post(client, owner, portfolio, "opt-out").status_code == 204
    assert reasons(post(client, owner, portfolio, "reminders")) == ["consent_revoked"]
    # The owner recorded it: no task telling them what they just did.
    items = select(func.count()).where(InboxItem.type == InboxItemType.CONSENT_REVOKED)
    assert db_session.scalar(items) == 0

    freeze_time(WEDNESDAY)
    response = post(client, owner, portfolio, "opt-in", yes("2026-11-24", note="Me escribió"))
    assert response.status_code == 201, response.text
    assert response.json()["method"] == "owner_recorded"
    assert post(client, owner, portfolio, "reminders").status_code == 201

    records = db_session.scalars(
        select(ConsentRecord)
        .where(ConsentRecord.lease_id == portfolio.lease.id)
        .order_by(ConsentRecord.granted_at)
    ).all()
    assert len(records) == 2 and records[0].revoked_at == MONDAY  # the first one stays as it was
    new = records[1]
    assert new.method == ConsentMethod.OWNER_RECORDED and new.revoked_at is None
    assert new.granted_at.astimezone(SD).date() == dt.date(2026, 11, 24)
    assert new.evidence == (
        "Pidió volver a recibir los avisos el 24 de noviembre de 2026. Me escribió"
    )
    event = db_session.scalar(
        select(TimelineEvent).where(TimelineEvent.event_type == "consent.granted")
    )
    assert event.actor_type == ActorType.OWNER and event.payload["asked_on"] == "2026-11-24"
    # And they can stop again.
    assert post(client, owner, portfolio, "opt-out").status_code == 204
    assert reasons(post(client, owner, portfolio, "reminders")) == ["consent_revoked"]


def test_the_same_day(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, freeze_time
) -> None:
    post(client, owner, portfolio, "opt-out")
    freeze_time(MONDAY + dt.timedelta(minutes=5))
    assert post(client, owner, portfolio, "opt-in", yes("2026-11-23")).status_code == 201
    granted = db_session.scalar(
        select(ConsentRecord.granted_at).where(ConsentRecord.revoked_at.is_(None))
    )
    assert MONDAY <= granted <= MONDAY + dt.timedelta(minutes=5)


@pytest.mark.parametrize(
    "body",
    [
        yes("2026-11-22"),  # before they asked to stop
        yes("2026-11-26"),  # tomorrow
        {"asked_on": "2026-11-24"},
        {"confirmed": False, "asked_on": "2026-11-24"},
        {"confirmed": True},
    ],
)
def test_it_needs_a_confirmation_and_a_possible_date(
    client: TestClient, owner: Owner, portfolio: Portfolio, freeze_time, body: dict
) -> None:
    post(client, owner, portfolio, "opt-out")
    freeze_time(WEDNESDAY)
    assert post(client, owner, portfolio, "opt-in", body).status_code == 422
    assert reasons(post(client, owner, portfolio, "reminders")) == ["consent_revoked"]


def test_only_after_an_opt_out(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    response = post(client, owner, portfolio, "opt-in", yes("2026-11-23"))
    assert response.status_code == 409 and response.json()["detail"]["code"] == "not_opted_out"
    # Without a consent there is nothing to turn back on: that one comes from the contract.
    db_session.query(ConsentRecord).delete()
    db_session.commit()
    assert post(client, owner, portfolio, "opt-in", yes("2026-11-23")).status_code == 409
    assert reasons(post(client, owner, portfolio, "reminders")) == ["no_consent"]


def test_a_new_contract_does_not_talk_about_baja(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    body = lease_payload(portfolio.vacant_unit.id)
    lease = ok(client, "POST", "/v1/leases", owner.headers, json=body).json()["lease"]
    evidence = db_session.scalar(
        select(ConsentRecord.evidence).where(ConsentRecord.lease_id == lease["id"])
    )
    assert "BAJA" not in evidence and "no recibirlos más" in evidence
