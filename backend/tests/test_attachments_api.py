"""Fotos y documentos: kept with the contract, private, and never money."""

import datetime as dt
import uuid
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Document, InboxItem, LedgerEntry, Payment, TimelineEvent
from app.services.storage import LocalStorage
from tests.api_utils import PASSWORD, Owner, Portfolio, make_owner, make_portfolio, ok
from tests.factories import make_lease, make_payment
from tests.whatsapp_utils import EXE_BYTES, JPEG_BYTES, PDF_BYTES, PNG_BYTES

SD = ZoneInfo("America/Santo_Domingo")


@pytest.fixture
def owner(db_session: Session, freeze_time) -> Owner:
    freeze_time(dt.datetime(2026, 11, 23, 10, 0, tzinfo=SD))
    return make_owner(db_session, with_password=True)


@pytest.fixture
def portfolio(db_session: Session, owner: Owner) -> Portfolio:
    p = make_portfolio(db_session, owner.org)
    db_session.commit()
    return p


def upload(
    client: TestClient,
    owner: Owner,
    lease_id: object,
    content: bytes = JPEG_BYTES,
    mime: str = "image/jpeg",
    name: str = "comprobante.jpg",
    **form,
):
    return client.post(
        f"/v1/leases/{lease_id}/attachments",
        headers=owner.headers,
        files={"file": (name, content, mime)},
        data={"type": "receipt", **form},
    )


def money(db: Session) -> tuple:
    """Everything a file must not touch."""
    ledger = db.execute(select(func.count(), func.sum(LedgerEntry.amount))).one()
    payments = db.execute(select(Payment.id, Payment.status).order_by(Payment.id)).all()
    return tuple(ledger), [tuple(p) for p in payments], db.scalar(select(func.count(InboxItem.id)))


@pytest.mark.parametrize("kind", ["receipt", "lease_contract", "unit_condition", "other"])
@pytest.mark.parametrize(
    ("content", "mime"),
    [(JPEG_BYTES, "image/jpeg"), (PNG_BYTES, "image/png"), (PDF_BYTES, "application/pdf")],
)
def test_a_file_is_kept_and_changes_no_balance(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    kind: str,
    content: bytes,
    mime: str,
) -> None:
    lease_path = f"/v1/leases/{portfolio.lease.id}"
    before = money(db_session), ok(client, "GET", lease_path, owner.headers).json()["balance"]
    response = upload(client, owner, portfolio.lease.id, content, mime, type=kind, note=" De nov. ")
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["type"], body["note"], body["content_type"]) == (kind, "De nov.", mime)
    after = money(db_session), ok(client, "GET", lease_path, owner.headers).json()["balance"]
    assert after == before

    listed = client.get(f"{lease_path}/attachments", headers=owner.headers)
    assert listed.json() == [body] and listed.headers["cache-control"] == "no-store"
    file = client.get(f"{lease_path}/attachments/{body['id']}/file", headers=owner.headers)
    assert file.content == content and file.headers["content-type"] == mime
    assert file.headers["cache-control"] == "private, no-store"
    assert file.headers["x-content-type-options"] == "nosniff"
    assert file.headers["content-disposition"].startswith("attachment;")
    event = db_session.scalar(
        select(TimelineEvent).where(TimelineEvent.event_type == "attachment.added")
    )
    assert event.lease_id == portfolio.lease.id and event.payload["type"] == kind


def test_it_can_belong_to_a_payment_of_the_same_contract(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    body = upload(client, owner, portfolio.lease.id, payment_id=str(portfolio.payment.id)).json()
    assert body["payment_id"] == str(portfolio.payment.id)
    another = make_lease(db_session, owner.org)
    foreign = make_payment(db_session, another)
    stranger = make_owner(db_session)
    theirs = make_portfolio(db_session, stranger.org, phone="+18095550188").payment
    db_session.commit()
    for payment_id in (foreign.id, theirs.id, uuid.uuid4()):
        response = upload(client, owner, portfolio.lease.id, payment_id=str(payment_id))
        assert response.status_code == 404
    assert db_session.scalar(select(func.count(Document.id))) == 1


@pytest.mark.parametrize(
    ("content", "mime"),
    [
        (EXE_BYTES, "image/jpeg"),
        (PDF_BYTES, "image/png"),
        (b"", "image/jpeg"),
        (b"<svg/>", "image/svg+xml"),
    ],
)
def test_the_content_decides_what_is_accepted(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio, content, mime
) -> None:
    response = upload(client, owner, portfolio.lease.id, content, mime)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "file_not_accepted"
    assert db_session.scalar(select(func.count(Document.id))) == 0


def test_too_large_or_of_an_unknown_type(
    client: TestClient, owner: Owner, portfolio: Portfolio
) -> None:
    big = JPEG_BYTES + b"\x00" * (10 * 1024 * 1024)
    assert upload(client, owner, portfolio.lease.id, big).status_code == 413
    assert upload(client, owner, portfolio.lease.id, type="id_card").status_code == 422
    assert upload(client, owner, portfolio.lease.id, note="x" * 501).status_code == 422


def test_the_name_of_the_file_is_only_a_name(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    name = "../../etc/Contrato señora Peña.pdf"
    body = upload(
        client, owner, portfolio.lease.id, PDF_BYTES, "application/pdf", name, type="lease_contract"
    ).json()
    assert body["original_filename"] == "Contrato señora Peña.pdf"
    document = db_session.get(Document, body["id"])
    assert document.file_key == f"org/{owner.org.id}/documents/{document.id}.pdf"
    path = f"/v1/leases/{portfolio.lease.id}/attachments/{body['id']}/file"
    header = client.get(path, headers=owner.headers).headers["content-disposition"]
    assert header == "attachment; filename*=UTF-8''Contrato%20se%C3%B1ora%20Pe%C3%B1a.pdf"


def test_only_the_owner_of_the_organization_gets_the_file(
    client: TestClient, db_session: Session, owner: Owner, portfolio: Portfolio
) -> None:
    file_id = upload(client, owner, portfolio.lease.id).json()["id"]
    other = make_owner(db_session)
    theirs = make_portfolio(db_session, other.org, phone="+18095550188")
    second = make_lease(db_session, owner.org)
    db_session.commit()

    def get(lease_id: object, headers: dict) -> int:
        path = f"/v1/leases/{lease_id}/attachments/{file_id}/file"
        return client.get(path, headers=headers).status_code

    assert get(portfolio.lease.id, owner.headers) == 200
    assert get(portfolio.lease.id, {}) == 401
    assert get(portfolio.lease.id, other.headers) == 404
    assert get(theirs.lease.id, other.headers) == 404  # through their own contract
    assert get(second.id, owner.headers) == 404  # not a file of that contract
    assert upload(client, other, portfolio.lease.id).status_code == 404


def test_deleting_the_account_deletes_the_files(
    client: TestClient,
    db_session: Session,
    owner: Owner,
    portfolio: Portfolio,
    storage: LocalStorage,
) -> None:
    upload(client, owner, portfolio.lease.id)
    key = db_session.scalar(select(Document.file_key))
    assert storage.read(key) == JPEG_BYTES
    body = {"password": PASSWORD, "confirm": "ELIMINAR"}
    ok(client, "DELETE", "/v1/me/account", owner.headers, json=body)
    with pytest.raises(FileNotFoundError):
        storage.read(key)
    assert db_session.scalar(select(func.count(Document.id))) == 0
