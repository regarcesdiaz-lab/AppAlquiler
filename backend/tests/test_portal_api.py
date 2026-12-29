"""The tenant's portal: only that lease's data, and the same services WhatsApp uses."""

import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.rate_limit import PORTAL_RECEIPTS_PER_LINK, PORTAL_WRITES_PER_LINK
from app.domain.media import MAX_RECEIPT_BYTES
from app.models import (
    AssistantProfile,
    ConsentRecord,
    InboxItem,
    Lease,
    Message,
    Organization,
    Payment,
    PaymentPromise,
    TimelineEvent,
)
from app.models.enums import (
    ActorType,
    AssistantTone,
    ConsentMethod,
    InboxItemStatus,
    InboxItemType,
    MessageChannel,
    MessageDirection,
    PaymentStatus,
    PromiseCreator,
)
from app.services import portal
from tests.api_utils import (
    PASSWORD,
    Owner,
    Portfolio,
    make_owner,
    make_portfolio,
    ok,
    record_payment,
)
from tests.factories import add, make_lease, make_payment, make_unit
from tests.whatsapp_utils import EXE_BYTES, JPEG_BYTES, PDF_BYTES, inbound, last_text

pytestmark = pytest.mark.usefixtures("full_automation")

SD = ZoneInfo("America/Santo_Domingo")
MONDAY_10AM = dt.datetime(2026, 11, 23, 10, 0, tzinfo=SD)


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(MONDAY_10AM)
    return make_owner(db_session)


@pytest.fixture
def portfolio(db_session: Session, owner: Owner) -> Portfolio:
    """Owes November, due on the 1st. The portfolio's reported payment is out of the way."""
    add(
        db_session,
        AssistantProfile(
            organization_id=owner.org.id, display_name="Lucía", tone=AssistantTone.CORDIAL
        ),
    )
    p = make_portfolio(db_session, owner.org)
    p.payment.status = PaymentStatus.REJECTED
    p.inbox_item.status = InboxItemStatus.RESOLVED
    p.inbox_item.resolved_at = MONDAY_10AM
    db_session.commit()
    return p


def headers(db: Session, lease: Lease) -> dict[str, str]:
    token = portal.token_for(portal.ensure_link(db, lease))
    db.commit()
    return {"X-Portal-Token": token}


def page(client: TestClient, db: Session, lease: Lease) -> dict:
    return ok(client, "GET", "/v1/portal", headers(db, lease)).json()


def open_items(db: Session, lease: Lease) -> dict[InboxItemType, InboxItem]:
    rows = db.scalars(
        select(InboxItem).where(
            InboxItem.lease_id == lease.id, InboxItem.status == InboxItemStatus.OPEN
        )
    ).all()
    items = {row.type: row for row in rows}
    assert len(items) == len(rows)  # never two open items of the same type
    return items


def event_actors(db: Session, lease: Lease, event_type: str) -> list[ActorType]:
    return list(
        db.scalars(
            select(TimelineEvent.actor_type).where(
                TimelineEvent.lease_id == lease.id, TimelineEvent.event_type == event_type
            )
        )
    )


def upload(client: TestClient, head: dict, content: bytes, mime: str, name: str = "recibo"):
    return client.post("/v1/portal/receipts", headers=head, files={"file": (name, content, mime)})


# -- what the page shows -----------------------------------------------------------------------


