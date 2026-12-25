"""Fotos y documentos of a contract: upload, list and download. They never change the balance."""

import datetime as dt
import uuid
from enum import StrEnum
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Response, UploadFile, status

from app.api.deps import CurrentAuth, DbSession, get_owned
from app.api.errors import COMMON_RESPONSES, ErrorResponse, api_error, not_found
from app.domain.media import MAX_RECEIPT_BYTES, RejectReason
from app.models import Lease, Payment
from app.models.enums import DocumentType
from app.schemas.common import ApiModel
from app.services import attachments
from app.services.storage import get_storage

router = APIRouter(prefix="/leases", tags=["attachments"], responses=COMMON_RESPONSES)


class AttachmentType(StrEnum):
    """What the owner can choose: comprobante, contrato, estado del apartamento, otro."""

    RECEIPT = DocumentType.RECEIPT.value
    LEASE_CONTRACT = DocumentType.LEASE_CONTRACT.value
    UNIT_CONDITION = DocumentType.UNIT_CONDITION.value
    OTHER = DocumentType.OTHER.value


class AttachmentOut(ApiModel):
    id: uuid.UUID
    type: DocumentType
    payment_id: uuid.UUID | None
    note: str | None
    original_filename: str
    content_type: str
    uploaded_at: dt.datetime


def file_rejected(reason: RejectReason) -> HTTPException:
    """What the owner reads when a file is not a photo or a PDF by its content."""
    if reason == RejectReason.TOO_LARGE:
        return api_error(
            413, "file_too_large", "El archivo pasa de 10 MB. Prueba con uno más pequeño."
        )
    return api_error(
        422,
        "file_not_accepted",
        "No pudimos abrir ese archivo. Sube una foto (JPG o PNG) o un PDF.",
    )


@router.post(
    "/{lease_id}/attachments",
    response_model=AttachmentOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="uploadAttachment",
    responses={413: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
def upload_attachment(
    lease_id: uuid.UUID,
    file: UploadFile,
    type: Annotated[AttachmentType, Form()],
    auth: CurrentAuth,
    db: DbSession,
    note: Annotated[str | None, Form(max_length=500)] = None,
    payment_id: Annotated[uuid.UUID | None, Form()] = None,
) -> AttachmentOut:
    """Only a file with its note: recording a payment is another action."""
    lease = get_owned(db, Lease, lease_id, auth.org_id)
    if payment_id is not None:
        payment = get_owned(db, Payment, payment_id, auth.org_id)
        if payment.lease_id != lease.id:
            raise not_found()
    try:
        document = attachments.add_attachment(
            db,
            lease,
            content=file.file.read(MAX_RECEIPT_BYTES + 1),
            declared_mime=file.content_type,
            filename=file.filename,
            type_=DocumentType(type.value),
            note=(note or "").strip() or None,
            payment_id=payment_id,
            user_id=auth.user.id,
        )
    except attachments.FileNotAcceptedError as rejected:
        raise file_rejected(rejected.reason) from None
    db.commit()
    return AttachmentOut.model_validate(document)


@router.get(
    "/{lease_id}/attachments",
    response_model=list[AttachmentOut],
    operation_id="listAttachments",
)
def list_attachments(
    lease_id: uuid.UUID, auth: CurrentAuth, db: DbSession, response: Response
) -> list[AttachmentOut]:
    lease = get_owned(db, Lease, lease_id, auth.org_id)
    response.headers["Cache-Control"] = "no-store"
    return [AttachmentOut.model_validate(d) for d in attachments.list_attachments(db, lease)]


@router.get(
    "/{lease_id}/attachments/{attachment_id}/file",
    operation_id="downloadAttachment",
    response_class=Response,
    responses={200: {"content": {"application/octet-stream": {}}, "description": "The file"}},
)
def download_attachment(
    lease_id: uuid.UUID, attachment_id: uuid.UUID, auth: CurrentAuth, db: DbSession
) -> Response:
    """Only for the signed-in owner of this organization, and never kept in a cache."""
    lease = get_owned(db, Lease, lease_id, auth.org_id)
    document = attachments.find_attachment(db, lease, attachment_id)
    if document is None:
        raise not_found()
    try:
        content = get_storage().read(document.file_key)
    except FileNotFoundError:
        raise not_found("No encontramos ese archivo.") from None
    return Response(
        content=content,
        media_type=document.content_type,
        headers={
            "Content-Disposition": "attachment; "
            f"filename*=UTF-8''{quote(document.original_filename, safe='')}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
