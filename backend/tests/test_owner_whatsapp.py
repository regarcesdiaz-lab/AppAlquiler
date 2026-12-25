"""v1: the tenant and the owner talk on the owner's own WhatsApp (link, QR and notices)."""

import base64
import datetime as dt
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
import segno
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    AssistantProfile,
    BankAccount,
    Lease,
    LedgerEntry,
    Message,
    PaymentPromise,
    TimelineEvent,
)
from app.models.enums import (
    AccountType,
    AssistantTone,
    LedgerEntryType,
    MessageStatus,
    NoticeChannel,
    PromiseCreator,
)
from app.services.messaging import send_welcome
from tests.api_utils import Owner, Portfolio, make_owner, make_portfolio, ok
from tests.factories import add, make_charge

SD = ZoneInfo("America/Santo_Domingo")
PHONE = "+18095550199"


def at(day: int, month: int = 11) -> dt.datetime:
    return dt.datetime(2026, month, day, 10, 0, tzinfo=SD)


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(at(2))  # Monday; the rent was due on Sunday the 1st and there are 3 days of grace
    owner = make_owner(db_session)
    owner.org.name = "Inversiones Rodríguez"
    owner.user.full_name = "Carmen Rodríguez"
    owner.user.whatsapp_phone = PHONE
    add(
        db_session,
        AssistantProfile(
            organization_id=owner.org.id, display_name="Lucía", tone=AssistantTone.CORDIAL
        ),
    )
    return owner


@pytest.fixture
def portfolio(db_session: Session, owner: Owner) -> Portfolio:
    p = make_portfolio(db_session, owner.org)
    p.building.name = "Residencial Las Palmas"
    p.bank_account.holder_name = "Carmen Rodríguez"
    db_session.commit()
    return p


def link(client: TestClient, owner: Owner, lease: Lease):
    return client.get(f"/v1/leases/{lease.id}/whatsapp-link", headers=owner.headers)


def remind(client: TestClient, owner: Owner, lease: Lease) -> str:
    body = ok(client, "POST", f"/v1/leases/{lease.id}/reminders", owner.headers).json()
    assert body["status"] == "ready"
    return body["notice"]["text"]


# -- link and QR -------------------------------------------------------------------------------


