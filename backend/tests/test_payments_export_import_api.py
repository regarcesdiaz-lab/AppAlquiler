"""Payment history, Excel export (formula injection) and the Excel import."""

import datetime as dt
from decimal import Decimal
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import ConsentRecord, Lease, Payment, Tenant, TimelineEvent, Unit
from app.models.enums import PaymentMethod, PaymentSource, PaymentStatus, PropertyType
from app.services.exports import IMPORT_COLUMNS, XLSX_MEDIA_TYPE, safe_cell_text
from tests.api_utils import make_owner, make_portfolio, ok
from tests.factories import add, make_building

# -- history -----------------------------------------------------------------------------------


def _payments(db: Session, lease: Lease, count: int) -> None:
    for i in range(count):
        add(
            db,
            Payment(
                organization_id=lease.organization_id,
                lease_id=lease.id,
                amount=Decimal("100.00") + i,
                paid_on=dt.date(2026, 1, 1) + dt.timedelta(days=i),
                status=PaymentStatus.REJECTED,
                source=PaymentSource.OWNER_RECORDED,
                method=PaymentMethod.CASH,
            ),
        )


def test_history_filters_and_cursor(client: TestClient, db_session: Session) -> None:
    owner = make_owner(db_session)
    p = make_portfolio(db_session, owner.org)
    _payments(db_session, p.lease, 5)
    page = ok(client, "GET", "/v1/payments?limit=4", owner.headers).json()
    assert len(page["items"]) == 4 and page["next_cursor"]
    rest = ok(
        client, "GET", f"/v1/payments?limit=4&cursor={page['next_cursor']}", owner.headers
    ).json()
    assert len(rest["items"]) == 2 and rest["next_cursor"] is None
    dates = [i["paid_on"] for i in page["items"] + rest["items"]]
    assert dates == sorted(dates, reverse=True)

    reported = ok(client, "GET", "/v1/payments?status=reported", owner.headers).json()["items"]
    assert [i["id"] for i in reported] == [str(p.payment.id)]
    assert reported[0]["tenant_name"] == "María Fernández" and reported[0]["has_receipt_file"]
    ranged = ok(
        client, "GET", "/v1/payments?date_from=2026-01-02&date_to=2026-01-03", owner.headers
    ).json()["items"]
    assert len(ranged) == 2


# -- export ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('=HYPERLINK("http://x")', '\'=HYPERLINK("http://x")'),
        ("+1+1", "'+1+1"),
        ("-2", "'-2"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("\tcmd", "'\tcmd"),
        ("\rcmd", "'\rcmd"),
        ("María", "María"),
        ("", ""),
        (None, None),
    ],
)
def test_safe_cell_text(value, expected) -> None:
    assert safe_cell_text(value) == expected


def test_export_escapes_formulas_and_writes_exact_numbers(
    client: TestClient, db_session: Session
) -> None:
    owner = make_owner(db_session)
    p = make_portfolio(db_session, owner.org)
    p.tenant.full_name = '=HYPERLINK("http://malo.example","Clic")'
    p.payment.reference = "+cmd|' /C calc'!A0"
    db_session.flush()

    response = ok(client, "GET", "/v1/payments/export.xlsx", owner.headers)
    assert response.headers["content-type"] == XLSX_MEDIA_TYPE
    assert "attachment" in response.headers["content-disposition"]
    sheet = load_workbook(BytesIO(response.content)).active
    assert [c.value for c in sheet[1]][:5] == [
        "Fecha de pago",
        "Inquilino",
        "Propiedad",
        "Unidad",
        "Monto",
    ]
    tenant_cell = sheet.cell(2, 2)
    assert tenant_cell.data_type == "s"
    assert tenant_cell.value.startswith("'=")
    assert sheet.cell(2, 10).data_type == "s" and sheet.cell(2, 10).value.startswith("'+")
    assert sheet.cell(2, 5).value == 25000
    assert sheet.cell(2, 6).value == "Por confirmar"
    # No cell anywhere is stored as a formula.
    assert all(c.data_type != "f" for row in sheet.iter_rows() for c in row)


# -- import ------------------------------------------------------------------------------------


def _xlsx(rows: list[list], headers: list[str] | None = None) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Contratos"
    sheet.append(headers or [title for _, title in IMPORT_COLUMNS])
    for row in rows:
        sheet.append(row)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


GOOD_ROW = [
    "Residencial Sol",
    "Apartamentos",
    "1A",
    "Calle 1",
    "Ana Peña",
    "809-555-0201",
    "ana@example.com",
    25000,
    5,
    50000,
    dt.date(2026, 1, 1),
    None,
    "Sí",
    "Sí",
    "No",
    None,
    None,
]
COLUMN = {key: index for index, (key, _) in enumerate(IMPORT_COLUMNS)}


