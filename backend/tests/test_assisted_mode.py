"""Assisted mode: the same rules, but the owner sends the notice from their own WhatsApp."""

import datetime as dt
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.channels.whatsapp.base import StatusUpdate, WhatsAppError
from app.core.config import get_settings
from app.domain.messaging_rules import MessageKind
from app.models import (
    ConsentRecord,
    InboxItem,
    Message,
    Organization,
    PaymentPromise,
    TimelineEvent,
)
from app.models.enums import (
    ActorType,
    InboxItemStatus,
    InboxItemType,
    MessageChannel,
    MessageStatus,
    NoticeChannel,
    PaymentStatus,
    PromiseCreator,
)
from app.services import portal
from app.services.messaging import apply_status, notice_channel, notice_expiry, send_welcome
from tests.api_utils import (
    Owner,
    Portfolio,
    adjust,
    lease_payload,
    make_owner,
    make_portfolio,
    ok,
    record_payment,
)
from tests.factories import add, make_rule_set, make_unit
from tests.whatsapp_utils import JPEG_BYTES, inbound, outbound

pytestmark = pytest.mark.usefixtures("full_automation")

SD = ZoneInfo("America/Santo_Domingo")
HOLIDAY_10AM = dt.datetime(2026, 11, 9, 10, 0, tzinfo=SD)
SUNDAY_10AM = dt.datetime(2026, 11, 22, 10, 0, tzinfo=SD)
MONDAY_10AM = dt.datetime(2026, 11, 23, 10, 0, tzinfo=SD)
MONDAY_8PM = dt.datetime(2026, 11, 23, 20, 0, tzinfo=SD)
TUESDAY_MIDNIGHT = dt.datetime(2026, 11, 24, tzinfo=SD)
TUESDAY_8AM = dt.datetime(2026, 11, 24, 8, 0, tzinfo=SD)
TUESDAY_10AM = dt.datetime(2026, 11, 24, 10, 0, tzinfo=SD)
SATURDAY_7_30PM = dt.datetime(2026, 11, 28, 19, 30, tzinfo=SD)
CASH = {"amount": "25000.00", "paid_on": "2026-11-23"}


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(MONDAY_10AM)
    owner = make_owner(db_session)
    owner.org.notice_channel = NoticeChannel.ASSISTED
    return owner


@pytest.fixture
def portfolio(db_session: Session, owner: Owner) -> Portfolio:
    p = make_portfolio(db_session, owner.org)
    p.payment.status = PaymentStatus.REJECTED
    p.inbox_item.status = InboxItemStatus.RESOLVED
    p.inbox_item.resolved_at = MONDAY_10AM
    db_session.commit()
    return p


def remind(client: TestClient, owner: Owner, p: Portfolio):
    return client.post(f"/v1/leases/{p.lease.id}/reminders", headers=owner.headers)


def prepared(client: TestClient, owner: Owner, p: Portfolio) -> dict:
    response = remind(client, owner, p)
    assert response.status_code in {200, 201}, response.text
    assert response.json()["status"] == "ready"
    return response.json()["notice"]


def notices(client: TestClient, owner: Owner) -> list[dict]:
    return ok(client, "GET", "/v1/notices", owner.headers).json()


def home(client: TestClient, owner: Owner) -> dict:
    return ok(client, "GET", "/v1/home", owner.headers).json()


def events(db: Session, p: Portfolio, *names: str) -> list[TimelineEvent]:
    return list(
        db.scalars(
            select(TimelineEvent).where(
                TimelineEvent.lease_id == p.lease.id, TimelineEvent.event_type.in_(names)
            )
        )
    )


# -- the normal path ---------------------------------------------------------------------------


