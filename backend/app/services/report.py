"""The month's collections as a PDF ("Generar reporte").

The numbers come from ``app.services.collections``, the same as the screens. The page is built
as a tree of elements, so any text the owner typed is escaped when it is written: there is no
template to forget it in. The PDF engine can open our two fonts and nothing else.
"""

import datetime as dt
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from weasyprint import HTML
from weasyprint.text.fonts import FontConfiguration
from weasyprint.urls import URLFetcher, URLFetcherResponse

from app.domain.formatting import (
    format_dop,
    format_full_date,
    format_month_year,
    format_short_date,
    former_debt_text,
    month_name,
)
from app.domain.ledger import ZERO
from app.domain.property_types import TYPE_NAMES, PropertyType
from app.models import Payment
from app.services.collections import MonthCollections, MonthPayment, PropertyMonth, TenantMonth
from app.services.exports import BEFORE_APP_TEXT, PAYMENT_METHOD_ES

FONTS = Path(__file__).resolve().parent.parent / "assets" / "fonts"
REGULAR = (FONTS / "Inter_400Regular.ttf").as_uri()
SEMIBOLD = (FONTS / "Inter_600SemiBold.ttf").as_uri()

# Colors of docs/BRAND.md, light mode.
CSS = f"""
@font-face {{ font-family: Inter; font-weight: 400; src: url({REGULAR}); }}
@font-face {{ font-family: Inter; font-weight: 600; src: url({SEMIBOLD}); }}
@page {{
  size: A4 landscape; margin: 14mm 14mm 16mm;
  @bottom-right {{
    content: "Página " counter(page) " de " counter(pages);
    font: 400 8pt Inter; color: #5E6666;
  }}
}}
body {{ margin: 0; font: 400 9pt/1.45 Inter; color: #1A1D1D; font-variant-numeric: tabular-nums; }}
h1, h2, p {{ margin: 0; }}
h1 {{ font-size: 19pt; font-weight: 600; line-height: 1.25; }}
h2 {{ font-size: 12.5pt; font-weight: 600; }}
.org {{ font-size: 11pt; font-weight: 600; color: #0E5E6F; }}
.muted {{ color: #5E6666; }}
.totals {{ display: flex; margin: 14pt 0 10pt; border-top: 1pt solid #E4E4E0;
  border-bottom: 1pt solid #E4E4E0; padding: 10pt 0; }}
.total {{ margin-right: 40pt; }}
.total strong {{ display: block; font-size: 17pt; font-weight: 600; line-height: 1.3; }}
.received {{ background: #E6F2F4; border-radius: 6pt; padding: 8pt 11pt; margin-top: 8pt; }}
strong {{ font-weight: 600; }}
section {{ margin-top: 20pt; }}
section header {{ break-after: avoid; margin-bottom: 5pt; }}
table {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
th {{ text-align: left; font-weight: 600; font-size: 8pt; color: #5E6666; }}
/* The same columns in every property; "Pagos" takes what is left. */
.name {{ width: 36mm; }} .unit {{ width: 21mm; }} .name.alone {{ width: 57mm; }}
.state {{ width: 48mm; }} th.money {{ width: 25mm; }}
th, td {{ box-sizing: border-box; overflow-wrap: anywhere; }}
th, td {{ padding: 5pt 9pt 5pt 0; border-bottom: .6pt solid #E4E4E0; vertical-align: top; }}
th:last-child, td:last-child {{ padding-right: 0; }}
tr {{ break-inside: avoid; }}
.money {{ text-align: right; }}
.sum td {{ font-weight: 600; border-bottom: none; }}
.overdue {{ color: #B42318; }} .pending {{ color: #B54708; }} .up_to_date {{ color: #067647; }}
td p + p {{ margin-top: 1.5pt; }}
.note {{ margin-top: 6pt; }}
.end {{ margin-top: 20pt; font-size: 8pt; color: #5E6666; }}
"""


class OnlyOurFonts(URLFetcher):
    def fetch(self, url: str, headers: dict | None = None) -> URLFetcherResponse:
        if url not in (REGULAR, SEMIBOLD):
            raise ValueError("The report opens no address")
        return super().fetch(url, headers)


def _el(tag: str, *children: "ET.Element | str", cls: str | None = None) -> ET.Element:
    element = ET.Element(tag, {"class": cls} if cls else {})
    last: ET.Element | None = None
    for child in children:
        if isinstance(child, ET.Element):
            element.append(child)
            last = child
        elif last is None:
            element.text = (element.text or "") + child
        else:
            last.tail = (last.tail or "") + child
    return element


def payment_text(payment: Payment) -> str:
    """ "4 dic, Transferencia", also for the screens."""
    if payment.paid_on is None:
        return BEFORE_APP_TEXT
    method = PAYMENT_METHOD_ES[payment.method] if payment.method else None
    return ", ".join(filter(None, [format_short_date(payment.paid_on), method]))


def _payment_line(item: MonthPayment) -> ET.Element:
    text = f"{payment_text(item.payment)}, {format_dop(item.payment.amount)}"
    if item.voided:
        return _el("p", f"Anulado: {text}", cls="muted")
    if item.applied == item.payment.amount:
        return _el("p", text)
    if item.applied == ZERO:
        return _el("p", text, _el("span", " (no fue para esta renta)", cls="muted"))
    part = f" ({format_dop(item.applied)} para esta renta)"
    return _el("p", text, _el("span", part, cls="muted"))


