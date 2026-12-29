"""Properties, units, tenants and leases."""

import datetime as dt
import uuid
from decimal import Decimal
from typing import Annotated, Any, Self

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from app.domain.visible_status import VisibleState, VisibleStatus
from app.models.enums import (
    ActorType,
    ConsentMethod,
    InboxItemType,
    PaymentMethod,
    PromiseCreator,
    PropertyType,
)
from app.schemas.common import (
    ApiModel,
    ApiWarning,
    EmailAddress,
    Name,
    NonNegativeMoney,
    Phone,
    PositiveMoney,
)

MAX_UNITS_AT_ONCE = 200


def _text(max_length: int) -> StringConstraints:
    return StringConstraints(strip_whitespace=True, min_length=1, max_length=max_length)


PropertyName = Annotated[str, _text(120)]
Address = Annotated[str, _text(300)]
UnitCode = Annotated[str, _text(40)]


# -- properties --------------------------------------------------------------------------------


class PropertyIn(BaseModel):
    name: PropertyName
    type: PropertyType
    address: Address
    # "1A", "1B"... More can be added later. Always empty for a single house.
    units: list[UnitCode] = Field(default=[], max_length=MAX_UNITS_AT_ONCE)

    @model_validator(mode="after")
    def _units(self) -> Self:
        if self.type == PropertyType.SINGLE_HOUSE and self.units:
            raise ValueError("Una casa individual no lleva lista de unidades.")
        seen: set[str] = set()
        for code in self.units:
            if code.casefold() in seen:
                raise ValueError(f"La unidad {code} está repetida.")
            seen.add(code.casefold())
        return self


class PropertyUpdate(BaseModel):
    """What isn't sent (or is null) stays as it is."""

    name: PropertyName | None = None
    type: PropertyType | None = None
    address: Address | None = None


class PropertyRef(ApiModel):
    id: uuid.UUID
    name: str
    type: PropertyType
    address: str | None


# -- units -------------------------------------------------------------------------------------


class UnitIn(BaseModel):
    building_id: uuid.UUID
    code: UnitCode
    address: str | None = Field(default=None, max_length=300)


class UnitUpdate(BaseModel):
    building_id: uuid.UUID | None = None
    code: UnitCode | None = None
    address: str | None = Field(default=None, max_length=300)


class UnitOut(ApiModel):
    id: uuid.UUID
    building_id: uuid.UUID
    code: str
    address: str | None
    active_lease_id: uuid.UUID | None = None


# -- tenants -----------------------------------------------------------------------------------


class TenantIn(BaseModel):
    full_name: Name
    phone: Phone
    email: EmailAddress | None = None


class TenantUpdate(BaseModel):
    full_name: Name | None = None
    phone: Phone | None = None
    email: EmailAddress | None = None


class TenantOut(ApiModel):
    id: uuid.UUID
    full_name: str
    phone: str
    email: str | None


class TenantWriteOut(BaseModel):
    tenant: TenantOut
    warnings: list[ApiWarning] = []


# -- leases ------------------------------------------------------------------------------------


class MonthPaymentIn(BaseModel):
    paid_on: dt.date
    method: PaymentMethod


class PreviousBalanceIn(BaseModel):
    amount: PositiveMoney
    # Without it, the day last month's rent was due.
    due_on: dt.date | None = None


class NewLeaseIn(BaseModel):
    """What the owner answers when a tenant is added, from any screen."""

    rent_amount: PositiveMoney
    due_day: int = Field(ge=1, le=31)
    deposit_amount: NonNegativeMoney = Decimal("0.00")
    # No default on purpose: the interface must ask "¿El contrato pacta mora?".
    late_fee_agreed: bool
    # A contract from years ago, or already past its end, is fine: they still live there.
    start_date: dt.date
    end_date: dt.date | None = None
    rule_set_id: uuid.UUID | None = None
    # "¿Este mes ya está pagado?" No default: the app charges this month either way.
    current_month_paid: bool
    # When and how, if the owner remembers. Without it: "Pagado antes de usar la app".
    current_month_payment: MonthPaymentIn | None = None
    # "¿Te debe algo de antes?"
    previous_balance: PreviousBalanceIn | None = None
    # The owner confirms the contract has the WhatsApp consent clause (CLAUDE.md, rule 6).
    consent_confirmed: bool
    consent_evidence: str | None = Field(default=None, max_length=2000)

    @field_validator("consent_confirmed")
    @classmethod
    def _consent_required(cls, value: bool) -> bool:
        if not value:
            raise ValueError(
                "Para crear el contrato, confirma que el inquilino aceptó recibir mensajes "
                "por WhatsApp."
            )
        return value

    @model_validator(mode="after")
    def _check_lease(self) -> Self:
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("La fecha de fin no puede ser antes del inicio.")
        if self.current_month_payment is not None and not self.current_month_paid:
            raise ValueError("Marca que este mes ya está pagado para decir cuándo.")
        return self