def test_overdue_tenant_sees_the_balance_and_how_to_pay(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    body = page(client, db_session, portfolio.lease)
    assert body == {
        "tone": "tu",
        "first_name": "María",
        "owner_name": owner.org.name,
        "assistant_name": "Lucía",
        "apartment": "Apto 1A, Torre Prueba",
        "state": "overdue",
        "amount_due": "25000.00",
        "days_late": 22,
        "next_amount": "25000.00",
        "next_due_on": "2026-11-01",
        "promise_date": None,
        "accounts": [
            {
                "bank_name": "Banco Popular",
                "account_type": "Cuenta de ahorros",
                "account_number": "7801234567",
                "holder_name": "Dueña",
            }
        ],
        "payments": [],
        "notices": "on",
        "today": "2026-11-23",
        "max_other_date": "2027-01-22",
    }


def test_states_promise_payment_to_confirm_and_up_to_date(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    lease = portfolio.lease
    promise = add(
        db_session,
        PaymentPromise(
            organization_id=lease.organization_id,
            lease_id=lease.id,
            promised_date=dt.date(2026, 11, 27),
            amount=Decimal("25000.00"),
            created_by=PromiseCreator.OWNER,
        ),
    )
    body = page(client, db_session, lease)
    assert (body["state"], body["promise_date"]) == ("promise", "2026-11-27")

    portfolio.payment.status = PaymentStatus.REPORTED
    assert page(client, db_session, lease)["state"] == "pending_confirmation"
    portfolio.payment.status = PaymentStatus.REJECTED
    db_session.delete(promise)
    db_session.commit()

    cash = {"amount": "25000.00", "paid_on": "2026-11-23"}
    assert record_payment(client, owner, lease, method="cash").status_code == 201
    body = page(client, db_session, lease)
    assert (body["state"], body["amount_due"], body["days_late"]) == ("paid", "0.00", 0)
    assert body["payments"] == [cash]
    # Nothing owed: what comes next.
    assert (body["next_amount"], body["next_due_on"]) == ("25000.00", "2026-12-01")


def test_only_the_last_confirmed_payments_show(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    for day in range(1, 15):
        make_payment(
            db_session,
            portfolio.lease,
            status=PaymentStatus.CONFIRMED,
            confirmed_at=MONDAY_10AM,
            confirmed_by_user_id=owner.user.id,
            amount=Decimal(100 + day),
            paid_on=dt.date(2026, 10, day),
        )
    payments = page(client, db_session, portfolio.lease)["payments"]
    assert len(payments) == 12
    assert payments[0] == {"amount": "114.00", "paid_on": "2026-10-14"}


def test_formal_assistant_speaks_with_usted(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    profile = db_session.scalar(
        select(AssistantProfile).where(AssistantProfile.organization_id == owner.org.id)
    )
    profile.tone = AssistantTone.FORMAL
    assert page(client, db_session, portfolio.lease)["tone"] == "usted"
    head = headers(db_session, portfolio.lease)
    answer = ok(client, "POST", "/v1/portal/notices", head, json={"state": "off"}).json()
    assert answer["message"].startswith("Muy bien, María. Ya no recibirá avisos")


# -- only that lease ---------------------------------------------------------------------------


def test_two_leases_of_one_tenant_never_mix(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    other = make_lease(
        db_session,
        owner.org,
        tenant_id=portfolio.tenant.id,
        unit_id=make_unit(db_session, owner.org, code="9Z", building_id=portfolio.building.id).id,
        rent_amount=Decimal("7777.00"),
        due_day=15,
    )
    make_payment(
        db_session,
        portfolio.lease,
        status=PaymentStatus.CONFIRMED,
        confirmed_at=MONDAY_10AM,
        confirmed_by_user_id=owner.user.id,
        amount=Decimal("1234.00"),
        paid_on=dt.date(2026, 10, 1),
    )
    db_session.commit()
    first, second = (page(client, db_session, x) for x in (portfolio.lease, other))
    assert first["apartment"] == "Apto 1A, Torre Prueba" and len(first["payments"]) == 1
    assert second["apartment"] == "Apto 9Z, Torre Prueba" and second["payments"] == []
    assert second["next_amount"] == "7777.00"

    upload(client, headers(db_session, other), JPEG_BYTES, "image/jpeg")
    assert open_items(db_session, portfolio.lease) == {}
    assert set(open_items(db_session, other)) == {InboxItemType.RECEIPT_TO_REVIEW}


def test_two_organizations_with_the_same_phone_never_mix(
    client: TestClient, db_session: Session, portfolio: Portfolio
) -> None:
    other_owner = make_owner(db_session)
    other = make_portfolio(db_session, other_owner.org, phone=portfolio.tenant.phone)
    other.bank_account.account_number = "000999"
    db_session.commit()
    mine = page(client, db_session, portfolio.lease)
    theirs = page(client, db_session, other.lease)
    assert mine["owner_name"] != theirs["owner_name"]
    assert [a["account_number"] for a in mine["accounts"]] == ["7801234567"]
    assert [a["account_number"] for a in theirs["accounts"]] == ["000999"]

    # Unlike BAJA on the central number, the link stops only its own lease.
    head = headers(db_session, other.lease)
    ok(client, "POST", "/v1/portal/notices", head, json={"state": "off"})
    assert page(client, db_session, portfolio.lease)["notices"] == "on"
    assert page(client, db_session, other.lease)["notices"] == "off"


# -- receipts: the same service as WhatsApp ----------------------------------------------------


@pytest.mark.parametrize(
    ("content", "mime", "kind"),
    [(JPEG_BYTES, "image/jpeg", "image"), (PDF_BYTES, "application/pdf", "document")],
    ids=["photo", "pdf"],
)
def test_a_receipt_ends_the_same_by_the_portal_and_by_whatsapp(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    whatsapp,
    storage,
    content: bytes,
    mime: str,
    kind: str,
) -> None:
    other = make_portfolio(db_session, make_owner(db_session).org, phone="+18095550199")
    other.payment.status = PaymentStatus.REJECTED
    other.inbox_item.status = InboxItemStatus.RESOLVED
    other.inbox_item.resolved_at = MONDAY_10AM
    db_session.commit()
    response = upload(client, headers(db_session, portfolio.lease), content, mime)
    assert response.status_code == 201, response.text
    media_id = whatsapp.store_media(content, mime, None)
    inbound(db_session, other.tenant.phone, type=kind, media_id=media_id, mime=mime)

    results = []
    for lease in (portfolio.lease, other.lease):
        message = db_session.scalar(
            select(Message).where(
                Message.lease_id == lease.id, Message.direction == MessageDirection.INBOUND
            )
        )
        items = open_items(db_session, lease)
        assert set(items) == {InboxItemType.RECEIPT_TO_REVIEW}
        item = items[InboxItemType.RECEIPT_TO_REVIEW]
        assert item.message_id == message.id
        assert storage.read(message.media_key) == content
        results.append(
            {
                "file": (message.media_mime, message.media_key.rsplit(".", 1)[1]),
                "content_type": message.content_type,
                "received_by": event_actors(db_session, lease, "message.received"),
                "priority": item.priority,
            }
        )
        # A receipt is never a payment by itself (rule 3).
        statuses = db_session.scalars(select(Payment.status).where(Payment.lease_id == lease.id))
        assert set(statuses) == {PaymentStatus.REJECTED}
    assert results[0] == results[1]
    assert results[0]["received_by"] == [ActorType.TENANT]

    # And the tenant reads the same answer.
    other_org = db_session.get(Organization, other.lease.organization_id)
    on_whatsapp = last_text(whatsapp, other.tenant.phone)
    assert response.json()["message"] == on_whatsapp.replace(other_org.name, owner.org.name)


def test_a_disguised_exe_is_refused_everywhere(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, whatsapp
) -> None:
    head = headers(db_session, portfolio.lease)
    by_portal = upload(client, head, EXE_BYTES, "image/jpeg", "recibo.jpg")
    assert by_portal.status_code == 422
    detail = by_portal.json()["detail"]
    assert detail["code"] == "file_not_accepted"
    assert detail["message"] == (
        "No pude abrir ese archivo. Envíame la foto (JPG o PNG) o el PDF del comprobante."
    )
    media_id = whatsapp.store_media(EXE_BYTES, "image/jpeg", "recibo.jpg")
    phone = portfolio.tenant.phone
    inbound(db_session, phone, type="image", media_id=media_id, mime="image/jpeg")
    assert last_text(whatsapp, phone) == detail["message"]
    db_session.commit()
    by_owner = client.post(
        f"/v1/leases/{portfolio.lease.id}/receipts",
        headers=owner.headers,
        data={"amount": "25000.00", "paid_on": "2026-11-23"},
        files={"file": ("recibo.jpg", EXE_BYTES, "image/jpeg")},
    )
    assert by_owner.status_code == 422
    assert by_owner.json()["detail"]["code"] == "file_not_accepted"

    assert InboxItemType.RECEIPT_TO_REVIEW not in open_items(db_session, portfolio.lease)
    stored = db_session.scalars(
        select(Message.media_key).where(Message.lease_id == portfolio.lease.id)
    ).all()
    assert set(stored) == {None}


def test_files_over_the_limit_are_refused(
    client: TestClient, db_session: Session, portfolio: Portfolio
) -> None:
    head = headers(db_session, portfolio.lease)
    response = upload(client, head, JPEG_BYTES + b"0" * MAX_RECEIPT_BYTES, "image/jpeg")
    assert response.status_code == 413
    assert "10 MB" in response.json()["detail"]["message"]
    # Far over it, the request is cut before anybody reads the body.
    response = upload(client, head, b"0" * (MAX_RECEIPT_BYTES + 2 * 1024 * 1024), "image/jpeg")
    assert response.status_code == 413
    assert InboxItemType.RECEIPT_TO_REVIEW not in open_items(db_session, portfolio.lease)


def test_a_receipt_shows_as_por_confirmar(
    client: TestClient, db_session: Session, portfolio: Portfolio
) -> None:
    head = headers(db_session, portfolio.lease)
    assert upload(client, head, JPEG_BYTES, "image/jpeg").status_code == 201
    item = open_items(db_session, portfolio.lease)[InboxItemType.RECEIPT_TO_REVIEW]
    assert item.summary == (
        "María Fernández envió un comprobante desde su enlace. Revísalo en su ficha."
    )
    assert page(client, db_session, portfolio.lease)["state"] == "pending_confirmation"


# -- another date, messages, notices -----------------------------------------------------------


def test_another_date_is_a_request_for_the_owner(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    head = headers(db_session, portfolio.lease)
    data = {"date": "2026-11-27", "note": "Cobro el viernes"}
    answer = ok(client, "POST", "/v1/portal/other-date", head, json=data).json()
    assert answer["message"] == (
        f"Recibido. Le avisamos a {owner.org.name} que quieres pagar el viernes 27 de noviembre. "
        "La fecha queda acordada cuando la acepte."
    )
    item = open_items(db_session, portfolio.lease)[InboxItemType.PROMISE_TO_APPROVE]
    assert "27 de noviembre" in item.summary and "Cobro el viernes" in item.summary
    # Nothing is agreed or paused until the owner decides.
    assert db_session.scalar(select(PaymentPromise.id)) is None
    assert page(client, db_session, portfolio.lease)["state"] == "overdue"

    for date in ("2026-11-22", "2027-01-23"):
        response = client.post("/v1/portal/other-date", headers=head, json={"date": date})
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "date_out_of_range"


def test_writing_to_the_owner(
    client: TestClient, db_session: Session, portfolio: Portfolio
) -> None:
    head = headers(db_session, portfolio.lease)
    empty = client.post("/v1/portal/messages", headers=head, json={"text": "   "})
    assert empty.status_code == 422
    ok(client, "POST", "/v1/portal/messages", head, json={"text": "Se dañó la bomba"})
    item = open_items(db_session, portfolio.lease)[InboxItemType.TENANT_MESSAGE]
    assert item.summary == "María Fernández te escribió desde su enlace: “Se dañó la bomba”"
    message = db_session.scalar(select(Message).where(Message.lease_id == portfolio.lease.id))
    assert (message.channel, message.body) == (MessageChannel.PORTAL, "Se dañó la bomba")
    assert event_actors(db_session, portfolio.lease, "message.received") == [ActorType.TENANT]


def test_stopping_and_resuming_the_notices(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    head = headers(db_session, portfolio.lease)
    answer = ok(client, "POST", "/v1/portal/notices", head, json={"state": "off"}).json()
    assert answer == {
        "notices": "off",
        "message": f"Listo, María. Ya no recibirás avisos de {owner.org.name}. "
        "Puedes volver a activarlos aquí cuando quieras.",
    }
    item = open_items(db_session, portfolio.lease)[InboxItemType.CONSENT_REVOKED]
    assert item.summary.startswith("María Fernández dejó de recibir avisos desde su enlace")
    remind = client.post(f"/v1/leases/{portfolio.lease.id}/reminders", headers=owner.headers)
    assert remind.json()["detail"]["reasons"] == ["consent_revoked"]
    # The page keeps working: it isn't a message.
    assert page(client, db_session, portfolio.lease)["notices"] == "off"

    ok(client, "POST", "/v1/portal/notices", head, json={"state": "on"})
    assert page(client, db_session, portfolio.lease)["notices"] == "on"
    assert InboxItemType.CONSENT_REVOKED not in open_items(db_session, portfolio.lease)
    consent = db_session.scalar(
        select(ConsentRecord).where(
            ConsentRecord.lease_id == portfolio.lease.id, ConsentRecord.revoked_at.is_(None)
        )
    )
    assert consent.method == ConsentMethod.PORTAL


def test_without_a_consent_record_the_portal_cannot_make_one_up(
    client: TestClient, db_session: Session, portfolio: Portfolio
) -> None:
    for consent in db_session.scalars(select(ConsentRecord)).all():
        db_session.delete(consent)
    db_session.commit()
    assert page(client, db_session, portfolio.lease)["notices"] == "none"


def test_the_owner_can_record_an_opt_out_but_not_undo_it(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    path = f"/v1/leases/{portfolio.lease.id}/opt-out"
    assert client.post(path, headers=owner.headers).status_code == 204
    assert client.post(path, headers=owner.headers).status_code == 204  # nothing left to stop
    assert page(client, db_session, portfolio.lease)["notices"] == "off"
    assert event_actors(db_session, portfolio.lease, "consent.revoked") == [ActorType.OWNER]


# -- limits, headers and the owner's session ---------------------------------------------------


def test_limits_per_link(client: TestClient, db_session: Session, portfolio: Portfolio) -> None:
    head = headers(db_session, portfolio.lease)
    allowed = PORTAL_RECEIPTS_PER_LINK.max_attempts
    codes = [upload(client, head, JPEG_BYTES, "image/jpeg").status_code for _ in range(allowed + 1)]
    assert codes == [201] * allowed + [429]
    allowed = PORTAL_WRITES_PER_LINK.max_attempts
    codes = [
        client.post("/v1/portal/messages", headers=head, json={"text": "Hola"}).status_code
        for _ in range(allowed + 1)
    ]
    assert codes == [201] * allowed + [429]
    # Stopping the notices works every time, limits or not.
    ok(client, "POST", "/v1/portal/notices", head, json={"state": "off"})


def test_answers_are_never_cached_or_indexed(
    client: TestClient, db_session: Session, portfolio: Portfolio
) -> None:
    for head in (headers(db_session, portfolio.lease), {"X-Portal-Token": "nope"}):
        response = client.get("/v1/portal", headers=head)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-robots-tag"] == "noindex, nofollow"
        assert response.headers["referrer-policy"] == "no-referrer"


def test_opened_is_noted_once_a_day(
    client: TestClient, db_session: Session, portfolio: Portfolio, freeze_time
) -> None:
    for _ in range(3):
        page(client, db_session, portfolio.lease)
    freeze_time(MONDAY_10AM + dt.timedelta(days=1))
    page(client, db_session, portfolio.lease)
    opened = event_actors(db_session, portfolio.lease, "portal.opened")
    assert opened == [ActorType.TENANT] * 2


def test_the_owners_cookie_is_refused_from_the_portal_origin(
    client: TestClient, db_session: Session, monkeypatch
) -> None:
    """The portal's origin may call the API, but never as the owner, not even to read."""
    owner = make_owner(db_session, with_password=True)
    db_session.commit()
    monkeypatch.setattr(get_settings(), "PORTAL_URL", "https://mi.example.com")
    login = client.post(
        "/v1/auth/login",
        json={"email": owner.user.email, "password": PASSWORD, "client": "web"},
    )
    assert login.status_code == 200, login.text
    assert client.get("/v1/home").status_code == 200
    response = client.get("/v1/home", headers={"Origin": "https://mi.example.com"})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "origin_not_allowed"


# -- a receipt the owner uploads ---------------------------------------------------------------


def test_owner_upload_reports_the_payment_and_never_confirms_it(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, storage
) -> None:
    path = f"/v1/leases/{portfolio.lease.id}/receipts"
    files = {"file": ("recibo.jpg", JPEG_BYTES, "image/jpeg")}
    data = {"amount": "25000.00", "paid_on": "2026-11-22"}
    body = ok(client, "POST", path, owner.headers, data=data, files=files).json()
    assert body["status"] == "reported"
    payment = db_session.get(Payment, body["payment_id"])
    assert payment.status == PaymentStatus.REPORTED and payment.confirmed_at is None
    assert storage.read(payment.file_key) == JPEG_BYTES
    item = open_items(db_session, portfolio.lease)[InboxItemType.PAYMENT_TO_CONFIRM]
    assert item.payment_id == payment.id
    # What is owed doesn't change until the owner confirms it.
    pending = page(client, db_session, portfolio.lease)
    assert (pending["state"], pending["amount_due"]) == ("pending_confirmation", "25000.00")
    ok(client, "POST", f"/v1/payments/{payment.id}/confirm", owner.headers)
    assert page(client, db_session, portfolio.lease)["state"] == "paid"

    tomorrow = data | {"paid_on": "2026-11-24"}
    future = client.post(path, headers=owner.headers, data=tomorrow, files=files)
    assert future.status_code == 422 and future.json()["detail"]["code"] == "future_date"
