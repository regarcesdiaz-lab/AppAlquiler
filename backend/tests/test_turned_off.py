"""What v1 leaves off (PORTAL_ENABLED and AUTOMATION_ENABLED): kept in the code, gone from outside.

Its own tests run with the switches on (the ``full_automation`` fixture).
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.main import create_app
from app.models import InboxItem, PortalLink
from app.models.enums import NoticeChannel
from app.services import portal
from app.services.messaging import notice_channel
from tests.api_utils import Owner, Portfolio, make_owner, make_portfolio, ok
from tests.whatsapp_utils import JPEG_BYTES

PORTAL_OFF = [
    ("GET", "/v1/portal"),
    ("POST", "/v1/portal/receipts"),
    ("POST", "/v1/portal/other-date"),
    ("POST", "/v1/portal/messages"),
    ("POST", "/v1/portal/notices"),
    ("GET", "/v1/leases/{lease}/portal-link"),
    ("POST", "/v1/leases/{lease}/portal-link/regenerate"),
    ("POST", "/v1/leases/{lease}/portal-link/revoke"),
]
AUTOMATION_OFF = [
    ("GET", "/webhooks/whatsapp"),
    ("POST", "/webhooks/whatsapp"),
    ("POST", "/v1/leases/{lease}/receipts"),
    ("POST", "/v1/payments/{payment}/confirm"),
    ("POST", "/v1/payments/{payment}/reject"),
    ("POST", "/v1/inbox/{inbox_item}/resolve"),
]


@pytest.fixture
def owner(db_session: Session) -> Owner:
    return make_owner(db_session)


@pytest.fixture
def portfolio(db_session: Session, owner: Owner) -> Portfolio:
    return make_portfolio(db_session, owner.org)


@pytest.mark.parametrize(("method", "path"), PORTAL_OFF + AUTOMATION_OFF)
def test_routes_that_are_off_answer_404_to_everyone(
    client: TestClient, owner: Owner, portfolio: Portfolio, method: str, path: str
) -> None:
    url = path.format(
        lease=portfolio.lease.id,
        payment=portfolio.payment.id,
        inbox_item=portfolio.inbox_item.id,
    )
    token = {"X-Portal-Token": "A" * 43}
    answers = [client.request(method, url, headers=h) for h in ({}, token, owner.headers)]
    assert {r.status_code for r in answers} == {404}
    # The same answer with and without a session, and never a hint about the request's body.
    assert len({r.text for r in answers}) == 1
    assert answers[0].json()["detail"]["code"] == "not_found"


def test_a_working_link_from_before_opens_nothing(
    client: TestClient, db_session: Session, portfolio: Portfolio, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "PORTAL_ENABLED", True)
    headers = {"X-Portal-Token": portal.token_for(portal.ensure_link(db_session, portfolio.lease))}
    assert client.get("/v1/portal", headers=headers).status_code == 200
    monkeypatch.setattr(get_settings(), "PORTAL_ENABLED", False)
    assert client.get("/v1/portal", headers=headers).status_code == 404
    files = {"file": ("recibo.jpg", JPEG_BYTES, "image/jpeg")}
    before = db_session.scalar(select(func.count()).select_from(InboxItem))
    assert client.post("/v1/portal/receipts", headers=headers, files=files).status_code == 404
    assert db_session.scalar(select(func.count()).select_from(InboxItem)) == before


def test_no_new_portal_links(db_session: Session, portfolio: Portfolio) -> None:
    with pytest.raises(RuntimeError, match="PORTAL_ENABLED"):
        portal.ensure_link(db_session, portfolio.lease)
    assert db_session.scalar(select(func.count()).select_from(PortalLink)) == 0


def test_every_notice_is_assisted_and_automatic_cannot_be_chosen(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    owner.org.notice_channel = NoticeChannel.AUTOMATIC  # chosen before it was turned off
    db_session.commit()
    assert notice_channel(owner.org) == NoticeChannel.ASSISTED
    path = "/v1/settings/notices"
    assert ok(client, "GET", path, owner.headers).json() == {
        "channel": "assisted",
        "automatic_available": False,
    }
    refused = client.put(path, headers=owner.headers, json={"channel": "automatic"})
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "automatic_not_available"


def test_the_client_does_not_offer_what_is_off() -> None:
    paths = create_app().openapi()["paths"]
    gone = ("portal-link", "/receipts", "/confirm", "/reject", "/resolve", "/webhooks")
    # The portal's own routes stay: its code in mobile/ is typed against them.
    assert [p for p in paths if p.endswith(gone) and not p.startswith("/v1/portal")] == []
