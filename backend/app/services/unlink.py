""" "Desvincular": the tenant left. The contract ends and the unit is vacant; nothing is deleted.

Only with nothing owed (CLAUDE.md, rule 16), counting the whole month they leave
(``app.domain.unlink``). The preview and the real thing run the same calculation.
"""

import datetime as dt
import uuid

from sqlalchemy.orm import Session

from app.core.timezone import local_today
from app.domain.formatting import format_full_date
from app.domain.ledger import ZERO
from app.domain.unlink import ExitPlan, plan_exit
from app.models import Lease, LedgerEntry, Organization
from app.models.enums import ActorType, LedgerEntryType
from app.services import portal
from app.services.charges import missing_rent, post_missing_rent, posted_periods
from app.services.lease_state import load_lease_state
from app.services.messaging import stop_lease_notices
from app.services.timeline import record_event


class ExitDateError(Exception):
    """``message`` is for the owner."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class BalanceOwedError(Exception):
    def __init__(self, plan: ExitPlan) -> None:
        super().__init__(str(plan.owed))
        self.plan = plan


class CreditInFavourError(Exception):
    def __init__(self, plan: ExitPlan) -> None:
        super().__init__(str(plan.credit))
        self.plan = plan


def _check_date(lease: Lease, moved_out_on: dt.date, today: dt.date) -> None:
    if moved_out_on > today:
        raise ExitDateError("La fecha de salida no puede ser en el futuro.")
    # A contract that never started ends today, whatever its first day was going to be.
    if moved_out_on < min(lease.start_date, today):
        raise ExitDateError("La fecha de salida no puede ser antes del inicio del contrato.")


def plan_unlink(db: Session, lease: Lease, org: Organization, moved_out_on: dt.date) -> ExitPlan:
    today = local_today(org.timezone)
    _check_date(lease, moved_out_on, today)
    state = load_lease_state(db, lease, today, org.timezone)
    missing = missing_rent(lease, posted_periods(db, lease), moved_out_on)
    return plan_exit(state.debits, state.credits, missing, moved_out_on)


def unlink_tenant(
    db: Session,
    lease: Lease,
    org: Organization,
    moved_out_on: dt.date,
    *,
    user_id: uuid.UUID,
    confirm: bool = False,
) -> ExitPlan:
    """The caller holds the lease's lock: a charge at the same time waits, and then finds the
    contract ended. Nothing is written unless everything can be."""
    plan = plan_unlink(db, lease, org, moved_out_on)
    if plan.balance > ZERO:
        raise BalanceOwedError(plan)
    if plan.balance < ZERO and not confirm:
        raise CreditInFavourError(plan)

    post_missing_rent(db, lease, moved_out_on)
    reason = f"Salió el {format_full_date(moved_out_on)}"
    for debit in plan.cancelled:
        entry_id = uuid.UUID(debit.key)
        db.add(
            LedgerEntry(
                organization_id=org.id,
                lease_id=lease.id,
                type=LedgerEntryType.ADJUSTMENT,
                amount=-debit.amount,
                period=debit.period,
                applies_to_entry_id=entry_id,
                reference=f"Cancelación de {debit.period}",
                reason=reason,
                created_by_user_id=user_id,
            )
        )
        db.flush()
        record_event(
            db,
            org.id,
            "charge.cancelled",
            lease=lease,
            user_id=user_id,
            entry_id=entry_id,
            kind=debit.kind.value,
            period=debit.period,
            amount=debit.amount,
            reason=reason,
        )
    contract_end_date = lease.end_date
    lease.is_active = False
    lease.end_date = max(moved_out_on, lease.start_date)
    db.flush()
    stop_lease_notices(db, lease, "lease_ended")
    portal.revoke(db, lease, "lease_ended", ActorType.OWNER, user_id)
    record_event(
        db,
        org.id,
        "lease.unlinked",
        lease=lease,
        user_id=user_id,
        moved_out_on=moved_out_on,
        # The contract's own end: end_date now has the day they left.
        contract_end_date=contract_end_date,
        credit_in_favour=plan.credit,
    )
    return plan
