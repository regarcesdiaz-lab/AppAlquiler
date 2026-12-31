"""Import properties, units, tenants and leases from the Excel template. All or nothing.

Every row is validated first. If any row has an error nothing is written, and the owner gets
the list of errors by row and column. Formulas are never evaluated (cached values only).
"""

import datetime as dt
import unicodedata
import uuid
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any

from email_validator import EmailNotValidError, validate_email
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.timezone import local_today
from app.domain.deposit import deposit_warning
from app.domain.ledger import money
from app.domain.phones import InvalidPhoneError, normalize_phone, phone_warning
from app.domain.property_types import SINGLE_HOUSE_UNIT_CODE, TYPE_NAMES, PropertyType
from app.models import Building, Lease, Organization, Unit
from app.services import leasing
from app.services import properties as property_service
from app.services.exports import IMPORT_ALIASES, IMPORT_COLUMNS, TEMPLATE_SHEET, TYPE_WORDS
from app.services.timeline import record_event

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_ROWS = 500
YES = {"si", "s", "yes", "y", "true", "1", "x"}
NO = {"no", "n", "false", "0"}
TITLES = dict(IMPORT_COLUMNS)


class UnreadableFileError(Exception):
    pass


@dataclass
class RowIssue:
    row: int
    column: str | None
    message: str
    code: str | None = None


@dataclass
class ParsedRow:
    row: int
    building: str
    type: PropertyType | None  # may come only in one of the property's rows
    unit: str  # empty for a single house
    address: str | None
    tenant_name: str
    phone: str
    email: str | None
    rent: Decimal
    due_day: int
    deposit: Decimal
    start_date: dt.date
    end_date: dt.date | None
    late_fee_agreed: bool
    opening: leasing.Opening

    @property
    def terms(self) -> leasing.LeaseTerms:
        return leasing.LeaseTerms(
            rent_amount=self.rent,
            due_day=self.due_day,
            deposit_amount=self.deposit,
            late_fee_agreed=self.late_fee_agreed,
            start_date=self.start_date,
            end_date=self.end_date,
        )


@dataclass
class ImportReport:
    rows_total: int = 0
    rows: list[ParsedRow] = field(default_factory=list)
    errors: list[RowIssue] = field(default_factory=list)
    warnings: list[RowIssue] = field(default_factory=list)
    created: dict[str, int] = field(
        default_factory=lambda: {"properties": 0, "units": 0, "tenants": 0, "leases": 0}
    )


def _norm(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.lower().replace("¿", "").replace("?", "").split())


_HEADER_KEYS = {_norm(title): key for key, title in IMPORT_COLUMNS} | {
    _norm(title): key for title, key in IMPORT_ALIASES.items()
}
_TYPES = {_norm(word): type_ for word, type_ in TYPE_WORDS.items()} | {
    _norm(name): type_ for type_, name in TYPE_NAMES.items()
}


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text or None


def _decimal(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, int | float):
        # Excel stores numbers as floats; go through str() so no binary float reaches money.
        return money(str(value))
    text = (_text(value) or "").replace("RD$", "").replace("$", "").replace(",", "").strip()
    try:
        return money(text)
    except InvalidOperation:
        raise ValueError from None


def _date(value: Any) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = _text(value)
    if text is None:
        raise ValueError
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()  # noqa: DTZ007 (plain date)
        except ValueError:
            continue
    raise ValueError


def _yes_no(value: Any) -> bool:
    text = _norm(_text(value) or "")
    if text in YES:
        return True
    if text in NO:
        return False
    raise ValueError


