"""An unreviewed receipt holds the reminders, but never for good (3 business days)."""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import InboxItem, TimelineEvent
from app.models.enums import InboxItemStatus, InboxItemType, PaymentStatus
from tests.api_utils import Owner, Portfolio, make_owner, make_portfolio, ok
from tests.whatsapp_utils import JPEG_BYTES, inbound

pytestmark = pytest.mark.usefixtures("full_automation")

SD = ZoneInfo("America/Santo_Domingo")
FRIDAY_10AM = dt.datetime(2026, 11, 27, 10, 0, tzinfo=SD)
TUESDAY_4PM = dt.datetime(2026, 12, 1, 16, 0, tzinfo=SD)
WEDNESDAY_9_59AM = dt.datetime(2026, 12, 2, 9, 59, tzinfo=SD)
WEDNESDAY_10AM = dt.datetime(2026, 12, 2, 10, 0, tzinfo=SD)


@pytest.fixture
def owner(db_session: Session) -> Owner:
    return make_owner(db_session)


@pytest.fixture
def portfolio(db_session: Session, owner: Owner, freeze_time) -> Portfolio:
    freeze_time(FRIDAY_10AM)
    p = make_portfolio(db_session, owner.org)
    p.payment.status = PaymentStatus.REJECTED
    db_session.flush()
    return p


def send_receipt(db: Session, whatsapp, phone: str) -> None:
    media_id = whatsapp.store_media(JPEG_BYTES, "image/jpeg", "recibo.jpg")
    inbound(db, phone, type="image", media_id=media_id, mime="image/jpeg")
    db.commit()  # a refused request (409) rolls back what isn't committed


def receipts(db: Session, portfolio: Portfolio) -> list[InboxItem]:
    return list(
        db.scalars(
            select(InboxItem).where(
                InboxItem.lease_id == portfolio.lease.id,
                InboxItem.type == InboxItemType.RECEIPT_TO_REVIEW,
            )
        )
    )


def remind(client: TestClient, owner: Owner, portfolio: Portfolio):
    return client.post(f"/v1/leases/{portfolio.lease.id}/reminders", headers=owner.headers)


def test_an_unreviewed_receipt_does_not_stop_the_collection_for_good(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    whatsapp,
    job_runner,
    freeze_time,
) -> None:
    send_receipt(db_session, whatsapp, portfolio.tenant.phone)
    (item,) = receipts(db_session, portfolio)
    assert item.priority == 2

    blocked = remind(client, owner, portfolio)
    assert blocked.status_code == 409
    detail = blocked.json()["detail"]
    assert detail["reasons"] == ["receipt_to_review"]
    assert detail["message"] == (
        "María Fernández envió un comprobante. Revísalo antes de enviarle un recordatorio."
    )

    # Another receipt doesn't restart the count and doesn't make a second item.
    freeze_time(TUESDAY_4PM)
    send_receipt(db_session, whatsapp, portfolio.tenant.phone)
    (item,) = receipts(db_session, portfolio)
    assert "más de un comprobante" in item.summary
    freeze_time(WEDNESDAY_9_59AM)
    assert remind(client, owner, portfolio).json()["detail"]["reasons"] == ["receipt_to_review"]

    # Friday 10:00 + 3 business days = Wednesday 10:00: reminders resume, the owner is told.
    freeze_time(WEDNESDAY_10AM)
    assert remind(client, owner, portfolio).status_code == 201
    job_runner.run_future(db_session)
    (item,) = receipts(db_session, portfolio)
    assert item.status == InboxItemStatus.OPEN and item.priority == 1
    assert item.summary == (
        "El comprobante de María Fernández lleva 3 días hábiles sin revisar. "
        "Los recordatorios se reanudaron. Revísalo en su ficha."
    )
    detail = ok(client, "GET", f"/v1/leases/{portfolio.lease.id}", owner.headers).json()
    assert detail["pending_action"]["id"] == str(item.id)
    events = db_session.scalars(
        select(TimelineEvent.event_type).where(TimelineEvent.lease_id == portfolio.lease.id)
    ).all()
    assert events.count("receipt.review_overdue") == 1


def test_reviewing_the_receipt_lifts_the_hold_and_nothing_goes_up(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    whatsapp,
    job_runner,
    freeze_time,
) -> None:
    send_receipt(db_session, whatsapp, portfolio.tenant.phone)
    (item,) = receipts(db_session, portfolio)
    ok(
        client,
        "POST",
        f"/v1/inbox/{item.id}/resolve",
        owner.headers,
        json={"status": "resolved"},
    )
    assert remind(client, owner, portfolio).status_code == 201
    freeze_time(WEDNESDAY_10AM)
    job_runner.run_future(db_session)
    assert item.priority == 2 and item.status == InboxItemStatus.RESOLVED