def test_reminder_waits_for_the_owner_with_its_wa_me_link(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, whatsapp
) -> None:
    notice = prepared(client, owner, portfolio)
    assert notice["can_send"] is True and notice["warning"] is None and notice["reason"] is None
    first_name = owner.user.full_name.split()[0]
    assert notice["text"] == (
        f"Hola, María. Te escribe {first_name}, de {owner.org.name}. La renta de Apto 1A tiene "
        "22 días de atraso y el balance pendiente es RD$25,000. Te pido que te pongas al día lo "
        "antes posible. Puedes transferir a Banco Popular, ahorros, No. 7801234567, a nombre de "
        "Dueña. Cuando pagues, envíame el comprobante por aquí. "
        "Si no quieres recibir estos avisos, dímelo por aquí."
    )
    url = urlsplit(notice["whatsapp_url"])
    assert (url.netloc, url.path) == ("wa.me", "/18095550101")
    assert parse_qs(url.query)["text"] == [notice["text"]]
    # Nothing left the platform.
    assert outbound(whatsapp, portfolio.tenant.phone) == []
    message = db_session.get(Message, notice["message_id"])
    assert message.channel == MessageChannel.ASSISTED and message.body == notice["text"]

    start = home(client, owner)
    assert start["today"]["notices"] == [notice]
    assert [n["message_id"] for n in notices(client, owner)] == [notice["message_id"]]


