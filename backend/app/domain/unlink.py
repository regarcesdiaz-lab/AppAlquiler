"""What a tenant owes when they move out. Pure functions, no I/O.

* The month they leave counts whole, whatever the day. If the owner agreed on less, they adjust
  the balance with a reason.
* Months the app had not charged yet, up to that one, are added.
* Rent and late fees of the months after it are cancelled, before looking at the balance. If one
  of them was already paid, that money is a credit in the tenant's favour.

A tenant can only be unlinked with nothing owed (CLAUDE.md, rule 16).
"""

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from app.domain.ledger import (
    ZERO,
    Credit,
    Debit,
    DebitKind,
    DebitStatus,
    RentCharge,
    allocate,
    balance,
    fifo_order,
)
from app.domain.periods import period_of

CANCELLABLE = (DebitKind.RENT, DebitKind.LATE_FEE)


@dataclass(frozen=True)
class ExitPlan:
    moved_out_on: dt.date
    # The whole rent of the month they leave; None when the app never charged that month.
    exit_rent: Decimal | None
    missing: list[RentCharge]  # still to charge, up to the exit month
    cancelled: list[Debit]  # of later months
    pending: list[DebitStatus]  # what is left to pay after all that
    balance: Decimal  # positive: owes; negative: credit in their favour

    @property
    def owed(self) -> Decimal:
        return max(self.balance, ZERO)

    @property
    def credit(self) -> Decimal:
        return max(-self.balance, ZERO)


def plan_exit(
    debits: Sequence[Debit],
    credits: Sequence[Credit],
    missing: Sequence[RentCharge],
    moved_out_on: dt.date,
) -> ExitPlan:
    exit_period = period_of(moved_out_on)
    cancelled = [d for d in fifo_order(debits) if d.kind in CANCELLABLE and d.period > exit_period]
    dropped = {d.key for d in cancelled}
    kept = [d for d in debits if d.key not in dropped]
    kept += [
        Debit(f"new-{c.period}", DebitKind.RENT, c.period, c.due_on, c.amount) for c in missing
    ]
    rent = [d.amount for d in kept if d.kind == DebitKind.RENT and d.period == exit_period]
    return ExitPlan(
        moved_out_on=moved_out_on,
        exit_rent=sum(rent, ZERO) if rent else None,
        missing=list(missing),
        cancelled=cancelled,
        pending=allocate(kept, credits).open_debits(),
        balance=balance(kept, credits),
    )
