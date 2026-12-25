"""The tenant's portal: one page per lease, opened with a personal link and no password.

The token travels in ``X-Portal-Token``, never in a URL of the API. The lease and its
organization come only from the token: no route here takes an id, so there is nothing to guess
or to mix up. Cookies and bearer tokens of the owner mean nothing here, and the portal token
means nothing in the rest of the API.

Off in v1: every route answers 404 without PORTAL_ENABLED. They stay in the OpenAPI schema because
the portal's code in mobile/ is typed against it.

Every action calls the service WhatsApp uses (app.services.tenant_actions) and shows its answer.
"""

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import PORTAL_ONLY, DbSession, client_ip
from app.api.errors import ErrorResponse, api_error, too_many_attempts
from app.channels.whatsapp.templates import Tone
from app.core.rate_limit import (
    PORTAL_FAILURES_PER_IP,
    PORTAL_RECEIPTS_PER_LINK,
    PORTAL_WRITES_PER_LINK,
    Limit,
    RateLimiter,
    RateLimitExceededError,
    get_rate_limiter,
)
from app.core.timezone import local_today
from app.domain.formatting import format_long_date
from app.domain.media import MAX_RECEIPT_BYTES, PDF, RejectReason
from app.domain.status import TenantState
from app.models.enums import ConsentMethod, MessageContentType
from app.services import portal as portal_links
from app.services import tenant_actions
from app.services.messaging import Recipient, recipient_for_lease
from app.services.portal_page import NoticeState, load_page

MAX_DAYS_AHEAD = 60

RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "The link doesn't work (any reason)"},
    429: {"model": ErrorResponse, "description": "Too many attempts"},
}
router = APIRouter(prefix="/portal", tags=["portal"], responses=RESPONSES, dependencies=PORTAL_ONLY)

Limiter = Annotated[RateLimiter, Depends(get_rate_limiter)]


@dataclass
class PortalContext:
    opened: portal_links.OpenLink
    to: Recipient
    limiter: RateLimiter

    def count(self, limit: Limit) -> None:
        try:
            self.limiter.hit(limit, str(self.opened.link.id))
        except RateLimitExceededError as exc:
            raise too_many_attempts(exc.retry_after) from None


def open_portal(
    request: Request,
    db: DbSession,
    limiter: Limiter,
    x_portal_token: Annotated[str | None, Header()] = None,
) -> PortalContext:
    opened = portal_links.resolve(db, x_portal_token)
    if opened is None:
        try:
            limiter.hit(PORTAL_FAILURES_PER_IP, client_ip(request))
        except RateLimitExceededError as exc:
            raise too_many_attempts(exc.retry_after) from None
        raise api_error(
            404,
            "link_not_valid",
            "Este enlace ya no funciona. Pídele uno nuevo a tu propietario.",
        )
    return PortalContext(opened, recipient_for_lease(db, opened.lease), limiter)


Portal = Annotated[PortalContext, Depends(open_portal)]


class PortalAccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    bank_name: str
    account_type: str
    account_number: str
    holder_name: str


class PortalPaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    amount: Decimal
    paid_on: dt.date


class PortalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    tone: Tone
    first_name: str
    owner_name: str
    assistant_name: str
    apartment: str
    state: TenantState
    amount_due: Decimal
    days_late: int
    next_amount: Decimal
    next_due_on: dt.date
    promise_date: dt.date | None
    accounts: list[PortalAccountOut]
    payments: list[PortalPaymentOut]
    notices: NoticeState
    today: dt.date
    max_other_date: dt.date


class PortalAnswer(BaseModel):
    """What the assistant answers, in the tenant's tone."""

    message: str


class OtherDateIn(BaseModel):
    date: dt.date
    note: str | None = Field(default=None, max_length=300)


class PortalMessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class PortalNoticesIn(BaseModel):
    state: Literal["on", "off"]


class PortalNoticesOut(PortalAnswer):
    notices: NoticeState