class LeaseCreate(NewLeaseIn):
    unit_id: uuid.UUID
    # An existing tenant, or the data of a new one (exactly one of the two).
    tenant_id: uuid.UUID | None = None
    tenant: TenantIn | None = None

    @model_validator(mode="after")
    def _check_tenant(self) -> Self:
        if (self.tenant_id is None) == (self.tenant is None):
            raise ValueError("Indica un inquilino existente o los datos de uno nuevo, no ambos.")
        return self


class PropertyTenantIn(NewLeaseIn):
    """ "Agregar inquilino" from a property."""

    tenant: TenantIn
    # A vacant unit or the code of a new one. Neither for a single house: it has only one.
    unit_id: uuid.UUID | None = None
    new_unit_code: UnitCode | None = None

    @model_validator(mode="after")
    def _check_unit(self) -> Self:
        if self.unit_id is not None and self.new_unit_code is not None:
            raise ValueError("Elige una unidad vacía o crea una nueva, no ambas.")
        return self


class LeaseUpdate(BaseModel):
    rent_amount: PositiveMoney | None = None
    due_day: int | None = Field(default=None, ge=1, le=31)
    deposit_amount: NonNegativeMoney | None = None
    late_fee_agreed: bool | None = None
    end_date: dt.date | None = None
    rule_set_id: uuid.UUID | None = None


class LeaseOut(ApiModel):
    id: uuid.UUID
    unit_id: uuid.UUID
    tenant_id: uuid.UUID
    rule_set_id: uuid.UUID | None
    rent_amount: Decimal
    due_day: int
    deposit_amount: Decimal
    late_fee_agreed: bool
    start_date: dt.date
    end_date: dt.date | None
    # First month charged by the app, "AAAA-MM".
    billed_from: str
    is_active: bool


class StatusOut(ApiModel):
    """What the owner sees: the state, its label and the detail that goes next to it."""

    state: VisibleState
    label: str
    detail: str | None
    amount_due: Decimal
    days_late: int

    @classmethod
    def of(cls, status: VisibleStatus) -> "StatusOut":
        return cls.model_validate(status)


class LeaseSummary(LeaseOut):
    # None when the contract ended.
    status: StatusOut | None
    tenant_name: str
    tenant_phone: str
    unit_code: str
    unit_name: str
    building_id: uuid.UUID
    building_name: str


class LeaseWriteOut(BaseModel):
    lease: LeaseOut
    warnings: list[ApiWarning] = []


class PeriodBalanceOut(BaseModel):
    period: str
    charged: Decimal
    paid: Decimal
    outstanding: Decimal


class BalanceOut(BaseModel):
    total: Decimal
    credit_in_favour: Decimal
    by_period: list[PeriodBalanceOut]


class PunctualityMonth(BaseModel):
    period: str
    result: str


class PunctualityOut(BaseModel):
    months: list[PunctualityMonth]
    on_time_percent: int | None


class InboxItemOut(ApiModel):
    id: uuid.UUID
    lease_id: uuid.UUID | None
    payment_id: uuid.UUID | None
    payment_promise_id: uuid.UUID | None
    issue_id: uuid.UUID | None
    message_id: uuid.UUID | None
    type: InboxItemType
    summary: str
    priority: int
    created_at: dt.datetime


class ConsentOut(ApiModel):
    method: ConsentMethod
    granted_at: dt.datetime
    revoked_at: dt.datetime | None


class PromiseOut(ApiModel):
    id: uuid.UUID
    promised_date: dt.date
    amount: Decimal | None
    note: str | None
    created_by: PromiseCreator


class TimelineEventOut(ApiModel):
    id: uuid.UUID
    event_type: str
    actor_type: ActorType
    occurred_at: dt.datetime
    payload: dict[str, Any]


class TimelinePage(BaseModel):
    items: list[TimelineEventOut]
    next_cursor: str | None


class LeaseDetail(BaseModel):
    lease: LeaseOut
    tenant: TenantOut
    unit: UnitOut
    unit_name: str
    building: PropertyRef
    status: StatusOut
    balance: BalanceOut
    punctuality: PunctualityOut
    pending_action: InboxItemOut | None
    consent: ConsentOut | None
    active_promise: PromiseOut | None
    next_due_on: dt.date | None
    timeline: TimelinePage
