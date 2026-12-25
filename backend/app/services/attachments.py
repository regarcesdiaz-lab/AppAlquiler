"""Fotos y documentos: files the owner keeps with a contract.

A file is only a file (rule 3): nothing here creates a payment or touches the ledger, even when
it is a receipt or belongs to a payment. Same content check and storage as every other upload.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.timezone import utc_now
from app.domain.media import EXTENSIONS, RejectReason, check_receipt_file
from app.models import Document, Lease
from app.models.enums import DocumentType
from app.services.storage import get_storage, organization_prefix
from app.services.timeline import record_event

FILENAME_MAX = 255


class FileNotAcceptedError(Exception):
    def __init__(self, reason: RejectReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def _clean_filename(name: str | None, extension: str) -> str:
    """The owner's name for the file, without folders or control characters."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(c for c in base if c.isprintable()).strip()
    return base[-FILENAME_MAX:] or f"archivo.{extension}"


def add_attachment(
    db: Session,
    lease: Lease,
    *,
    content: bytes,
    declared_mime: str | None,
    filename: str | None,
    type_: DocumentType,
    note: str | None,
    payment_id: uuid.UUID | None,
    user_id: uuid.UUID,
) -> Document:
    """The caller checked that the payment, if any, belongs to this lease."""
    check = check_receipt_file(content, declared_mime)
    if check.reason is not None:
        raise FileNotAcceptedError(check.reason)
    assert check.detected is not None
    extension = EXTENSIONS[check.detected]
    document_id = uuid.uuid4()
    now = utc_now()
    document = Document(
        id=document_id,
        organization_id=lease.organization_id,
        lease_id=lease.id,
        type=type_,
        payment_id=payment_id,
        note=note,
        file_key=f"{organization_prefix(lease.organization_id)}/documents/{document_id}.{extension}",
        original_filename=_clean_filename(filename, extension),
        content_type=check.detected,
        uploaded_by_user_id=user_id,
        uploaded_at=now,
        created_at=now,
    )
    db.add(document)
    db.flush()
    get_storage().save(document.file_key, content, check.detected)
    record_event(
        db,
        lease.organization_id,
        "attachment.added",
        lease=lease,
        user_id=user_id,
        attachment_id=document.id,
        type=type_.value,
        payment_id=payment_id,
        note=note,
    )
    return document


def list_attachments(db: Session, lease: Lease) -> Sequence[Document]:
    return db.scalars(
        select(Document)
        .where(Document.organization_id == lease.organization_id, Document.lease_id == lease.id)
        .order_by(Document.uploaded_at.desc(), Document.id)
    ).all()


def find_attachment(db: Session, lease: Lease, attachment_id: uuid.UUID) -> Document | None:
    return db.scalar(
        select(Document).where(
            Document.id == attachment_id,
            Document.organization_id == lease.organization_id,
            Document.lease_id == lease.id,
        )
    )
