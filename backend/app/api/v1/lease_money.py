"""What the owner does with a contract's money: "Registrar pago", "Ajustar balance", an agreed
date, and "Desvincular", which needs the balance at zero."""

import datetime as dt
import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Header, Response, status
from pydantic import BaseModel, Field, StringConstraints

from app.api.deps import CurrentAuth, DbSession, get_owned
from app.api.errors import COMMON_RESPONSES, ErrorResponse, api_error, conflict
from app.core.timezone import local_today
from app.domain.formatting import format_day_month, format_days, format_dop, month_name
from app.domain.ledger import ZERO, Debit, DebitKind
from app.domain.periods import period_of
from app.domain.unlink import ExitPlan
from app.models import Lease, Organization, Tenant
from app.models.enums import PaymentMethod, PaymentStatus
from app.schemas.common import PositiveMoney
from app.schemas.properties import PromiseOut, StatusOut
from app.services import adjustments, payments, promises
from app.services import unlink as unlinking
from app.services.lease_state import load_lease_state
from app.services.messaging import first_name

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
    assert payment.method is not None and payment.paid_on is not None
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


# -- ajustar balance ---------------------------------------------------------------------------


class AdjustmentIn(BaseModel):
    """ "Se fue sin pagar", "Acordamos medio mes"... Positive amount; ``direction`` says if the
    tenant owes less or more."""

    amount: PositiveMoney
    direction: adjustments.Direction
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]


class AdjustmentOut(BaseModel):
    entry_id: uuid.UUID
    amount: Decimal
    direction: adjustments.Direction
    reason: str
    # Positive: the tenant owes it. Negative: a credit in their favour.
    balance: Decimal
    lease_status: StatusOut


@router.post(
    "/{lease_id}/adjustments",
    response_model=AdjustmentOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="adjustBalance",
    tags=["payments"],
    responses={
        200: {"model": AdjustmentOut, "description": "Already written with this key"},
        409: {"model": ErrorResponse, "description": "idempotency_conflict"},
    },
)
def adjust_balance(
    lease_id: uuid.UUID,
    data: AdjustmentIn,
    auth: CurrentAuth,
    db: DbSession,
    response: Response,
    idempotency_key: Annotated[uuid.UUID, Header()],
) -> AdjustmentOut:
    """Works on contracts that ended too: it is how a former tenant's debt is closed."""
    lease = get_owned(db, Lease, lease_id, auth.org_id, for_update=True)
    org = db.get(Organization, auth.org_id)
    assert org is not None
    amount = adjustments.signed(data.amount, data.direction)
    try:
        entry = adjustments.find_by_key(db, lease, idempotency_key, amount, data.reason)
    except adjustments.AdjustmentKeyConflictError:
        raise conflict(
            "idempotency_conflict", "Ese ajuste ya se guardó con otros datos. Revisa el historial."
        ) from None
    if entry is not None:
        response.status_code = status.HTTP_200_OK
    else:
        entry = adjustments.adjust_balance(
            db,
            lease,
            org,
            amount=amount,
            reason=data.reason,
            key=idempotency_key,
            user_id=auth.user.id,
        )
        db.commit()
    state = load_lease_state(db, lease, local_today(org.timezone), org.timezone)
    return AdjustmentOut(
        entry_id=entry.id,
        amount=data.amount,
        direction=data.direction,
        reason=data.reason,
        balance=state.balance.total,
        lease_status=StatusOut.of(state.visible),
    )


# -- desvincular -------------------------------------------------------------------------------


class ExitLineOut(BaseModel):
    """ "Renta de diciembre"."""

    text: str
    amount: Decimal


class UnlinkPreviewOut(BaseModel):
    moved_out_on: dt.date
    # "La renta de diciembre cuenta completa: RD$30,000."
    exit_month: str | None
    exit_rent: Decimal | None
    # What is left to pay, oldest first. It adds up to ``owed``, credits already applied.
    pending: list[ExitLineOut]
    owed: Decimal
    credit_in_favour: Decimal
    # Charges of the months after they left. They are cancelled, not deleted.
    cancelled: list[ExitLineOut]
    can_unlink: bool
    # What to tell the owner before going on, if anything.
    warning: str | None


class UnlinkIn(BaseModel):
    moved_out_on: dt.date
    # "Desvincular de todas formas", after a 409 credit_in_favour.
    confirm: bool = False


class UnlinkedOut(BaseModel):
    lease_id: uuid.UUID
    is_active: bool
    end_date: dt.date
    credit_in_favour: Decimal


