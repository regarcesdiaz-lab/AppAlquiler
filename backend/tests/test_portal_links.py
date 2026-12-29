"""The tenant's link: derived, never stored, one per lease, and dead as soon as it should be."""

import base64
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import hash_token
from app.core.timezone import local_today
from app.models import PortalLink, TimelineEvent
from app.models.enums import NoticeChannel
from app.services import portal
from app.services.messaging import send_welcome
from tests.api_utils import Owner, Portfolio, adjust, make_owner, make_portfolio, ok

pytestmark = pytest.mark.usefixtures("full_automation")


@pytest.fixture
def owner(db_session: Session) -> Owner:
    return make_owner(db_session)


@pytest.fixture
def portfolio(db_session: Session, owner: Owner) -> Portfolio:
    return make_portfolio(db_session, owner.org)


def opens(client: TestClient, token: str) -> bool:
    response = client.get("/v1/portal", headers={"X-Portal-Token": token})
    assert response.status_code in {200, 404}
    return response.status_code == 200


def token_of(url: str) -> str:
    return url.rsplit("/", 1)[1]


def test_token_is_256_bits_and_stays_the_same(db_session: Session, portfolio: Portfolio) -> None:
    link = portal.ensure_link(db_session, portfolio.lease)
    token = portal.token_for(link)
    assert len(base64.urlsafe_b64decode(token + "=")) == 32
    assert portal.ensure_link(db_session, portfolio.lease).id == link.id
    assert portal.url_for(link) == f"http://localhost:8081/i/{token}"
    assert portal.resolve(db_session, token).lease.id == portfolio.lease.id


def test_the_database_never_holds_the_token(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, job_runner
) -> None:
    """A copy of the database, or a job in Redis, can't open anybody's page."""
    owner.org.notice_channel = NoticeChannel.ASSISTED
    send_welcome(db_session, portfolio.lease)
    link = portal.ensure_link(db_session, portfolio.lease)
    token = portal.token_for(link)
    assert opens(client, token)
    ok(client, "GET", "/v1/notices", owner.headers)
    ok(client, "GET", f"/v1/leases/{portfolio.lease.id}/portal-link", owner.headers)
    owner.org.notice_channel = NoticeChannel.AUTOMATIC
    send_welcome(db_session, portfolio.lease)

    db_session.flush()
    for table in inspect(db_session.get_bind()).get_table_names():
        rows = db_session.execute(text(f'SELECT t::text FROM "{table}" t')).scalars().all()
        assert not any(token in row for row in rows), table
    assert token not in json.dumps([str(j) for j in job_runner.ran + job_runner.future])
    assert link.token_hash == hash_token(token) and token not in link.nonce


def test_owner_gets_the_link_and_its_qr(
    client: TestClient, owner: Owner, portfolio: Portfolio
) -> None:
    path = f"/v1/leases/{portfolio.lease.id}/portal-link"
    response = ok(client, "GET", path, owner.headers)
    body = response.json()
    assert response.headers["cache-control"] == "no-store"
    assert opens(client, token_of(body["url"]))
    prefix, _, data = body["qr_png"].partition(",")
    assert prefix == "data:image/png;base64"
    assert base64.b64decode(data).startswith(b"\x89PNG")
    assert ok(client, "GET", path, owner.headers).json()["url"] == body["url"]


def test_regenerate_and_revoke_kill_the_old_link(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    path = f"/v1/leases/{portfolio.lease.id}/portal-link"
    first = token_of(ok(client, "GET", path, owner.headers).json()["url"])
    second = token_of(ok(client, "POST", f"{path}/regenerate", owner.headers).json()["url"])
    assert first != second and not opens(client, first) and opens(client, second)
    assert client.post(f"{path}/revoke", headers=owner.headers).status_code == 204
    assert not opens(client, second)
    events = db_session.scalars(
        select(TimelineEvent.event_type).where(TimelineEvent.lease_id == portfolio.lease.id)
    ).all()
    assert events.count("portal.link_created") == 2 and events.count("portal.link_revoked") == 2


def test_the_link_dies_with_the_lease(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    path = f"/v1/leases/{portfolio.lease.id}/portal-link"
    token = token_of(ok(client, "GET", path, owner.headers).json()["url"])
    assert adjust(client, owner, portfolio.lease.id, "25000", "Se fue sin pagar").status_code == 201
    out = {"moved_out_on": local_today().isoformat()}
    ok(client, "POST", f"/v1/leases/{portfolio.lease.id}/unlink", owner.headers, json=out)
    assert not opens(client, token)
    link = db_session.scalar(select(PortalLink).where(PortalLink.lease_id == portfolio.lease.id))
    assert link.revoked_at is not None
    assert client.get(path, headers=owner.headers).status_code == 409
    # Even without the revocation, an ended lease opens nothing.
    link.revoked_at = None
    db_session.flush()
    assert not opens(client, token)


def test_changing_the_tenants_phone_replaces_the_link(
    client: TestClient, owner: Owner, portfolio: Portfolio
) -> None:
    path = f"/v1/leases/{portfolio.lease.id}/portal-link"
    tenant = f"/v1/tenants/{portfolio.tenant.id}"
    token = token_of(ok(client, "GET", path, owner.headers).json()["url"])
    ok(client, "PATCH", tenant, owner.headers, json={"full_name": "María F."})
    ok(client, "PATCH", tenant, owner.headers, json={"phone": portfolio.tenant.phone})
    assert opens(client, token)  # same number: nothing to protect
    ok(client, "PATCH", tenant, owner.headers, json={"phone": "829-555-0177"})
    assert not opens(client, token)
    assert opens(client, token_of(ok(client, "GET", path, owner.headers).json()["url"]))


def test_changing_the_key_kills_every_link_at_once(
    client: TestClient, db_session: Session, portfolio: Portfolio, monkeypatch
) -> None:
    old = portal.ensure_link(db_session, portfolio.lease)
    token = portal.token_for(old)
    monkeypatch.setattr(get_settings(), "PORTAL_LINK_KEY", "another-key-" + "x" * 32)
    assert not opens(client, token)
    new = portal.ensure_link(db_session, portfolio.lease)
    assert new.id != old.id and old.revoked_at is not None
    assert opens(client, portal.token_for(new))


def test_only_failed_attempts_count_against_an_ip(
    client: TestClient, db_session: Session, portfolio: Portfolio
) -> None:
    token = portal.token_for(portal.ensure_link(db_session, portfolio.lease))
    for _ in range(25):
        assert opens(client, token)
    wrong = {"X-Portal-Token": "B" * 43}
    codes = [client.get("/v1/portal", headers=wrong).status_code for _ in range(21)]
    assert codes == [404] * 20 + [429]
    # Phones of one carrier share the IP: a neighbour's bad link doesn't lock this tenant out.
    assert opens(client, token)
