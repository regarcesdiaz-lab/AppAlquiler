"""Tenant status, as the engine sees it."""

import datetime as dt
from decimal import Decimal

from app.domain.status import (
    OpenDebit,
    StatusInput,
    TenantState,
    TenantStatus,
    tenant_status,
)

D = Decimal
TODAY = dt.date(2026, 11, 20)


def debit(days_from_today: int, amount: str = "25000") -> OpenDebit:
    return OpenDebit(TODAY + dt.timedelta(days=days_from_today), D(amount))


def status(**kwargs) -> TenantStatus:
    kwargs.setdefault("has_active_lease", True)
    return tenant_status(StatusInput(**kwargs), TODAY)


def test_vacant_without_active_lease() -> None:
    assert status(has_active_lease=False, open_debits=[debit(-5)]).state == TenantState.VACANT


def test_paid_when_nothing_is_owed() -> None:
    result = status(open_debits=[debit(-5, "0")])
    assert result == TenantStatus(TenantState.PAID, D("0"), 0, False)


def test_upcoming_when_the_charge_is_not_due_yet() -> None:
    result = status(open_debits=[debit(3)])
    assert (result.state, result.amount_due, result.days_late) == (
        TenantState.UPCOMING,
        D("25000"),
        0,
    )


def test_due_today_is_still_upcoming() -> None:
    assert status(open_debits=[debit(0)]).state == TenantState.UPCOMING


def test_overdue_from_the_day_after_the_due_date_marked_in_grace() -> None:
    result = status(open_debits=[debit(-1)], grace_days=3)
    assert (result.state, result.days_late, result.in_grace) == (TenantState.OVERDUE, 1, True)


def test_last_day_of_grace_is_still_in_grace() -> None:
    assert status(open_debits=[debit(-3)], grace_days=3).in_grace is True
    after = status(open_debits=[debit(-4)], grace_days=3)
    assert (after.state, after.in_grace) == (TenantState.OVERDUE, False)


def test_no_grace_days_means_never_in_grace() -> None:
    assert status(open_debits=[debit(-1)], grace_days=0).in_grace is False


def test_overdue_counts_from_the_oldest_open_debit_and_adds_all_debt() -> None:
    result = status(open_debits=[debit(-35), debit(-5), debit(10)], grace_days=3)
    assert (result.state, result.days_late, result.amount_due) == (
        TenantState.OVERDUE,
        35,
        D("75000"),
    )


def test_reported_payment_wins_over_overdue_and_promise() -> None:
    result = status(
        open_debits=[debit(-10)],
        has_reported_payment=True,
        active_promise_date=TODAY + dt.timedelta(days=2),
    )
    assert result.state == TenantState.PENDING_CONFIRMATION
    assert result.days_late == 10  # still shown, for ordering


def test_active_promise_wins_over_overdue() -> None:
    result = status(open_debits=[debit(-10)], active_promise_date=TODAY + dt.timedelta(days=2))
    assert result.state == TenantState.PROMISE


def test_promise_due_today_is_still_a_promise() -> None:
    assert status(open_debits=[debit(-10)], active_promise_date=TODAY).state == TenantState.PROMISE


def test_promise_date_passed_falls_back_to_overdue() -> None:
    result = status(open_debits=[debit(-10)], active_promise_date=TODAY - dt.timedelta(days=1))
    assert result.state == TenantState.OVERDUE


def test_reported_payment_with_nothing_owed_is_still_pending_confirmation() -> None:
    assert status(has_reported_payment=True).state == TenantState.PENDING_CONFIRMATION