def read_rows(content: bytes) -> tuple[list[tuple[int, dict[str, Any]]], list[str]]:
    """Rows as {column key: raw value}, plus the template columns missing from the header."""
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError) as exc:
        raise UnreadableFileError(str(exc)) from exc
    try:
        sheet = (
            workbook[TEMPLATE_SHEET] if TEMPLATE_SHEET in workbook.sheetnames else workbook.active
        )
        iterator = sheet.iter_rows(values_only=True)
        header = next(iterator, None) or ()
        positions: dict[str, int] = {}
        for index, title in enumerate(header):
            key = _HEADER_KEYS.get(_norm(str(title))) if title is not None else None
            if key and key not in positions:
                positions[key] = index
        missing = [title for key, title in IMPORT_COLUMNS if key not in positions]
        rows: list[tuple[int, dict[str, Any]]] = []
        for number, values in enumerate(iterator, start=2):
            if values is None or all(_text(v) is None for v in values):
                continue
            rows.append(
                (
                    number,
                    {key: values[i] if i < len(values) else None for key, i in positions.items()},
                )
            )
            if len(rows) > MAX_ROWS:
                break
        return rows, missing
    finally:
        workbook.close()


def _parse_row(
    number: int, raw: dict[str, Any], report: ImportReport, today: dt.date
) -> ParsedRow | None:
    errors_before = len(report.errors)

    def error(key: str, message: str) -> None:
        report.errors.append(RowIssue(number, TITLES[key], message))

    def required_text(key: str, max_len: int) -> str:
        text = _text(raw.get(key))
        if text is None:
            error(key, "Falta este dato.")
            return ""
        if len(text) > max_len:
            error(key, f"Máximo {max_len} caracteres.")
        return text

    def optional_text(key: str, max_len: int) -> str | None:
        text = _text(raw.get(key))
        if text is not None and len(text) > max_len:
            error(key, f"Máximo {max_len} caracteres.")
        return text

    building = required_text("building", 120)
    type_ = None
    if (raw_type := _text(raw.get("type"))) is not None:
        type_ = _TYPES.get(_norm(raw_type))
        if type_ is None:
            error("type", "Escribe Apartamentos, Casas o Casa individual.")
    unit = optional_text("unit", 40) or ""
    address = optional_text("address", 300)
    tenant_name = required_text("tenant_name", 200)

    phone = ""
    raw_phone = _text(raw.get("phone"))
    if raw_phone is None:
        error("phone", "Falta este dato.")
    else:
        try:
            phone = normalize_phone(raw_phone)
        except InvalidPhoneError:
            error("phone", "Teléfono no válido. Ejemplo: 809-555-0101.")
        else:
            if warning := phone_warning(phone):
                report.warnings.append(
                    RowIssue(number, TITLES["phone"], warning.message, warning.code)
                )

    email = None
    if (raw_email := _text(raw.get("email"))) is not None:
        try:
            email = validate_email(raw_email, check_deliverability=False).normalized.lower()
        except EmailNotValidError:
            error("email", "Correo no válido.")

    rent = Decimal(0)
    try:
        rent = _decimal(raw.get("rent"))
        if rent <= 0:
            error("rent", "La renta debe ser mayor que 0.")
    except ValueError:
        error("rent", "Escribe la renta como número, por ejemplo 25000.")

    due_day = 0
    try:
        due_value = _decimal(raw.get("due_day"))
        if due_value != due_value.to_integral_value() or not 1 <= due_value <= 31:
            raise ValueError
        due_day = int(due_value)
    except ValueError:
        error("due_day", "El día de pago va del 1 al 31.")

    deposit = Decimal("0.00")
    if _text(raw.get("deposit")) is not None:
        try:
            deposit = _decimal(raw.get("deposit"))
            if deposit < 0:
                error("deposit", "El depósito no puede ser negativo.")
        except ValueError:
            error("deposit", "Escribe el depósito como número, por ejemplo 50000.")

    start = dt.date.min
    try:
        start = _date(raw.get("start_date"))
    except ValueError:
        error("start_date", "Fecha no válida. Usa DD/MM/AAAA.")

    end = None
    if _text(raw.get("end_date")) is not None or isinstance(raw.get("end_date"), dt.date):
        try:
            end = _date(raw.get("end_date"))
            if start != dt.date.min and end < start:
                error("end_date", "La fecha de fin no puede ser antes del inicio.")
        except ValueError:
            error("end_date", "Fecha no válida. Usa DD/MM/AAAA.")

    late_fee = False
    try:
        late_fee = _yes_no(raw.get("late_fee_agreed"))
    except ValueError:
        error("late_fee_agreed", "Escribe Sí o No.")

    try:
        consent = _yes_no(raw.get("consent"))
    except ValueError:
        consent = False
    if not consent:
        error(
            "consent",
            "Escribe Sí: el contrato debe incluir el consentimiento para recibir mensajes "
            "por WhatsApp.",
        )

    month_paid = False
    try:
        month_paid = _yes_no(raw.get("month_paid"))
    except ValueError:
        error("month_paid", "Escribe Sí o No.")

    previous = None
    if _text(raw.get("previous_balance")) is not None:
        try:
            # 0 is the same as empty: owes nothing.
            previous = _decimal(raw.get("previous_balance")) or None
            if previous is not None and previous < 0:
                error("previous_balance", "Escribe lo que te debe como un número positivo.")
        except ValueError:
            error("previous_balance", "Escribe lo que te debe como número, por ejemplo 6000.")

    previous_due = None
    if _text(raw.get("previous_due_on")) is not None:
        try:
            previous_due = _date(raw.get("previous_due_on"))
        except ValueError:
            error("previous_due_on", "Fecha no válida. Usa DD/MM/AAAA.")

    if len(report.errors) > errors_before:
        return None
    if warning := deposit_warning(deposit, rent):
        report.warnings.append(
            RowIssue(number, TITLES["deposit"], warning.message, "deposit_above_legal_max")
        )
    parsed = ParsedRow(
        number,
        building,
        type_,
        unit,
        address,
        tenant_name,
        phone,
        email,
        rent,
        due_day,
        deposit,
        start,
        end,
        late_fee,
        leasing.Opening(
            current_month_paid=month_paid, previous_balance=previous, previous_due_on=previous_due
        ),
    )
    try:
        leasing.check_opening(parsed.terms, parsed.opening, today)
    except leasing.OpeningError as problem:
        key = "month_paid" if problem.field == "current_month_paid" else "previous_balance"
        if problem.code == "invalid_date":
            key = "previous_due_on"
        error(key, problem.message)
        return None
    return parsed