def row(**changes) -> list:
    values = [*GOOD_ROW]
    for key, value in changes.items():
        values[COLUMN[key]] = value
    return values


def _upload(client: TestClient, headers: dict, content: bytes, dry_run: bool, name="datos.xlsx"):
    return client.post(
        f"/v1/imports?dry_run={str(dry_run).lower()}",
        headers=headers,
        files={"file": (name, content, XLSX_MEDIA_TYPE)},
    )


def test_template_downloads_with_the_expected_headers(
    client: TestClient, db_session: Session
) -> None:
    owner = make_owner(db_session)
    response = ok(client, "GET", "/v1/imports/template.xlsx", owner.headers)
    workbook = load_workbook(BytesIO(response.content))
    assert workbook.sheetnames == ["Contratos", "Instrucciones"]
    assert [c.value for c in workbook["Contratos"][1]] == [t for _, t in IMPORT_COLUMNS]
    assert client.get("/v1/imports/template.xlsx").status_code == 401


def test_import_dry_run_then_commit(client: TestClient, db_session: Session) -> None:
    owner = make_owner(db_session)
    # 3 months of rent as a deposit: warning only.
    second = row(unit="1B", tenant_name="Luis Castillo", phone="305 555 0202", deposit=75000)
    content = _xlsx([GOOD_ROW, second])

    dry = _upload(client, owner.headers, content, dry_run=True).json()
    assert dry["errors"] == [] and dry["rows_ok"] == 2 and dry["imported"] is False
    assert {w["code"] for w in dry["warnings"]} == {
        "phone_not_do_area_code",
        "deposit_above_legal_max",
    }
    assert db_session.scalar(select(func.count()).select_from(Lease)) == 0

    done = _upload(client, owner.headers, content, dry_run=False).json()
    assert done["imported"] is True
    assert done["created"] == {"properties": 1, "units": 2, "tenants": 2, "leases": 2}
    org = owner.org.id
    assert (
        db_session.scalar(
            select(func.count())
            .select_from(ConsentRecord)
            .where(ConsentRecord.organization_id == org)
        )
        == 2
    )
    assert (
        db_session.scalar(
            select(func.count())
            .select_from(TimelineEvent)
            .where(TimelineEvent.event_type == "import.completed")
        )
        == 1
    )
    # Importing the same file again: both units already have an active lease.
    again = _upload(client, owner.headers, content, dry_run=False).json()
    assert again["imported"] is False and len(again["errors"]) == 2


def test_import_is_all_or_nothing_with_errors_by_row_and_column(
    client: TestClient, db_session: Session
) -> None:
    owner = make_owner(db_session)
    bad = row(unit="2A", phone="555", rent="mucho", due_day=40, consent="No", type="Castillo")
    duplicate = [*GOOD_ROW]
    report = _upload(client, owner.headers, _xlsx([GOOD_ROW, bad, duplicate]), dry_run=False).json()
    assert report["imported"] is False and report["rows_total"] == 3 and report["rows_ok"] == 1
    by_cell = {(e["row"], e["column"]) for e in report["errors"]}
    assert {
        (3, "Tipo de propiedad"),
        (3, "Teléfono"),
        (3, "Renta"),
        (3, "Día de pago"),
        (3, "Consentimiento WhatsApp"),
        (4, "Unidad"),
    } == by_cell
    assert db_session.scalar(select(func.count()).select_from(Unit)) == 0
    assert db_session.scalar(select(func.count()).select_from(Tenant)) == 0


def test_import_rejects_wrong_files(client: TestClient, db_session: Session) -> None:
    owner = make_owner(db_session)
    assert _upload(client, owner.headers, b"a,b", True, name="datos.csv").status_code == 422
    assert (
        _upload(client, owner.headers, b"not a zip", True).json()["detail"]["code"]
        == "unreadable_file"
    )
    missing = _upload(client, owner.headers, _xlsx([], headers=["Apartamento"]), True).json()
    assert "Faltan columnas" in missing["errors"][0]["message"]
    big = _upload(client, owner.headers, b"0" * (2 * 1024 * 1024 + 10), True)
    assert big.status_code == 413
    too_many = _xlsx([row(unit=f"U{i}") for i in range(501)])
    assert (
        "más de 500 filas"
        in _upload(client, owner.headers, too_many, True).json()["errors"][0]["message"]
    )


