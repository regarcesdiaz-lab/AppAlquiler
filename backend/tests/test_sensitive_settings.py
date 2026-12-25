"""The accounts and the phone go out in every notice: changing them asks who is there."""

import datetime as dt

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import BankAccount, Organization, RefreshToken, TimelineEvent
from tests.api_utils import PASSWORD, Owner, make_owner, make_portfolio

START = dt.datetime(2026, 11, 23, 14, 0, tzinfo=dt.UTC)
ACCOUNTS = "/v1/settings/bank-accounts"
CONTACT = "/v1/settings/contact"
NEW_ACCOUNT = {
    "bank_name": "Banreservas",
    "account_type": "checking",
    "account_number": "9601112223",
    "holder_name": "Otra persona",
}
PHONE = "+18295550144"
MY_PHONE = {"whatsapp_phone": PHONE}


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(START)
    owner = make_owner(db_session, with_password=True)
    db_session.execute(update(RefreshToken).values(authenticated_at=START))
    db_session.commit()
    return owner


@pytest.fixture
def old_session(db_session: Session, owner: Owner, freeze_time) -> Owner:
    """An owner with a tenant, 16 minutes after signing in (and before the token expires)."""
    make_portfolio(db_session, owner.org)
    db_session.commit()
    freeze_time(START + dt.timedelta(minutes=16))
    return owner


def account(db: Session, owner: Owner) -> BankAccount:
    stmt = select(BankAccount).where(BankAccount.organization_id == owner.org.id)
    return db.scalars(stmt.order_by(BankAccount.created_at)).first()


def call(client: TestClient, db: Session, owner: Owner, what: str, extra: dict):
    one = f"{ACCOUNTS}/{account(db, owner).id}"
    method, path, body = {
        "create": ("POST", ACCOUNTS, NEW_ACCOUNT),
        "edit": ("PATCH", one, {"account_number": "1112223334"}),
        "delete": ("DELETE", one, {}),
        "contact": ("PUT", CONTACT, {"contact_phone": PHONE}),
        "me": ("PATCH", "/v1/me", {"whatsapp_phone": PHONE}),
    }[what]
    return client.request(method, path, headers=owner.headers, json={**body, **extra})


def snapshot(db: Session, owner: Owner) -> tuple:
    db.expire_all()
    rows = db.scalars(select(BankAccount).where(BankAccount.organization_id == owner.org.id))
    accounts = sorted((a.account_number, a.is_active) for a in rows)
    org = db.get(Organization, owner.org.id)
    changes = db.scalars(
        select(TimelineEvent.event_type).where(TimelineEvent.organization_id == org.id)
    ).all()
    return accounts, org.contact_phone, owner.user.whatsapp_phone, sorted(changes)


WHAT = ["create", "edit", "delete", "contact", "me"]


@pytest.mark.parametrize("what", WHAT)
@pytest.mark.parametrize(
    ("extra", "code"),
    [({}, "reauthentication_required"), ({"current_password": "no-es-esta"}, "wrong_password")],
)
def test_an_old_session_without_the_password_changes_nothing(
    client: TestClient, db_session: Session, old_session: Owner, what: str, extra: dict, code: str
) -> None:
    before = snapshot(db_session, old_session)
    response = call(client, db_session, old_session, what, extra)
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == code
    assert snapshot(db_session, old_session) == before


@pytest.mark.parametrize("what", WHAT)
def test_with_the_password_it_works(
    client: TestClient, db_session: Session, old_session: Owner, what: str
) -> None:
    before = snapshot(db_session, old_session)
    response = call(client, db_session, old_session, what, {"current_password": PASSWORD})
    assert response.status_code < 300, response.text
    assert PASSWORD not in response.text
    after = snapshot(db_session, old_session)
    assert after != before and PASSWORD not in str(after)


@pytest.mark.parametrize("what", WHAT)
def test_right_after_signing_in_it_works(
    client: TestClient, db_session: Session, owner: Owner, freeze_time, what: str
) -> None:
    make_portfolio(db_session, owner.org)
    db_session.commit()
    freeze_time(START + dt.timedelta(minutes=14))
    assert call(client, db_session, owner, what, {}).status_code < 300


def test_what_does_not_change_the_phone_never_asks(
    client: TestClient, db_session: Session, old_session: Owner
) -> None:
    old_session.user.whatsapp_phone = PHONE
    db_session.commit()
    body = {"full_name": "Carmen Rodríguez", "whatsapp_phone": PHONE}
    assert client.patch("/v1/me", headers=old_session.headers, json=body).status_code == 200


# -- the first steps are not harder ------------------------------------------------------------


@pytest.fixture
def slow_start(owner: Owner, freeze_time) -> Owner:
    freeze_time(START + dt.timedelta(minutes=25))
    return owner


def test_a_slow_first_run_never_asks_for_the_password(
    client: TestClient, slow_start: Owner
) -> None:
    headers = slow_start.headers
    assert client.post(ACCOUNTS, headers=headers, json=NEW_ACCOUNT).status_code == 201
    assert client.patch("/v1/me", headers=headers, json=MY_PHONE).status_code == 200


def test_only_the_first_account_and_the_first_phone(
    client: TestClient, db_session: Session, slow_start: Owner
) -> None:
    headers = slow_start.headers
    created = client.post(ACCOUNTS, headers=headers, json=NEW_ACCOUNT).json()
    second = {**NEW_ACCOUNT, "account_number": "5550001112"}
    assert client.post(ACCOUNTS, headers=headers, json=second).status_code == 403
    assert client.put(CONTACT, headers=headers, json={"contact_phone": PHONE}).status_code == 200
    other = {"contact_phone": "+18095550123"}
    assert client.put(CONTACT, headers=headers, json=other).status_code == 403
    # Deleting is never free, and a deleted account still counts as the first one.
    path = f"{ACCOUNTS}/{created['id']}"
    assert client.request("DELETE", path, headers=headers).status_code == 403
    db_session.get(BankAccount, created["id"]).is_active = False
    db_session.commit()
    assert client.post(ACCOUNTS, headers=headers, json=second).status_code == 403


def test_with_a_contract_the_first_account_asks(
    client: TestClient, db_session: Session, slow_start: Owner
) -> None:
    p = make_portfolio(db_session, slow_start.org)
    db_session.delete(p.bank_account)
    db_session.commit()
    headers = slow_start.headers
    assert client.post(ACCOUNTS, headers=headers, json=NEW_ACCOUNT).status_code == 403
    assert client.put(CONTACT, headers=headers, json={"contact_phone": PHONE}).status_code == 403
    assert client.patch("/v1/me", headers=headers, json=MY_PHONE).status_code == 403


def test_an_owner_without_password_signs_in_again(
    client: TestClient, db_session: Session, old_session: Owner
) -> None:
    old_session.user.password_hash = None
    db_session.commit()
    response = call(client, db_session, old_session, "create", {"current_password": PASSWORD})
    assert response.status_code == 403
