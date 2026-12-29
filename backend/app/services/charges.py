"""The monthly rent charge. The only place that writes one.

Every active contract gets one charge per month, from ``billed_from`` until the owner unlinks the
tenant: a contract past its end date is still charged, because the tenant still lives there. A
contract that hasn't started, or that ended, gets none.

A daily job posts what is missing, one transaction per contract. Running it twice adds nothing,
and after days without running it catches up. It doesn't add late fees or prepare notices: that is
phase 5, on top of this same job.
"""

import datetime as dt
import uuid
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.timezone import local_today
from app.domain.ledger import RentCharge, rent_charges_through
from app.jobs.runner import job, schedule
from app.models import Lease, LedgerEntry, Organization
from app.models.enums import ActorType, LedgerEntryType
from app.services.reminders import refresh_ready_reminder
from app.services.timeline import record_event


def missing_rent(lease: Lease, posted: set[str], through: dt.date) -> list[RentCharge]:
    charges = rent_charges_through(
        rent_amount=lease.rent_amount,
        due_day=lease.due_day,
        lease_start=lease.start_date,
        billed_from=lease.billed_from,
        through=through,
    )
    return [c for c in charges if c.period not in posted]


def posted_periods(db: Session, lease: Lease) -> set[str]:
    return set(
        db.scalars(
            select(LedgerEntry.period).where(
                LedgerEntry.organization_id == lease.organization_id,
                LedgerEntry.lease_id == lease.id,
                LedgerEntry.type == LedgerEntryType.CHARGE,
            )
        ).all()
    )


def post_missing_rent(db: Session, lease: Lease, through: dt.date) -> list[LedgerEntry]:
    """Charge every month still missing up to the month of ``through``.

    The caller holds the lease's lock and knows it is active.
    """
    entries = []
    for charge in missing_rent(lease, posted_periods(db, lease), through):
        entry = LedgerEntry(
            organization_id=lease.organization_id,
            lease_id=lease.id,
            type=LedgerEntryType.CHARGE,
            amount=charge.amount,
            period=charge.period,
            reference=f"Renta {charge.period}",
        )
        db.add(entry)
        db.flush()
        record_event(
            db,
            lease.organization_id,
            "charge.posted",
            lease=lease,
            actor=ActorType.SYSTEM,
            period=charge.period,
            amount=charge.amount,
            due_on=charge.due_on,
        )
        entries.append(entry)
    return entries


# -- the daily job -----------------------------------------------------------------------------


def leases_missing_rent(db: Session) -> list[uuid.UUID]:
    """Active contracts of every organization with a month to charge today."""
    rows = db.execute(
        select(Lease, Organization.timezone)
        .join(Organization, Organization.id == Lease.organization_id)
        .where(Lease.is_active)
        .order_by(Lease.created_at, Lease.id)
    ).all()
    posted: dict[uuid.UUID, set[str]] = defaultdict(set)
    for lease_id, period in db.execute(
        select(LedgerEntry.lease_id, LedgerEntry.period)
        .join(Lease, Lease.id == LedgerEntry.lease_id)
        .where(Lease.is_active, LedgerEntry.type == LedgerEntryType.CHARGE)
    ):
        posted[lease_id].add(period)
    return [
        lease.id for lease, zone in rows if missing_rent(lease, posted[lease.id], local_today(zone))
    ]


@job("post_rent_charges")
def post_rent_charges(db: Session) -> None:
    for lease_id in leases_missing_rent(db):
        schedule(db, "post_lease_rent", str(lease_id))


@job("post_lease_rent")
def post_lease_rent(db: Session, lease_id: str) -> None:
    lease = db.scalar(select(Lease).where(Lease.id == uuid.UUID(lease_id)).with_for_update())
    # Unlinked, or deleted with its account, while this job waited.
    if lease is None or not lease.is_active:
        return
    org = db.get(Organization, lease.organization_id)
    assert org is not None
    if post_missing_rent(db, lease, local_today(org.timezone)):
        refresh_ready_reminder(db, lease, org, "charge_posted")
