"""The states the owner sees: the whole translation table of CLAUDE.md, row by row."""

import datetime as dt
from decimal import Decimal

import pytest

from app.domain.status import OpenDebit, StatusInput
from app.domain.visible_status import (
    LABELS,
    VISIBLE_ORDER,
    HomeRow,
    VisibleState,
    VisibleStatus,
    sort_by_urgency,
    visible_status,
)

D = Decimal
S = VisibleState
RENT = D("30000")
DUE = dt.date(2026, 12, 24)
GRACE = 3


def december(day: int) -> dt.date:
    return dt.date(2026, 12, day)


FULL = [OpenDebit(DUE, RENT, RENT)]
PARTLY = [OpenDebit(DUE, D("10000"), RENT)]


@pytest.mark.parametrize(
    ("debits", "agreed", "today", "state", "detail"),
    [
        # Not due yet
        (FULL, None, 20, S.PENDING, "vence el 24 dic"),
        (FULL, None, 24, S.PENDING, "vence hoy"),
        (PARTLY, None, 20, S.PENDING, "faltan RD$10,000 · vence el 24 dic"),
        # In grace: 25, 26 and 27
        (FULL, None, 25, S.PENDING, "venció el 24 dic · en gracia hasta el 27 dic"),
        (FULL, None, 27, S.PENDING, "venció el 24 dic · en gracia hasta el 27 dic"),
        (PARTLY, None, 26, S.PENDING, "faltan RD$10,000 · en gracia hasta el 27 dic"),
        # Grace is over
        (FULL, None, 28, S.OVERDUE, "4 días"),
        (PARTLY, None, 28, S.OVERDUE, "4 días · faltan RD$10,000"),
        # An agreed date, even with the grace over
        (FULL, 30, 26, S.PENDING, "acordó pagar el 30 dic"),
        (FULL, 30, 29, S.PENDING, "acordó pagar el 30 dic"),
        (FULL, 30, 30, S.PENDING, "acordó pagar hoy"),
        (PARTLY, 30, 29, S.PENDING, "faltan RD$10,000 · acordó pagar el 30 dic"),
        # The agreed date passed and nobody marked it
        (FULL, 30, 31, S.OVERDUE, "7 días"),
        (FULL, 26, 27, S.PENDING, "en gracia hasta el 27 dic"),
        (FULL, 26, 28, S.OVERDUE, "4 días"),
        # Nothing owed
        ([], None, 28, S.UP_TO_DATE, None),
        ([OpenDebit(DUE, D("0.00"), RENT)], None, 28, S.UP_TO_DATE, None),
        ([], 30, 28, S.UP_TO_DATE, None),
    ],
)
@pytest.mark.parametrize("reported", [False, True])
def test_the_translation_table(debits, agreed, today, state, detail, reported) -> None:
    """``reported``: an old payment waiting for a confirmation changes nothing."""
    result = visible_status(
        StatusInput(
            has_active_lease=True,
            open_debits=debits,
            grace_days=GRACE,
            has_reported_payment=reported,
            active_promise_date=december(agreed) if agreed else None,
        ),
        december(today),
    )
    assert (result.state, result.detail) == (state, detail)
    assert result.amount_due == sum((d.outstanding for d in debits), D("0"))


def test_vacant() -> None:
    result = visible_status(StatusInput(has_active_lease=False, open_debits=FULL), DUE)
    assert result == VisibleStatus(S.VACANT)
    assert result.label == "Vacío" and result.detail is None


def test_without_grace_days_it_is_late_the_next_day() -> None:
    result = visible_status(StatusInput(has_active_lease=True, open_debits=FULL), december(25))
    assert (result.state, result.detail, result.days_late) == (S.OVERDUE, "1 día", 1)


def test_the_oldest_debt_decides_and_the_amount_is_everything() -> None:
    november = OpenDebit(dt.date(2026, 11, 24), D("5000"), RENT)
    data = StatusInput(has_active_lease=True, open_debits=[*FULL, november], grace_days=GRACE)
    result = visible_status(data, december(24))
    assert (result.state, result.detail) == (S.OVERDUE, "30 días · faltan RD$35,000")


def test_a_late_fee_alone_is_not_a_partial_payment() -> None:
    fee = OpenDebit(DUE, D("1500"), D("1500"))
    data = StatusInput(has_active_lease=True, open_debits=[fee], grace_days=GRACE)
    assert visible_status(data, december(30)).detail == "6 días"


def test_labels_are_the_four_words_of_the_brand() -> None:
    assert [LABELS[s] for s in VISIBLE_ORDER] == ["Atrasado", "Pendiente", "Al día", "Vacío"]
    assert set(VISIBLE_ORDER) == set(VisibleState)


def row(name: str, state: VisibleState, amount: str = "0", days: int = 0, grace: bool = False):
    return HomeRow(VisibleStatus(state, None, D(amount), days, grace), name, tiebreak=name)


def test_order_state_then_grace_then_amount_then_days() -> None:
    rows = [
        row("vacío", S.VACANT),
        row("al día", S.UP_TO_DATE),
        row("por vencer", S.PENDING, "25000"),
        row("fecha acordada", S.PENDING, "40000", 9),
        row("en gracia", S.PENDING, "10000", 1, grace=True),
        row("atraso chico", S.OVERDUE, "10000", 40),
        row("atraso grande", S.OVERDUE, "50000", 3),
        row("atraso grande y viejo", S.OVERDUE, "50000", 20),
    ]
    assert [r.item for r in sort_by_urgency(rows)] == [
        "atraso grande y viejo",
        "atraso grande",
        "atraso chico",
        "en gracia",
        "fecha acordada",
        "por vencer",
        "al día",
        "vacío",
    ]


def test_ties_keep_a_stable_order_by_tiebreak() -> None:
    rows = [row("Pedro", S.UP_TO_DATE), row("Ana", S.UP_TO_DATE)]
    assert [r.item for r in sort_by_urgency(rows)] == ["Ana", "Pedro"]
