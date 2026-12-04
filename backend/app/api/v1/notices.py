"""Avisos de hoy: notices ready for the owner to send from their own WhatsApp."""

import uuid

from fastapi import APIRouter, Response
from sqlalchemy import select

from app.api.deps import CurrentAuth, DbSession
from app.api.errors import COMMON_RESPONSES, ErrorResponse, conflict, not_found
from app.core.timezone import utc_now
from app.domain.messaging_rules import BlockReason
from app.models import Lease, Message
from app.models.enums import MessageChannel, MessageStatus
from app.schemas.notices import NoticeOut, NoticeSentOut
from app.services import messaging
from app.services.notices import list_notices

router = APIRouter(prefix="/notices", tags=["notices"], responses=COMMON_RESPONSES)


@router.get("", response_model=list[NoticeOut], operation_id="listNotices")
def get_notices(auth: CurrentAuth, db: DbSession, response: Response) -> list[NoticeOut]:
    notices = [NoticeOut.of(view) for view in list_notices(db, auth.org_id)]
    db.commit()  # a tenant without a link gets one here
    response.headers["Cache-Control"] = "no-store"  # the texts carry each tenant's link
    return notices


@router.post(
    "/{message_id}/sent",
    response_model=NoticeSentOut,
    operation_id="markNoticeSent",
    responses={409: {"model": ErrorResponse}},
)
def mark_sent(message_id: uuid.UUID, auth: CurrentAuth, db: DbSession) -> NoticeSentOut:
    message = db.scalar(
        select(Message)
        .where(
            Message.id == message_id,
            Message.organization_id == auth.org_id,
            Message.channel == MessageChannel.ASSISTED,
        )
        .with_for_update()
    )
    if message is None or message.expires_at is None:
        raise not_found()
    now = utc_now()
    if message.status == MessageStatus.SENT and message.sent_at is not None:
        return NoticeSentOut(message_id=message.id, sent_at=message.sent_at)  # a double tap
    if message.status == MessageStatus.EXPIRED or message.expires_at <= now:
        raise conflict("notice_expired", "Este aviso ya venció.")
    if message.status != MessageStatus.READY:
        raise conflict("notice_not_ready", "Este aviso ya no está en la lista.")
    lease = db.get(Lease, message.lease_id)
    assert lease is not None
    to = messaging.recipient_for_lease(db, lease)
    if BlockReason.CONSENT_REVOKED in messaging.check_notice(db, to, message, now).reasons:
        raise conflict(
            "tenant_opted_out",
            f"{to.full_name} pidió no recibir avisos. Quita este aviso de la lista.",
        )
    messaging.mark_notice_sent(db, message, to, auth.user.id)
    db.commit()
    assert message.sent_at is not None
    return NoticeSentOut(message_id=message.id, sent_at=message.sent_at)