@router.get("", response_model=PortalOut, operation_id="getPortal")
def get_portal(portal: Portal, db: DbSession) -> PortalOut:
    portal_links.record_opened(db, portal.opened)
    page = load_page(db, portal.to)
    db.commit()
    return PortalOut.model_validate(
        {
            **vars(page),
            "accounts": [vars(a) for a in page.accounts],
            "payments": [vars(p) for p in page.payments],
            "max_other_date": page.today + dt.timedelta(days=MAX_DAYS_AHEAD),
        }
    )


@router.post(
    "/receipts",
    response_model=PortalAnswer,
    status_code=201,
    operation_id="sendPortalReceipt",
    responses={413: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
def send_receipt(file: UploadFile, portal: Portal, db: DbSession) -> PortalAnswer:
    portal.count(PORTAL_RECEIPTS_PER_LINK)
    content = file.file.read(MAX_RECEIPT_BYTES + 1)
    is_pdf = file.content_type == PDF
    message = tenant_actions.store_portal_message(
        db,
        portal.to,
        "[Documento]" if is_pdf else "[Imagen]",
        kind="receipt",
        content_type=MessageContentType.DOCUMENT if is_pdf else MessageContentType.IMAGE,
    )
    check, answer = tenant_actions.receive_receipt(
        db, portal.to, message, content, file.content_type
    )
    db.commit()  # a rejected file stays in the timeline too, like on WhatsApp
    if not check.accepted:
        if check.reason == RejectReason.TOO_LARGE:
            raise api_error(413, "file_too_large", answer.text)
        raise api_error(422, "file_not_accepted", answer.text)
    return PortalAnswer(message=answer.text)


@router.post(
    "/other-date",
    response_model=PortalAnswer,
    status_code=201,
    operation_id="askPortalOtherDate",
    responses={422: {"model": ErrorResponse}},
)
def ask_other_date(data: OtherDateIn, portal: Portal, db: DbSession) -> PortalAnswer:
    portal.count(PORTAL_WRITES_PER_LINK)
    today = local_today(portal.to.org.timezone)
    if not today <= data.date <= today + dt.timedelta(days=MAX_DAYS_AHEAD):
        raise api_error(
            422,
            "date_out_of_range",
            f"La fecha debe ser de hoy en adelante, hasta {MAX_DAYS_AHEAD} días.",
        )
    note = (data.note or "").strip() or None
    body = f"Pagaré el {format_long_date(data.date)}." + (f" {note}" if note else "")
    tenant_actions.store_portal_message(db, portal.to, body, kind="other_date")
    answer = tenant_actions.ask_other_date(db, portal.to, data.date, note, from_portal=True)
    db.commit()
    return PortalAnswer(message=answer.text)


@router.post(
    "/messages",
    response_model=PortalAnswer,
    status_code=201,
    operation_id="sendPortalMessage",
    responses={422: {"model": ErrorResponse}},
)
def send_message(data: PortalMessageIn, portal: Portal, db: DbSession) -> PortalAnswer:
    portal.count(PORTAL_WRITES_PER_LINK)
    text = data.text.strip()
    if not text:
        raise api_error(422, "empty_message", "El mensaje está vacío.")
    tenant_actions.store_portal_message(db, portal.to, text, kind="message")
    answer = tenant_actions.write_to_owner(db, portal.to, text, from_portal=True)
    db.commit()
    return PortalAnswer(message=answer.text)


@router.post("/notices", response_model=PortalNoticesOut, operation_id="setPortalNotices")
def set_notices(data: PortalNoticesIn, portal: Portal, db: DbSession) -> PortalNoticesOut:
    """Stop the notices (same as BAJA) or turn them back on (same as ALTA)."""
    to = portal.to
    params = {"nombre": to.first_name, "propietario": to.org.name}
    if data.state == "off":
        # Never limited: stopping has to work every time.
        tenant_actions.opt_out(db, to, by="portal")
        answer = tenant_actions.text_answer(to, "portal_opt_out", params)
    else:
        portal.count(PORTAL_WRITES_PER_LINK)
        tenant_actions.opt_in(
            db,
            to,
            method=ConsentMethod.PORTAL,
            evidence="Volvió a activar los avisos desde su enlace personal",
        )
        answer = tenant_actions.text_answer(to, "portal_opt_in", params)
    db.commit()
    return PortalNoticesOut(message=answer.text, notices=data.state)
