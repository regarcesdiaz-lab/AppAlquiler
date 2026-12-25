"""What the owner records on a contract: a payment ("Registrar pago") and an agreed date."""

import datetime as dt
import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Header, Response, status
from pydantic import BaseModel, Field

from app.api.deps import CurrentAuth, DbSession, get_owned
from app.api.errors import COMMON_RESPONSES, ErrorResponse, api_error, conflict
from app.core.timezone import local_today
from app.domain.formatting import format_day_month, format_days, format_dop
from app.models import Lease, Organization
from app.models.enums import PaymentMethod, PaymentStatus
from app.schemas.common import PositiveMoney
from app.schemas.properties import PromiseOut, StatusOut
from app.services import payments, promises
from app.services.lease_state import load_lease_state

router = APIRouter(prefix="/leases", responses=COMMON_RESPONSES)

OptionalText = Annotated[str | None, Field(default=None, max_length=500)]


def _clean(text: str | None) -> str | None:
    return (text or "").strip() or None


def _status(db: DbSession, lease: Lease, org: Organization) -> StatusOut:
    state = load_lease_state(db, lease, local_today(org.timezone), org.timezone)
    return StatusOut.of(state.visible)


# -- registrar pago ----------------------------------------------------------------------------


class PaymentIn(BaseModel):
    amount: PositiveMoney
    paid_on: dt.date
    method: PaymentMethod
    reference: str | None = Field(default=None, max_length=100)
    note: OptionalText
    # "Sí, es otro pago", after a 409 possible_duplicate.
    confirm: bool = False


class PaymentRecordedOut(BaseModel):
    payment_id: uuid.UUID
    amount: Decimal
    paid_on: dt.date
    method: PaymentMethod
    reference: str | None
    note: str | None
    status: PaymentStatus
    lease_status: StatusOut


@router.post(
    "/{lease_id}/payments",
    response_model=PaymentRecordedOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="recordPayment",
    tags=["payments"],
    responses={
        200: {"model": PaymentRecordedOut, "description": "Already recorded with this key"},
        409: {"model": ErrorResponse, "description": "possible_duplicate, idempotency_conflict"},
    },
)
def record_payment(
    lease_id: uuid.UUID,
    data: PaymentIn,
    auth: CurrentAuth,
    db: DbSession,
    response: Response,
    idempotency_key: Annotated[uuid.UUID, Header()],
) -> PaymentRecordedOut:
    """A payment the owner checked. It is confirmed at once. ``Idempotency-Key``: one UUID per
    form, sent again when the same tap is retried."""
    lease = get_owned(db, Lease, lease_id, auth.org_id, for_update=True)
    org = db.get(Organization, auth.org_id)
    assert org is not None
    values = payments.PaymentData(
        amount=data.amount,
        paid_on=data.paid_on,
        method=data.method,
        reference=_clean(data.reference),
        note=_clean(data.note),
    )
    try:
        payment = payments.find_by_key(db, lease, idempotency_key, values)
    except payments.IdempotencyConflictError:
        raise conflict(
            "idempotency_conflict", "Ese pago ya se registró con otros datos. Revisa el historial."
        ) from None
    if payment is not None:
        response.status_code = status.HTTP_200_OK
    else:
        if data.paid_on > local_today(org.timezone):
            raise api_error(422, "future_date", "La fecha del pago no puede ser en el futuro.")
        try:
            payment = payments.record_payment(
                db,
                lease,
                org,
                values,
                key=idempotency_key,
                user_id=auth.user.id,
                confirm=data.confirm,
            )
        except payments.PossibleDuplicateError as duplicate:
            raise conflict(
                "possible_duplicate",
                f"Ya registraste un pago de {format_dop(data.amount)} el "
                f"{format_day_month(data.paid_on)}. ¿Es otro pago?",
                payment_id=str(duplicate.payment.id),
            ) from None
        db.commit()
    assert payment.method is not None
    return PaymentRecordedOut(
        payment_id=payment.id,
        amount=payment.amount,
        paid_on=payment.paid_on,
        method=payment.method,
        reference=payment.reference,
        note=payment.note,
        status=payment.status,
        lease_status=_status(db, lease, org),
    )


# -- fecha acordada ----------------------------------------------------------------------------


class PromiseIn(BaseModel):
    promised_date: dt.date
    note: OptionalText
    # "Acordar de todas formas", after a 409 extension_over_limit.
    confirm: bool = False


class PromiseCreatedOut(BaseModel):
    promise: PromiseOut
    lease_status: StatusOut


@router.post(
    "/{lease_id}/promises",
    response_model=PromiseCreatedOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="agreePaymentDate",
    tags=["leases"],
    responses={409: {"model": ErrorResponse, "description": "extension_over_limit, nothing_owed"}},
)
def agree_payment_date(
    lease_id: uuid.UUID, data: PromiseIn, auth: CurrentAuth, db: DbSession
) -> PromiseCreatedOut:
    """The day the tenant agreed to pay. It replaces the previous agreement, if any."""
    lease = get_owned(db, Lease, lease_id, auth.org_id, for_update=True)
    if not lease.is_active:
        raise conflict("lease_inactive", "Este contrato ya terminó.")
    org = db.get(Organization, auth.org_id)
    assert org is not None
    try:
        promise = promises.agree_date(
            db,
            lease,
            org,
            date=data.promised_date,
            note=_clean(data.note),
            user_id=auth.user.id,
            confirm=data.confirm,
        )
    except promises.DateInPastError:
        raise api_error(422, "date_in_past", "La fecha acordada no puede ser pasada.") from None
    except promises.NothingOwedError:
        raise conflict("nothing_owed", "Este inquilino no debe nada ahora mismo.") from None
    except promises.OverLimitError as over:
        limit = (
            f"tu máximo es {format_days(over.max_days)}"
            if over.max_days
            else "tus reglas no dan prórroga"
        )
        raise conflict(
            "extension_over_limit",
            f"Esa fecha es {format_days(over.days)} después del vencimiento y {limit}. "
            "¿La acuerdas de todas formas?",
            days=over.days,
            max_days=over.max_days,
        ) from None
    db.commit()
    return PromiseCreatedOut(
        promise=PromiseOut.model_validate(promise), lease_status=_status(db, lease, org)
    )