def _line(debit: Debit, amount: Decimal) -> ExitLineOut:
    month = month_name(debit.period)
    texts = {DebitKind.RENT: f"Renta de {month}", DebitKind.LATE_FEE: f"Mora de {month}"}
    return ExitLineOut(text=texts.get(debit.kind, "Balance pendiente"), amount=amount)


def _exit_warning(plan: ExitPlan, name: str) -> str | None:
    if plan.owed > ZERO:
        return (
            f"{name} debe {format_dop(plan.owed)}. Para desvincularlo, registra su pago o ajusta "
            "el balance."
        )
    if plan.credit > ZERO:
        return (
            f"{name} tiene {format_dop(plan.credit)} a favor. Devuélveselos antes de desvincular."
        )
    return None


def _preview(plan: ExitPlan, name: str) -> UnlinkPreviewOut:
    exit_month = None
    if plan.exit_rent is not None:
        exit_month = (
            f"La renta de {month_name(period_of(plan.moved_out_on))} cuenta completa: "
            f"{format_dop(plan.exit_rent)}."
        )
    return UnlinkPreviewOut(
        moved_out_on=plan.moved_out_on,
        exit_month=exit_month,
        exit_rent=plan.exit_rent,
        pending=[_line(d.debit, d.outstanding) for d in plan.pending],
        owed=plan.owed,
        credit_in_favour=plan.credit,
        cancelled=[_line(d, d.amount) for d in plan.cancelled],
        can_unlink=plan.owed == ZERO,
        warning=_exit_warning(plan, name),
    )


def _active(db: DbSession, lease_id: uuid.UUID, org_id: uuid.UUID, *, lock: bool) -> Lease:
    lease = get_owned(db, Lease, lease_id, org_id, for_update=lock)
    if not lease.is_active:
        raise conflict("lease_inactive", "Este contrato ya terminó.")
    return lease


def _names(db: DbSession, lease: Lease) -> tuple[Organization, str]:
    org = db.get(Organization, lease.organization_id)
    tenant = db.get(Tenant, lease.tenant_id)
    assert org is not None and tenant is not None
    return org, first_name(tenant.full_name)


@router.get(
    "/{lease_id}/unlink",
    response_model=UnlinkPreviewOut,
    operation_id="previewUnlink",
    tags=["leases"],
    responses={409: {"model": ErrorResponse, "description": "lease_inactive"}},
)
def preview_unlink(
    lease_id: uuid.UUID, moved_out_on: dt.date, auth: CurrentAuth, db: DbSession, response: Response
) -> UnlinkPreviewOut:
    """What the owner sees before "Desvincular". It changes nothing."""
    lease = _active(db, lease_id, auth.org_id, lock=False)
    org, name = _names(db, lease)
    try:
        plan = unlinking.plan_unlink(db, lease, org, moved_out_on)
    except unlinking.ExitDateError as error:
        raise api_error(422, "invalid_exit_date", error.message, field="moved_out_on") from None
    response.headers["Cache-Control"] = "no-store"
    return _preview(plan, name)


@router.post(
    "/{lease_id}/unlink",
    response_model=UnlinkedOut,
    operation_id="unlinkTenant",
    tags=["leases"],
    responses={
        409: {
            "model": ErrorResponse,
            "description": "balance_owed, credit_in_favour, lease_inactive",
        }
    },
)
def unlink_tenant(
    lease_id: uuid.UUID, data: UnlinkIn, auth: CurrentAuth, db: DbSession
) -> UnlinkedOut:
    """The contract ends and the unit is vacant. Only with nothing owed; a 409 changes nothing."""
    lease = _active(db, lease_id, auth.org_id, lock=True)
    org, name = _names(db, lease)
    try:
        plan = unlinking.unlink_tenant(
            db, lease, org, data.moved_out_on, user_id=auth.user.id, confirm=data.confirm
        )
    except unlinking.ExitDateError as error:
        raise api_error(422, "invalid_exit_date", error.message, field="moved_out_on") from None
    except unlinking.BalanceOwedError as error:
        raise conflict(
            "balance_owed",
            _exit_warning(error.plan, name) or "",
            amount=str(error.plan.owed),
            summary=_preview(error.plan, name).model_dump(mode="json"),
        ) from None
    except unlinking.CreditInFavourError as error:
        raise conflict(
            "credit_in_favour",
            _exit_warning(error.plan, name) or "",
            amount=str(error.plan.credit),
            summary=_preview(error.plan, name).model_dump(mode="json"),
        ) from None
    db.commit()
    assert lease.end_date is not None
    return UnlinkedOut(
        lease_id=lease.id,
        is_active=lease.is_active,
        end_date=lease.end_date,
        credit_in_favour=plan.credit,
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