def test_only_the_owner_can_say_it_was_sent(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    notice = prepared(client, owner, portfolio)
    path = f"/v1/notices/{notice['message_id']}/sent"
    first = ok(client, "POST", path, owner.headers).json()
    assert ok(client, "POST", path, owner.headers).json() == first  # a double tap
    message = db_session.get(Message, notice["message_id"])
    assert message.status == MessageStatus.SENT
    (event,) = events(db_session, portfolio, "notice.sent_by_owner")
    assert event.actor_type == ActorType.OWNER
    assert db_session.get(InboxItem, notice["inbox_item_id"]).status == InboxItemStatus.RESOLVED
    assert notices(client, owner) == [] and home(client, owner)["today"]["notices"] == []
    # It counts: the tenant already got today's reminder.
    again = remind(client, owner, portfolio)
    assert again.status_code == 409 and again.json()["detail"]["reasons"] == ["daily_limit"]


def test_asking_twice_returns_the_same_notice(
    client: TestClient, owner: Owner, portfolio: Portfolio
) -> None:
    first, second = prepared(client, owner, portfolio), prepared(client, owner, portfolio)
    assert first["message_id"] == second["message_id"]
    assert len(notices(client, owner)) == 1


def test_removing_it_from_the_list(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    notice = prepared(client, owner, portfolio)
    path = f"/v1/inbox/{notice['inbox_item_id']}/resolve"
    wrong = client.post(path, headers=owner.headers, json={"status": "resolved"})
    assert wrong.status_code == 409 and wrong.json()["detail"]["code"] == "use_mark_sent"
    ok(client, "POST", path, owner.headers, json={"status": "dismissed"})
    assert notices(client, owner) == []
    (event,) = events(db_session, portfolio, "notice.cancelled")
    assert event.payload["reason"] == "removed_by_owner"
    sent = client.post(f"/v1/notices/{notice['message_id']}/sent", headers=owner.headers)
    assert sent.status_code == 409 and sent.json()["detail"]["code"] == "notice_not_ready"
    # It never went out, so it doesn't use up today's reminder.
    assert prepared(client, owner, portfolio)["message_id"] != notice["message_id"]


# -- the same rules in both channels -----------------------------------------------------------


@pytest.mark.parametrize("channel", list(NoticeChannel))
@pytest.mark.parametrize(
    "case",
    [
        "sunday",
        "holiday",
        "outside_hours",
        "consent_revoked",
        "no_consent",
        "daily_limit",
        "active_promise",
        "pending_payment",
        "receipt_to_review",
    ],
)
def test_the_rules_block_the_same_in_both_channels(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    whatsapp,
    freeze_time,
    channel: NoticeChannel,
    case: str,
) -> None:
    owner.org.notice_channel = channel
    lease = portfolio.lease
    consent = db_session.scalar(select(ConsentRecord).where(ConsentRecord.lease_id == lease.id))
    moments = {"sunday": SUNDAY_10AM, "holiday": HOLIDAY_10AM, "outside_hours": MONDAY_8PM}
    if case in moments:
        freeze_time(moments[case])
    elif case == "consent_revoked":
        consent.revoked_at = MONDAY_10AM - dt.timedelta(hours=1)
    elif case == "no_consent":
        db_session.delete(consent)
    elif case == "daily_limit":
        message_id = remind(client, owner, portfolio).json()["message_id"]
        if channel == NoticeChannel.ASSISTED:
            ok(client, "POST", f"/v1/notices/{message_id}/sent", owner.headers)
    elif case == "active_promise":
        add(
            db_session,
            PaymentPromise(
                organization_id=lease.organization_id,
                lease_id=lease.id,
                promised_date=dt.date(2026, 11, 27),
                amount=Decimal("25000.00"),
                created_by=PromiseCreator.OWNER,
            ),
        )
    elif case == "pending_payment":
        portfolio.payment.status = PaymentStatus.REPORTED
    elif case == "receipt_to_review":
        media_id = whatsapp.store_media(JPEG_BYTES, "image/jpeg", None)
        phone = portfolio.tenant.phone
        inbound(db_session, phone, type="image", media_id=media_id, mime="image/jpeg")
    db_session.commit()
    response = remind(client, owner, portfolio)
    assert response.status_code == 409, response.text
    assert case in response.json()["detail"]["reasons"]
    assert home(client, owner)["today"]["notices"] == []  # nothing is prepared either


def test_welcome_outside_hours_becomes_a_notice_when_the_window_opens(
    client: TestClient, db_session: Session, owner: Owner, freeze_time, job_runner, whatsapp
) -> None:
    freeze_time(MONDAY_8PM)
    make_rule_set(db_session, owner.org, is_default=True)
    unit = make_unit(db_session, owner.org, code="3B")
    ok(client, "POST", "/v1/leases", owner.headers, json=lease_payload(unit.id))
    assert notices(client, owner) == []
    freeze_time(TUESDAY_8AM)
    job_runner.run_future(db_session)
    (notice,) = notices(client, owner)
    assert notice["kind"] == "welcome"
    first_name = owner.user.full_name.split()[0]
    assert notice["text"].startswith(f"Hola, José. Soy {first_name}, de {owner.org.name}. ")
    assert outbound(whatsapp, "+18295550102") == []


# -- things change before the owner sends it ---------------------------------------------------


def test_after_baja_the_card_warns_and_offers_nothing_to_send(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    notice = prepared(client, owner, portfolio)
    inbound(db_session, portfolio.tenant.phone, "BAJA")
    db_session.commit()
    (card,) = notices(client, owner)
    assert card["can_send"] is False and card["text"] is None and card["whatsapp_url"] is None
    assert card["warning"] == "María Fernández pidió no recibir avisos. No le envíes este mensaje."
    response = client.post(f"/v1/notices/{notice['message_id']}/sent", headers=owner.headers)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "tenant_opted_out"


@pytest.mark.parametrize("what", ["tenant_receipt", "cash", "owner_receipt"])
def test_a_payment_or_a_receipt_cancels_the_reminder(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, what: str
) -> None:
    prepared(client, owner, portfolio)
    lease_path = f"/v1/leases/{portfolio.lease.id}"
    files = {"file": ("recibo.jpg", JPEG_BYTES, "image/jpeg")}
    if what == "tenant_receipt":
        token = portal.token_for(portal.ensure_link(db_session, portfolio.lease))
        ok(client, "POST", "/v1/portal/receipts", {"X-Portal-Token": token}, files=files)
    elif what == "cash":
        assert record_payment(client, owner, portfolio.lease).status_code == 201
    else:
        ok(client, "POST", f"{lease_path}/receipts", owner.headers, data=CASH, files=files)
    assert notices(client, owner) == []
    assert len(events(db_session, portfolio, "notice.cancelled")) == 1


def test_after_hours_it_shows_but_cannot_be_sent(
    client: TestClient, owner: Owner, portfolio: Portfolio, freeze_time
) -> None:
    prepared(client, owner, portfolio)
    freeze_time(MONDAY_8PM)
    (card,) = notices(client, owner)
    assert card["can_send"] is False and card["whatsapp_url"] is None
    assert card["warning"] == (
        "Ya pasó el horario de contacto. Este aviso vence hoy y no se acumula."
    )


def test_reminders_expire_at_midnight_and_do_not_pile_up(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    freeze_time,
    job_runner,
) -> None:
    first = prepared(client, owner, portfolio)
    assert dt.datetime.fromisoformat(first["expires_at"]) == TUESDAY_MIDNIGHT
    freeze_time(TUESDAY_10AM)
    # Hidden even if the job that closes it got lost.
    assert notices(client, owner) == [] and home(client, owner)["today"]["notices"] == []
    late = client.post(f"/v1/notices/{first['message_id']}/sent", headers=owner.headers)
    assert late.status_code == 409 and late.json()["detail"]["code"] == "notice_expired"

    job_runner.run_future(db_session)
    db_session.commit()
    assert db_session.get(Message, first["message_id"]).status == MessageStatus.EXPIRED
    assert db_session.get(InboxItem, first["inbox_item_id"]).status == InboxItemStatus.DISMISSED
    assert len(events(db_session, portfolio, "notice.expired")) == 1

    # The expired one doesn't count for the limits: today has its own notice, and only one.
    second = prepared(client, owner, portfolio)
    assert second["message_id"] != first["message_id"]
    assert [n["message_id"] for n in notices(client, owner)] == [second["message_id"]]


def test_the_welcome_waits_a_week(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, freeze_time
) -> None:
    send_welcome(db_session, portfolio.lease)
    db_session.commit()
    freeze_time(SATURDAY_7_30PM)
    (card,) = notices(client, owner)
    assert card["can_send"] is False
    # Monday 8:00 is before it expires (Monday 10:00).
    assert card["warning"] == (
        "Estamos fuera del horario de contacto. "
        "Puedes enviarlo el lunes 30 de noviembre desde las 8:00 a. m."
    )
    freeze_time(MONDAY_10AM + dt.timedelta(days=7))
    assert notices(client, owner) == []


def test_unlinking_the_tenant_clears_their_notices(
    client: TestClient, owner: Owner, portfolio: Portfolio
) -> None:
    prepared(client, owner, portfolio)
    assert adjust(client, owner, portfolio.lease.id, "25000", "Se fue sin pagar").status_code == 201
    out = {"moved_out_on": "2026-11-23"}
    ok(client, "POST", f"/v1/leases/{portfolio.lease.id}/unlink", owner.headers, json=out)
    assert notices(client, owner) == []


# -- which channel -----------------------------------------------------------------------------


def test_assisted_is_the_default_and_the_owner_can_change_it(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    new = add(db_session, Organization(name="Nueva"))
    db_session.refresh(new)
    assert new.notice_channel == NoticeChannel.ASSISTED

    path = "/v1/settings/notices"
    current = ok(client, "GET", path, owner.headers).json()
    assert current == {"channel": "assisted", "automatic_available": True}
    body = ok(client, "PUT", path, owner.headers, json={"channel": "automatic"}).json()
    assert body["channel"] == "automatic"
    assert owner.org.notice_channel == NoticeChannel.AUTOMATIC


def test_production_with_the_simulator_is_always_assisted(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    monkeypatch,
    whatsapp,
) -> None:
    """The pilot before Meta's approval: a notice never counts as sent to a simulator."""
    owner.org.notice_channel = NoticeChannel.AUTOMATIC
    db_session.commit()
    monkeypatch.setattr(get_settings(), "APP_ENV", "production")
    assert notice_channel(owner.org) == NoticeChannel.ASSISTED
    assert remind(client, owner, portfolio).json()["status"] == "ready"
    assert outbound(whatsapp, portfolio.tenant.phone) == []
    response = client.put(
        "/v1/settings/notices", headers=owner.headers, json={"channel": "automatic"}
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "automatic_not_available"


def test_replies_are_never_assisted(
    db_session: Session, owner: Owner, portfolio: Portfolio, whatsapp
) -> None:
    inbound(db_session, portfolio.tenant.phone, "Hola")
    assert len(outbound(whatsapp, portfolio.tenant.phone)) == 1


# -- automatic fallback ------------------------------------------------------------------------


@pytest.fixture
def automatic(db_session: Session, owner: Owner, portfolio: Portfolio) -> Portfolio:
    owner.org.notice_channel = NoticeChannel.AUTOMATIC
    db_session.commit()
    return portfolio


def failure(message: Message) -> StatusUpdate:
    assert message.provider_message_id
    return StatusUpdate(
        provider_message_id=message.provider_message_id,
        status="failed",
        timestamp=MONDAY_10AM,
        error_code=131026,
        error_title="Undeliverable",
    )


def sent_reminder(client: TestClient, db: Session, owner: Owner, p: Portfolio) -> Message:
    body = remind(client, owner, p).json()
    assert body["status"] == "sent" and body["notice"] is None
    return db.get(Message, body["message_id"])


def test_when_the_api_refuses_it_the_owner_gets_the_same_message(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    automatic: Portfolio,
    whatsapp,
    monkeypatch,
) -> None:
    def refuse(*_args):
        raise WhatsAppError("Account restricted", code=368)

    monkeypatch.setattr(whatsapp, "send", refuse)
    notice = prepared(client, owner, automatic)
    assert notice["reason"] == "WhatsApp no pudo entregarlo. Envíalo tú."
    assert notice["can_send"] is True
    total = db_session.scalar(
        select(func.count()).select_from(Message).where(Message.lease_id == automatic.lease.id)
    )
    assert total == 1
    assert db_session.get(Message, notice["message_id"]).error == "368: Account restricted"
    assert len(events(db_session, automatic, "message.failed", "notice.prepared")) == 2


def test_when_meta_reports_the_failure_later(
    client: TestClient, db_session: Session, owner: Owner, automatic: Portfolio
) -> None:
    message = sent_reminder(client, db_session, owner, automatic)
    assert apply_status(db_session, failure(message)) is True
    db_session.commit()
    (card,) = notices(client, owner)
    assert card["message_id"] == str(message.id) and card["reason"] is not None
    # A late status from Meta doesn't touch what is now the owner's notice.
    late = StatusUpdate(message.provider_message_id, "delivered", MONDAY_10AM)
    assert apply_status(db_session, late) is False
    assert message.status == MessageStatus.READY


def test_a_reminder_that_fails_after_hours_is_not_carried_over(
    client: TestClient, db_session: Session, owner: Owner, automatic: Portfolio, freeze_time
) -> None:
    message = sent_reminder(client, db_session, owner, automatic)
    freeze_time(MONDAY_8PM)
    apply_status(db_session, failure(message))
    db_session.commit()
    assert message.status == MessageStatus.FAILED and notices(client, owner) == []
    freeze_time(TUESDAY_10AM)
    sent_reminder(client, db_session, owner, automatic)


def test_a_welcome_that_fails_after_hours_waits_for_the_window(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    automatic: Portfolio,
    freeze_time,
    job_runner,
) -> None:
    message = send_welcome(db_session, automatic.lease)
    freeze_time(MONDAY_8PM)
    apply_status(db_session, failure(message))
    db_session.commit()
    assert notices(client, owner) == []
    freeze_time(TUESDAY_8AM)
    job_runner.run_future(db_session)
    db_session.commit()
    (card,) = notices(client, owner)
    assert card["message_id"] == str(message.id)


def test_a_failed_notice_after_baja_does_not_come_back(
    client: TestClient, db_session: Session, owner: Owner, automatic: Portfolio
) -> None:
    message = sent_reminder(client, db_session, owner, automatic)
    inbound(db_session, automatic.tenant.phone, "BAJA")
    apply_status(db_session, failure(message))
    db_session.commit()
    assert message.status == MessageStatus.FAILED and notices(client, owner) == []


def test_a_failed_reply_stays_failed(
    db_session: Session, owner: Owner, automatic: Portfolio
) -> None:
    inbound(db_session, automatic.tenant.phone, "Hola")
    reply = db_session.scalar(
        select(Message).where(
            Message.lease_id == automatic.lease.id, Message.kind == MessageKind.REPLY
        )
    )
    apply_status(db_session, failure(reply))
    assert reply.status == MessageStatus.FAILED
    types = db_session.scalars(
        select(InboxItem.type).where(InboxItem.lease_id == automatic.lease.id)
    ).all()
    assert InboxItemType.NOTICE_READY not in types


def test_expiry_depends_on_the_kind() -> None:
    assert notice_expiry(MessageKind.COLLECTION_REMINDER, MONDAY_8PM, SD) == TUESDAY_MIDNIGHT
    assert notice_expiry(MessageKind.WELCOME, MONDAY_8PM, SD) == MONDAY_8PM + dt.timedelta(days=7)