def validate_import(db: Session, org: Organization, content: bytes) -> ImportReport:
    today = local_today(org.timezone)
    report = ImportReport()
    rows, missing = read_rows(content)
    if missing:
        report.errors.append(
            RowIssue(1, None, "Faltan columnas de la plantilla: " + ", ".join(missing) + ".")
        )
        return report
    if len(rows) > MAX_ROWS:
        report.errors.append(
            RowIssue(1, None, f"El archivo tiene más de {MAX_ROWS} filas. Divídelo en partes.")
        )
        return report
    report.rows_total = len(rows)
    for number, raw in rows:
        parsed = _parse_row(number, raw, report, today)
        if parsed is not None:
            report.rows.append(parsed)

    _check_against_the_app(db, org, report)
    report.errors.sort(key=lambda e: (e.row, e.column or ""))
    return report


def _properties(db: Session, org: Organization) -> dict[str, Building]:
    """By normalized name. Locked, in a fixed order: whoever adds a unit waits for the import."""
    rows = db.scalars(
        select(Building)
        .where(Building.organization_id == org.id)
        .order_by(Building.id)
        .with_for_update()
    )
    return {_norm(b.name): b for b in rows}


def _units(db: Session, org: Organization) -> dict[tuple[uuid.UUID, str], Unit]:
    rows = db.scalars(select(Unit).where(Unit.organization_id == org.id))
    return {(u.building_id, _norm(u.code)): u for u in rows}


def _unit_code(row: ParsedRow, type_: PropertyType) -> str:
    return SINGLE_HOUSE_UNIT_CODE if type_ == PropertyType.SINGLE_HOUSE else row.unit