def test_import_creates_each_type_of_property(client: TestClient, db_session: Session) -> None:
    owner = make_owner(db_session)
    rows = [
        row(),
        row(building="Los Pinos", type="Casas", unit=5, tenant_name="Luis", phone="8095550202"),
        # The type may come in only one of the rows, in any order.
        row(building="los pinos", type=None, unit=6, tenant_name="Rosa", phone="8095550203"),
        row(building="Casa Naco", type="Casa individual", unit=None, phone="8095550204"),
    ]
    done = _upload(client, owner.headers, _xlsx(rows), dry_run=False).json()
    assert done["errors"] == []
    assert done["created"] == {"properties": 3, "units": 4, "tenants": 4, "leases": 4}
    listed = ok(client, "GET", "/v1/properties", owner.headers).json()
    assert [(p["name"], p["type"], p["units_total"]) for p in listed] == [
        ("Casa Naco", "single_house", 1),
        ("Los Pinos", "houses", 2),
        ("Residencial Sol", "apartments", 1),
    ]
    assert listed[0]["address"] == "Calle 1"


def test_import_checks_the_type_and_the_only_unit_of_a_house(
    client: TestClient, db_session: Session
) -> None:
    owner = make_owner(db_session)
    make_building(db_session, owner.org, name="Los Pinos", type=PropertyType.HOUSES)
    db_session.commit()
    rows = [
        row(type=None),  # a new property needs its type
        row(building="Los Pinos", unit="1"),  # it is "Casas" in the app
        row(building="Casa Naco", type="Casa individual", unit=None),
        row(building="Casa Naco", type="Casa individual", unit="2", phone="8095550209"),
        row(building="Los Pinos", type=None, unit=None),
    ]
    report = _upload(client, owner.headers, _xlsx(rows), dry_run=False).json()
    assert report["imported"] is False
    assert [(e["row"], e["column"]) for e in report["errors"]] == [
        (2, "Tipo de propiedad"),
        (3, "Tipo de propiedad"),
        (5, "Unidad"),
        (6, "Unidad"),
    ]
    assert db_session.scalar(select(func.count()).select_from(Lease)) == 0


def test_import_asks_the_same_two_questions(
    client: TestClient, db_session: Session, freeze_time
) -> None:
    """An old contract, already past its end: this month paid, and 6,000 from before."""
    freeze_time(dt.datetime(2026, 12, 26, 14, tzinfo=dt.UTC))
    owner = make_owner(db_session)
    old = {"start_date": dt.date(2024, 3, 1), "end_date": dt.date(2025, 3, 1)}
    rows = [
        row(**old, month_paid="Sí", previous_balance=6000, previous_due_on="10/10/2026"),
        row(unit="1B", phone="8095550202", previous_balance=0),
    ]
    done = _upload(client, owner.headers, _xlsx(rows), dry_run=False).json()
    assert done["errors"] == [] and done["imported"]
    leases = ok(client, "GET", "/v1/leases", owner.headers).json()
    by_unit = {r["unit_code"]: r for r in leases}
    assert {r["billed_from"] for r in leases} == {"2026-12"}
    assert by_unit["1A"]["status"]["detail"] == "77 días"
    assert by_unit["1A"]["status"]["amount_due"] == "6000.00"
    assert by_unit["1B"]["status"]["amount_due"] == "25000.00"
    paid = db_session.scalars(select(Payment)).one()
    assert (paid.source, paid.paid_on, paid.method) == (PaymentSource.BEFORE_APP, None, None)

    sheet = load_workbook(
        BytesIO(ok(client, "GET", "/v1/payments/export.xlsx", owner.headers).content)
    ).active
    assert [c.value for c in sheet[2]][:1] == ["Pagado antes de usar la app"]
    listed = ok(client, "GET", "/v1/payments", owner.headers).json()["items"]
    assert [(p["paid_on"], p["source"]) for p in listed] == [(None, "before_app")]


def test_import_refuses_answers_that_do_not_fit(
    client: TestClient, db_session: Session, freeze_time
) -> None:
    freeze_time(dt.datetime(2026, 12, 26, 14, tzinfo=dt.UTC))
    owner = make_owner(db_session)
    rows = [
        row(start_date=dt.date(2027, 1, 1), month_paid="Sí"),
        row(unit="2", previous_balance=-5),
        row(unit="3", previous_balance=500, previous_due_on=dt.date(2025, 12, 1)),
        row(unit="4", month_paid=None),
        row(unit="5", previous_due_on=dt.date(2026, 11, 1)),
    ]
    report = _upload(client, owner.headers, _xlsx(rows), dry_run=True).json()
    assert [(e["row"], e["column"]) for e in report["errors"]] == [
        (2, "¿Este mes está pagado?"),
        (3, "Debe de antes"),
        (4, "Debe desde"),
        (5, "¿Este mes está pagado?"),
        (6, "Debe de antes"),
    ]