def _state(item: TenantMonth) -> ET.Element:
    status = item.status
    if status is None:
        return _el("td", "Ya no es tu inquilino", cls="muted")
    label = _el("strong", status.label, cls=status.state.value)
    return _el("td", label, f" · {status.detail}" if status.detail else "")


def _money(amount: Decimal, *, blank: bool = False) -> ET.Element:
    return _el("td", "—" if blank and amount == ZERO else format_dop(amount), cls="money")


def _table(month: PropertyMonth, *, adjusted: bool) -> ET.Element:
    units = month.building.type != PropertyType.SINGLE_HOUSE
    titles = ["Esperado", "Cobrado", *(["Ajustado"] if adjusted else []), "Por cobrar"]
    head = _el("tr", _el("th", "Inquilino", cls="name" if units else "name alone"))
    if units:
        head.append(_el("th", "Unidad", cls="unit"))
    head.extend(_el("th", title, cls="money") for title in [*titles, "Otra deuda"])
    head.extend([_el("th", "Estado", cls="state"), _el("th", "Pagos")])
    body = _el("tbody")
    for item in month.tenants:
        rent = item.rent
        row = _el("tr", _el("td", item.tenant.full_name))
        if units:
            row.append(_el("td", item.unit_name))
        row.extend([_money(rent.expected), _money(rent.collected)])
        if adjusted:
            row.append(_money(rent.adjusted, blank=True))
        row.extend([_money(rent.outstanding), _money(item.other_debt, blank=True), _state(item)])
        lines = [_payment_line(p) for p in item.payments]
        row.append(_el("td", *(lines or ["Sin pagos"])))
        body.append(row)
    if len(month.tenants) > 1:
        rent = month.rent
        total = _el("tr", _el("td", "Total"), *([_el("td")] if units else []), cls="sum")
        total.extend([_money(rent.expected), _money(rent.collected)])
        if adjusted:
            total.append(_money(rent.adjusted, blank=True))
        total.extend([_money(rent.outstanding), _money(month.other_debt, blank=True)])
        total.extend([_el("td"), _el("td")])
        body.append(total)
    return _el("table", _el("thead", head), body)


def _section(month: PropertyMonth, *, adjusted: bool) -> ET.Element:
    building = month.building
    about = " · ".join(filter(None, [TYPE_NAMES[building.type], building.address]))
    section = _el("section", _el("header", _el("h2", building.name), _el("p", about, cls="muted")))
    if month.tenants:
        section.append(_table(month, adjusted=adjusted))
    debt = month.unlisted_former_debt
    if debt.lease_ids:
        text = f"{former_debt_text(len(debt.lease_ids), debt.amount)}."
        section.append(_el("p", text, cls="note"))
    return section


def _total(label: str, amount: Decimal) -> ET.Element:
    return _el(
        "div", _el("span", label, cls="muted"), _el("strong", format_dop(amount)), cls="total"
    )


def report_html(org_name: str, month: MonthCollections, issued_on: dt.date) -> str:
    name = month_name(month.period)
    rent = month.rent
    has_adjusted = rent.adjusted != ZERO
    totals = [_total("Esperado", rent.expected), _total("Cobrado", rent.collected)]
    if has_adjusted:
        totals.append(_total("Ajustado", rent.adjusted))
    totals.append(_total("Por cobrar", rent.outstanding))
    body = _el(
        "body",
        _el("p", org_name, cls="org"),
        _el("h1", f"Reporte de cobros · {format_month_year(month.period)}"),
        _el("p", f"Emitido el {format_full_date(issued_on)}", cls="muted"),
        _el("div", *totals, cls="totals"),
    )
    if month.other_debt > ZERO:
        body.append(
            _el(
                "p",
                f"Además, {format_dop(month.other_debt)} de otra deuda (mora y otros meses).",
            )
        )
    body.append(
        _el(
            "p",
            _el("strong", f"Recibido en {name}: {format_dop(month.received)}."),
            f" Suma los pagos con fecha de {name}, aunque cubran mora, otros meses o adelantos: "
            "compáralo con tu banco. “Cobrado” cuenta solo lo que cubrió la renta de "
            f"{name}, sin importar cuándo se pagó.",
            cls="received",
        )
    )
    shown = [p for p in month.properties if p.tenants or p.unlisted_former_debt.lease_ids]
    if not any(p.tenants for p in shown):
        body.append(_el("p", "No hay cobros en este mes.", cls="note"))
    body.extend(_section(p, adjusted=has_adjusted) for p in shown)
    ending = (
        "Los totales cuentan solo la renta del mes. Los estados y la otra deuda son los del día "
        "de emisión."
    )
    if has_adjusted:
        ending += " “Ajustado” es lo que decidiste no cobrar: no es dinero recibido."
    body.append(_el("p", ending, cls="end"))
    title = f"Reporte de cobros · {format_month_year(month.period)}"
    head = _el("head", _el("meta"), _el("title", title), _el("style", CSS))
    head[0].set("charset", "utf-8")
    page = _el("html", head, body)
    page.set("lang", "es-DO")
    return "<!DOCTYPE html>" + ET.tostring(page, encoding="unicode", method="html")


def report_pdf(org_name: str, month: MonthCollections, issued_on: dt.date) -> bytes:
    page = HTML(string=report_html(org_name, month, issued_on), url_fetcher=OnlyOurFonts())
    return page.write_pdf(font_config=FontConfiguration())