def _check_against_the_app(db: Session, org: Organization, report: ImportReport) -> None:
    """Each property with one type, and each unit once in the file and vacant in the app."""

    def error(row: ParsedRow, key: str, message: str) -> None:
        report.errors.append(RowIssue(row.row, TITLES[key], message))

    existing = _properties(db, org)
    units = _units(db, org)
    occupied = set(
        db.scalars(select(Lease.unit_id).where(Lease.organization_id == org.id, Lease.is_active))
    )
    types = {name: building.type for name, building in existing.items()}
    for row in report.rows:
        if row.type is not None:
            types.setdefault(_norm(row.building), row.type)
    seen: dict[tuple[str, str], int] = {}
    for row in report.rows:
        name = _norm(row.building)
        building = existing.get(name)
        if building is not None and building.archived_at is not None:
            error(row, "building", f"{building.name} está archivada. Restáurala primero.")
            continue
        type_ = types.get(name)
        if type_ is None:
            error(row, "type", "Propiedad nueva: escribe Apartamentos, Casas o Casa individual.")
            continue
        if row.type is not None and row.type != type_:
            where = "en la app" if building is not None else "en otra fila"
            error(row, "type", f"Esta propiedad está {where} como {TYPE_NAMES[type_]}.")
            continue
        if type_ != PropertyType.SINGLE_HOUSE and not row.unit:
            error(row, "unit", "Falta este dato.")
            continue
        code = _norm(_unit_code(row, type_))
        if (name, code) in seen:
            error(row, "unit", f"Esta unidad ya aparece en la fila {seen[name, code]}.")
            continue
        seen[name, code] = row.row
        if building is None:
            continue
        unit = units.get((building.id, code))
        if type_ == PropertyType.SINGLE_HOUSE:  # its only unit, whatever its code
            unit = next((u for (b, _), u in units.items() if b == building.id), None)
        if unit is not None and unit.id in occupied:
            error(row, "unit", "Esta unidad ya tiene un inquilino.")


def apply_import(db: Session, org: Organization, report: ImportReport, user_id: uuid.UUID) -> None:
    """Write a report without errors. The caller commits, or rolls back if anything changed
    since it was checked (``PropertyError``, ``UnitOccupiedError``)."""
    assert not report.errors
    existing = _properties(db, org)
    units = _units(db, org)
    first: dict[str, ParsedRow] = {}
    types: dict[str, PropertyType] = {}
    for row in report.rows:
        name = _norm(row.building)
        first.setdefault(name, row)
        if row.type is not None:
            types.setdefault(name, row.type)
        if first[name].address is None:
            first[name].address = row.address
    for name, row in first.items():
        if name in existing:
            continue
        building = property_service.create_property(
            db,
            org.id,
            name=row.building,
            type_=types[name],
            address=row.address,
            user_id=user_id,
        )
        existing[name] = building
        report.created["properties"] += 1
        if building.type == PropertyType.SINGLE_HOUSE:
            report.created["units"] += 1
    singles = {
        u.building_id: u for u in db.scalars(select(Unit).where(Unit.organization_id == org.id))
    }
    for row in report.rows:
        building = existing[_norm(row.building)]
        if building.type == PropertyType.SINGLE_HOUSE:
            unit = singles[building.id]
        else:
            key = (building.id, _norm(row.unit))
            if key not in units:
                units[key] = property_service.add_unit(db, building, row.unit, None, user_id)
                report.created["units"] += 1
            unit = units[key]
        tenant, is_new = leasing.find_or_create_tenant(
            db,
            org.id,
            full_name=row.tenant_name,
            phone=row.phone,
            email=row.email,
            user_id=user_id,
        )
        report.created["tenants"] += is_new
        leasing.open_lease(
            db, org, unit, tenant, row.terms, row.opening, user_id=user_id, source="excel_import"
        )
        report.created["leases"] += 1
    record_event(db, org.id, "import.completed", user_id=user_id, **report.created)