def test_the_link_opens_the_owners_chat_with_a_greeting(
    client: TestClient, owner: Owner, portfolio: Portfolio
) -> None:
    response = link(client, owner, portfolio.lease)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["text"] == "Hola, soy María, de Apto 1A, Residencial Las Palmas."
    url = urlsplit(body["url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "wa.me", "/18095550199")
    assert parse_qs(url.query) == {"text": [body["text"]]}
    prefix, _, data = body["qr_png"].partition(",")
    assert prefix == "data:image/png;base64"
    png = base64.b64decode(data)
    assert png.startswith(b"\x89PNG")
    # The QR says the link and nothing else.
    again = segno.make(body["url"], error="m", micro=False).png_data_uri(scale=8, border=4)
    assert base64.b64decode(again.partition(",")[2]) == png


def test_the_link_says_nothing_private(
    client: TestClient, owner: Owner, portfolio: Portfolio
) -> None:
    body = link(client, owner, portfolio.lease).json()
    seen = body["url"] + body["text"]
    ids = [portfolio.lease.id, portfolio.tenant.id, portfolio.unit.id, owner.org.id]
    assert not any(str(i) in seen or i.hex in seen for i in ids)
    for private in ("25,000", "25000", "RD$", "Fernández", "8095550101", "7801234567", "/i/"):
        assert private not in seen


def test_without_a_phone_it_says_what_to_do(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    owner.user.whatsapp_phone = None
    db_session.commit()
    response = link(client, owner, portfolio.lease)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "contact_phone_missing"
    assert response.json()["detail"]["message"] == (
        "Registra tu WhatsApp en Ajustes para crear el enlace."
    )


def test_each_organization_uses_its_own_phone(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    other = make_owner(db_session)
    other.user.whatsapp_phone = "+18295550177"
    theirs = make_portfolio(db_session, other.org, phone="+18095550188")
    db_session.commit()
    assert "wa.me/18095550199?" in link(client, owner, portfolio.lease).json()["url"]
    assert "wa.me/18295550177?" in link(client, other, theirs.lease).json()["url"]
    assert link(client, owner, theirs.lease).status_code == 404


def test_an_ended_lease_has_no_link(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    portfolio.lease.is_active = False
    portfolio.lease.end_date = dt.date(2026, 11, 1)
    db_session.commit()
    response = link(client, owner, portfolio.lease)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "lease_inactive"


def test_the_contact_phone_is_the_owners_until_they_choose_another(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    path = "/v1/settings/contact"
    assert ok(client, "GET", path, owner.headers).json() == {
        "contact_phone": None,
        "owner_phone": PHONE,
        "effective_phone": PHONE,
    }
    body = ok(client, "PUT", path, owner.headers, json={"contact_phone": "829 555 0144"}).json()
    assert body["contact_phone"] == body["effective_phone"] == "+18295550144"
    assert "wa.me/18295550144?" in link(client, owner, portfolio.lease).json()["url"]
    ok(client, "PUT", path, owner.headers, json={"contact_phone": None})
    assert f"wa.me/{PHONE[1:]}?" in link(client, owner, portfolio.lease).json()["url"]
    bad = client.put(path, headers=owner.headers, json={"contact_phone": "123"})
    assert bad.status_code == 422
    events = db_session.scalars(
        select(TimelineEvent).where(TimelineEvent.event_type == "settings.contact_phone_changed")
    ).all()
    assert len(events) == 2 and "0144" not in str([e.payload for e in events])


# -- the notice always matches the state the owner sees ----------------------------------------


@pytest.mark.parametrize("tone", list(AssistantTone))
@pytest.mark.parametrize("late_fee", [True, False])
def test_in_the_grace_days_the_text_is_gentle(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    tone: AssistantTone,
    late_fee: bool,
) -> None:
    portfolio.lease.late_fee_agreed = late_fee
    db_session.scalar(select(AssistantProfile)).tone = tone
    db_session.commit()
    text = remind(client, owner, portfolio.lease)
    assert "La renta de Apto 1A, por RD$25,000, venció el domingo 1 de noviembre." in text
    assert "atras" not in text.lower() and "Carmen, de Inversiones Rodríguez." in text
    assert ("sin mora hasta el miércoles 4 de noviembre." in text) is late_fee
    assert ("mora" in text) is late_fee
    assert text.startswith("Hola" if tone == AssistantTone.CORDIAL else "Saludos")


def test_a_rule_without_late_fee_promises_nothing(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    flexible = {"late_fee_type": "none", "late_fee_value": "0"}
    ok(client, "PUT", "/v1/settings/rule-set", owner.headers, json=flexible)
    assert portfolio.lease.late_fee_agreed is True
    assert "mora" not in remind(client, owner, portfolio.lease)


def test_the_firm_text_waits_for_the_grace_days_to_end(
    client: TestClient, owner: Owner, portfolio: Portfolio, freeze_time
) -> None:
    freeze_time(at(4))
    assert "atras" not in remind(client, owner, portfolio.lease)
    freeze_time(at(5))
    text = remind(client, owner, portfolio.lease)
    assert "tiene 4 días de atraso y el balance pendiente es RD$25,000." in text


@pytest.mark.parametrize(
    ("due_day", "expected"),
    [(2, "por RD$25,000, vence hoy."), (6, "por RD$25,000, vence el viernes 6 de noviembre.")],
)
def test_before_it_is_due(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    due_day: int,
    expected: str,
) -> None:
    portfolio.lease.due_day = due_day
    db_session.commit()
    assert f"La renta de Apto 1A, {expected}" in remind(client, owner, portfolio.lease)


def owe_more(db: Session, lease: Lease, what: str) -> None:
    if what == "two_months":
        make_charge(db, lease, period="2026-10")
    else:
        add(
            db,
            LedgerEntry(
                organization_id=lease.organization_id,
                lease_id=lease.id,
                type=LedgerEntryType.LATE_FEE,
                period="2026-11",
                amount=Decimal("1250.00"),
            ),
        )
    db.commit()


@pytest.mark.parametrize(
    ("what", "total"), [("late_fee", "RD$26,250"), ("two_months", "RD$50,000")]
)
def test_the_agreed_day_asks_for_everything_owed(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    freeze_time,
    what: str,
    total: str,
) -> None:
    freeze_time(at(12))
    owe_more(db_session, portfolio.lease, what)
    promise = PaymentPromise(
        organization_id=owner.org.id,
        lease_id=portfolio.lease.id,
        promised_date=dt.date(2026, 11, 12),
        created_by=PromiseCreator.OWNER,
    )
    add(db_session, promise)
    db_session.commit()
    text = remind(client, owner, portfolio.lease)
    expected = f"Hoy es la fecha que acordamos para el pago pendiente de Apto 1A, {total}."
    assert expected in text and "atras" not in text


# -- what the text takes from Ajustes ----------------------------------------------------------


def test_the_accounts_are_read_again_when_the_notice_is_shown(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    before = remind(client, owner, portfolio.lease)
    assert "No. 7801234567, a mi nombre, Carmen Rodríguez." in before

    def shown() -> str:
        (notice,) = ok(client, "GET", "/v1/notices", owner.headers).json()
        return notice["text"]

    second = BankAccount(
        organization_id=owner.org.id,
        bank_name="Banreservas",
        account_type=AccountType.CHECKING,
        account_number="9601112223",
        holder_name="Inversiones Rodríguez",
    )
    add(db_session, second)
    db_session.commit()
    assert "Puedes transferir a cualquiera de estas cuentas:\n- " in shown()
    assert "\n- Banco Popular, ahorros, No. 7801234567, a mi nombre, Carmen Rodríguez\n" in shown()
    assert "\n- Banreservas, corriente, No. 9601112223, a nombre de Inversiones" in shown()

    portfolio.bank_account.is_active = second.is_active = False
    db_session.commit()
    text = shown()
    assert "transferir" not in text and "780" not in text and "  " not in text


def test_the_welcome_is_signed_by_the_owner(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    message = send_welcome(db_session, portfolio.lease)
    db_session.commit()
    assert message.status == MessageStatus.READY
    (notice,) = ok(client, "GET", "/v1/notices", owner.headers).json()
    assert notice["text"].startswith(
        "Hola, María. Soy Carmen, de Inversiones Rodríguez. Por aquí te enviaré los avisos de la "
        "renta de Apto 1A, Residencial Las Palmas. Puedes transferir a "
    )
    assert "Lucía" not in notice["text"] and "asistente" not in notice["text"]


def test_a_welcome_queued_before_this_version_gets_the_new_text(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    message = send_welcome(db_session, portfolio.lease)
    message.payload = {k: v for k, v in message.payload.items() if k != "assisted"}
    db_session.commit()
    (notice,) = ok(client, "GET", "/v1/notices", owner.headers).json()
    assert "Soy Carmen, de Inversiones Rodríguez." in notice["text"]


def test_automatic_cannot_be_chosen(client: TestClient, db_session: Session, owner: Owner) -> None:
    path = "/v1/settings/notices"
    owner.org.notice_channel = NoticeChannel.AUTOMATIC  # chosen before it was turned off
    db_session.commit()
    assert ok(client, "GET", path, owner.headers).json() == {
        "channel": "assisted",
        "automatic_available": False,
    }
    response = client.put(path, headers=owner.headers, json={"channel": "automatic"})
    assert response.status_code == 409


def test_the_tone_is_enough_for_the_settings(client: TestClient, owner: Owner) -> None:
    path = "/v1/settings/assistant"
    body = ok(client, "PUT", path, owner.headers, json={"tone": "formal"}).json()
    assert body == {"display_name": "Lucía", "tone": "formal"}  # kept for the automatic channel


def test_what_was_sent_stays_in_the_history(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    remind(client, owner, portfolio.lease)
    portfolio.bank_account.account_number = "1112223334"
    db_session.commit()
    (notice,) = ok(client, "GET", "/v1/notices", owner.headers).json()
    ok(client, "POST", f"/v1/notices/{notice['message_id']}/sent", owner.headers)
    message = db_session.get(Message, notice["message_id"])
    assert message.body == notice["text"] and "1112223334" in message.body
