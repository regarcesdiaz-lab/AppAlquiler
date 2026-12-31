"""Cobros: the month's rent by property, and the same as a PDF."""

import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.responses import Response
from pydantic import BaseModel

from app.api.deps import CurrentAuth, DbSession, get_owned
from app.api.errors import COMMON_RESPONSES
from app.api.v1.properties import FormerDebtOut
from app.models import Building, Organization
from app.models.enums import PaymentStatus
from app.schemas.properties import PropertyRef, StatusOut
from app.services.collections import MonthCollections, PropertyMonth, TenantMonth, load_month
from app.services.report import payment_text, report_pdf

router = APIRouter(prefix="/collections", tags=["collections"], responses=COMMON_RESPONSES)

# "AAAA-MM"; without it, this month.
Month = Annotated[str | None, Query(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")]


class TotalsOut(BaseModel):
    """The month's rent: expected = collected + adjusted + outstanding, in every row and in the
    total."""

    expected: Decimal
    collected: Decimal
    # Forgiven with "Ajustar balance". It isn't money received.
    adjusted: Decimal
    outstanding: Decimal
    # Every payment dated this month, whatever it covered: to compare with the bank.
    received: Decimal
    # Late fees and other months, as of today.
    other_debt: Decimal

    @classmethod
    def values(cls, item: TenantMonth | PropertyMonth | MonthCollections) -> dict[str, Decimal]:
        return {
            "expected": item.rent.expected,
            "collected": item.rent.collected,
            "adjusted": item.rent.adjusted,
            "outstanding": item.rent.outstanding,
            "received": item.received,
            "other_debt": item.other_debt,
        }


class CollectionPaymentOut(BaseModel):
    payment_id: uuid.UUID
    amount: Decimal
    # What it covered of this month's rent: 0 if it was for something else, or voided.
    applied: Decimal
    # "4 dic, Transferencia" or "Pagado antes de usar la app".
    text: str
    status: PaymentStatus


class CollectionTenantOut(TotalsOut):
    lease_id: uuid.UUID
    tenant_name: str
    unit_name: str
    # None: they aren't a tenant any more.
    status: StatusOut | None
    payments: list[CollectionPaymentOut]


class CollectionPropertyOut(TotalsOut):
    property: PropertyRef
    tenants: list[CollectionTenantOut]
    former_debt: FormerDebtOut | None


class CollectionsOut(TotalsOut):
    month: str
    properties: list[CollectionPropertyOut]


def _tenant_out(item: TenantMonth) -> CollectionTenantOut:
    return CollectionTenantOut(
        **TotalsOut.values(item),
        lease_id=item.lease.id,
        tenant_name=item.tenant.full_name,
        unit_name=item.unit_name,
        status=StatusOut.of(item.status) if item.status else None,
        payments=[
            CollectionPaymentOut(
                payment_id=p.payment.id,
                amount=p.payment.amount,
                applied=p.applied,
                text=payment_text(p.payment),
                status=p.payment.status,
            )
            for p in item.payments
        ],
    )


@router.get("/summary", response_model=CollectionsOut, operation_id="getCollections")
def get_collections(
    auth: CurrentAuth, db: DbSession, response: Response, month: Month = None
) -> CollectionsOut:
    org = db.get(Organization, auth.org_id)
    assert org is not None
    data = load_month(db, org, month)
    response.headers["Cache-Control"] = "no-store"
    return CollectionsOut(
        **TotalsOut.values(data),
        month=data.period,
        properties=[
            CollectionPropertyOut(
                **TotalsOut.values(p),
                property=PropertyRef.model_validate(p.building),
                tenants=[_tenant_out(t) for t in p.tenants],
                former_debt=FormerDebtOut.of(p.former_debt),
            )
            for p in data.properties
        ],
    )


@router.get(
    "/report.pdf",
    operation_id="downloadCollectionsReport",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}, "description": "The month as a PDF"}},
)
def download_report(
    auth: CurrentAuth, db: DbSession, month: Month = None, property_id: uuid.UUID | None = None
) -> Response:
    """All the properties, or only one."""
    org = db.get(Organization, auth.org_id)
    assert org is not None
    if property_id is not None:
        get_owned(db, Building, property_id, auth.org_id)
    data = load_month(db, org, month, property_id)
    return Response(
        content=report_pdf(org.name, data, data.today),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="cobros-{data.period}.pdf"',
            "Cache-Control": "no-store",
        },
    )
