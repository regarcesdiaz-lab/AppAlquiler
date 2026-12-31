"""Spanish texts for users: money and dates as docs/BRAND.md writes them."""

import datetime as dt
from decimal import Decimal

MONTHS = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)


def format_dop(amount: Decimal) -> str:
    """RD$25,000 (no decimals when they are ,00), as in docs/BRAND.md."""
    if amount == amount.to_integral_value():
        return f"RD${amount:,.0f}"
    return f"RD${amount:,.2f}"


WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")


def format_day_month(day: dt.date) -> str:
    """'25 de noviembre'."""
    return f"{day.day} de {MONTHS[day.month - 1]}"


def format_short_date(day: dt.date) -> str:
    """'26 dic', next to a state."""
    return f"{day.day} {MONTHS[day.month - 1][:3]}"


def format_long_date(day: dt.date) -> str:
    """'viernes 1 de noviembre' (long date in docs/BRAND.md)."""
    return f"{WEEKDAYS[day.weekday()]} {format_day_month(day)}"


def format_time(value: dt.time) -> str:
    """'8:00 a. m.'."""
    half = "a. m." if value.hour < 12 else "p. m."
    return f"{value.hour % 12 or 12}:{value.minute:02d} {half}"


def format_days(days: int) -> str:
    return "1 día" if days == 1 else f"{days} días"


def month_name(period: str) -> str:
    """'2026-11' → 'noviembre'."""
    return MONTHS[int(period.split("-")[1]) - 1]


def format_full_date(day: dt.date) -> str:
    """'26 de diciembre de 2026'."""
    return f"{format_day_month(day)} de {day.year}"


def format_month_year(period: str) -> str:
    """'2026-11' → 'noviembre 2026'."""
    year, month = period.split("-")
    return f"{MONTHS[int(month) - 1]} {year}"


def former_debt_text(count: int, amount: Decimal) -> str:
    """ "1 inquilino anterior debe RD$26,000": on the screens and in the report."""
    who = "1 inquilino anterior debe" if count == 1 else f"{count} inquilinos anteriores deben"
    return f"{who} {format_dop(amount)}"
