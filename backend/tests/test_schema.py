"""Structural checks: the migration matches the models and the non-negotiable rules hold
for every table, including the ones added in the future."""

import uuid

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import (
    DateTime,
    Engine,
    Float,
    ForeignKeyConstraint,
    Numeric,
    UniqueConstraint,
    inspect,
    text,
)
from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.core.db import Base, make_engine
from tests.db_utils import alembic_config, drop_database, ensure_database_exists

# Not scoped to an organization: the deletion log must outlive the organization it records.
GLOBAL_TABLES = {
    "organizations",
    "account_deletion_requests",
    # WhatsApp platform tables: a message from an unknown number belongs to no organization.
    "whatsapp_inbound_events",
    "whatsapp_conversations",
}
APPEND_ONLY_TABLES = {"timeline_events", "ledger_entries"}


def business_tables():
    return [t for name, t in Base.metadata.tables.items() if name not in GLOBAL_TABLES]


def test_migration_matches_models(test_engine: Engine) -> None:
    with test_engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        assert compare_metadata(context, Base.metadata) == []


def test_v1_tables_exist(test_engine: Engine) -> None:
    tables = set(inspect(test_engine).get_table_names())
    assert set(Base.metadata.tables) <= tables
    assert len(Base.metadata.tables) == 27


@pytest.mark.parametrize("table", business_tables(), ids=lambda t: t.name)
def test_business_table_is_scoped_to_an_organization(table) -> None:
    column = table.c.get("organization_id")
    assert column is not None and not column.nullable
    fk_targets = {fk.column.table.name for fk in column.foreign_keys}
    assert "organizations" in fk_targets
    # Target for composite foreign keys from other tables.
    unique_sets = [
        {c.name for c in constraint.columns}
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    ]
    assert {"organization_id", "id"} in unique_sets


@pytest.mark.parametrize("table", business_tables(), ids=lambda t: t.name)
def test_references_between_business_tables_include_the_organization(table) -> None:
    for constraint in table.constraints:
        if not isinstance(constraint, ForeignKeyConstraint):
            continue
        if constraint.referred_table.name in GLOBAL_TABLES:
            continue
        columns = [c.name for c in constraint.columns]
        assert columns[0] == "organization_id", f"{table.name}: {columns} is not org-scoped"


def test_money_is_decimal_12_2_and_never_float() -> None:
    for table in Base.metadata.tables.values():
        for column in table.columns:
            assert not isinstance(column.type, Float), f"{table.name}.{column.name} is a float"
            if isinstance(column.type, Numeric):
                assert (column.type.precision, column.type.scale) == (12, 2), (
                    f"{table.name}.{column.name}"
                )


def test_timestamps_are_timezone_aware() -> None:
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, DateTime):
                assert column.type.timezone, f"{table.name}.{column.name} is not timestamptz"


def test_append_only_triggers_exist(test_engine: Engine) -> None:
    with test_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT c.relname, t.tgname FROM pg_trigger t "
                "JOIN pg_class c ON c.oid = t.tgrelid WHERE NOT t.tgisinternal"
            )
        ).all()
    triggers = {(table, name) for table, name in rows}
    for table in APPEND_ONLY_TABLES:
        assert (table, f"{table}_append_only_rows") in triggers
        assert (table, f"{table}_append_only_truncate") in triggers


def test_migrations_downgrade_and_upgrade_cleanly() -> None:
    base_url = make_url(get_settings().TEST_DATABASE_URL)
    url = base_url.set(database=f"{base_url.database}_migrations_{uuid.uuid4().hex[:8]}")
    url_str = url.render_as_string(hide_password=False)
    ensure_database_exists(url_str)
    try:
        config = alembic_config(url_str)
        command.upgrade(config, "head")
        command.downgrade(config, "base")
        engine = make_engine(url_str)
        try:
            assert set(inspect(engine).get_table_names()) == {"alembic_version"}
            with engine.connect() as conn:
                leftover = conn.execute(
                    text("SELECT 1 FROM pg_proc WHERE proname = 'forbid_append_only_mutation'")
                ).first()
            assert leftover is None
        finally:
            engine.dispose()
        command.upgrade(config, "head")
    finally:
        drop_database(url_str)


def test_0006_keeps_the_cash_payments_and_retires_the_old_notices() -> None:
    base_url = make_url(get_settings().TEST_DATABASE_URL)
    url = base_url.set(database=f"{base_url.database}_data_{uuid.uuid4().hex[:8]}")
    url_str = url.render_as_string(hide_password=False)
    ensure_database_exists(url_str)
    engine = make_engine(url_str)
    ids = {k: uuid.uuid4() for k in ("org", "user", "unit", "tenant", "lease", "payment", "msg")}
    try:
        config = alembic_config(url_str)
        command.upgrade(config, "0005")
        with engine.begin() as conn:
            for statement in (
                "INSERT INTO organizations (id, name) VALUES (:org, 'Vieja')",
                "INSERT INTO users (id, organization_id, email, full_name, role)"
                " VALUES (:user, :org, 'a@example.com', 'Ana', 'owner')",
                "INSERT INTO units (id, organization_id, code) VALUES (:unit, :org, '1A')",
                "INSERT INTO tenants (id, organization_id, full_name, phone)"
                " VALUES (:tenant, :org, 'Luis', '+18095550101')",
                "INSERT INTO leases (id, organization_id, unit_id, tenant_id, rent_amount,"
                " due_day, deposit_amount, start_date)"
                " VALUES (:lease, :org, :unit, :tenant, 25000, 1, 0, '2026-01-01')",
                "INSERT INTO payments (id, organization_id, lease_id, amount, paid_on, status,"
                " source, reference, confirmed_by_user_id, confirmed_at) VALUES (:payment, :org,"
                " :lease, 25000, '2026-11-01', 'confirmed', 'manual_cash', 'Recibo 15', :user,"
                " now())",
                "INSERT INTO messages (id, organization_id, lease_id, channel, direction, kind,"
                " content_type, body, status, expires_at) VALUES (:msg, :org, :lease, 'assisted',"
                " 'outbound', 'welcome', 'template', 'x', 'ready', now())",
                "INSERT INTO inbox_items (organization_id, lease_id, message_id, type, summary,"
                " status, priority) VALUES (:org, :lease, :msg, 'notice_ready', 'x', 'open', 2)",
            ):
                conn.execute(text(statement), ids)
        query = text("SELECT source, method, note, reference, status FROM payments")
        command.upgrade(config, "0006")
        with engine.connect() as conn:
            row = conn.execute(query).one()
            assert tuple(row) == ("owner_recorded", "cash", "Recibo 15", None, "confirmed")
            assert conn.execute(text("SELECT status FROM messages")).scalar() == "expired"
            assert conn.execute(text("SELECT status FROM inbox_items")).scalar() == "dismissed"
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE payments SET status = 'voided', voided_at = now(),"
                    " voided_by_user_id = :user, void_reason = 'Error'"
                ),
                ids,
            )
        command.downgrade(config, "0005")
        with engine.connect() as conn:
            row = conn.execute(text("SELECT source, reference, status FROM payments")).one()
            assert tuple(row) == ("manual_cash", "Recibo 15", "confirmed")
    finally:
        engine.dispose()
        drop_database(url_str)


def test_0007_gives_every_unit_a_property_and_keeps_every_balance() -> None:
    base_url = make_url(get_settings().TEST_DATABASE_URL)
    url = base_url.set(database=f"{base_url.database}_data_{uuid.uuid4().hex[:8]}")
    url_str = url.render_as_string(hide_password=False)
    ensure_database_exists(url_str)
    engine = make_engine(url_str)
    names = ("org", "user", "tower", "row", "home", "t1", "h1", "h2", "c1", "loose", "house")
    ids = {k: uuid.uuid4() for k in (*names, "tenant", "lease", "new_lease", "before")}
    balance = text("SELECT sum(amount) FROM ledger_entries")
    units = text(
        "SELECT b.name, b.type, b.address, u.code FROM units u"
        " JOIN buildings b ON b.id = u.building_id ORDER BY b.name, u.code"
    )
    expected = [
        ("Apto 2B", "apartments", None, "2B"),
        ("Casa Naco", "houses", None, "Casa 1"),
        ("Casa Naco", "houses", None, "Casa 2"),
        ("Casa Naco (2)", "single_house", "Calle 5", "Casa"),
        ("Mi casa", "single_house", None, "Casa"),
        ("Torre", "apartments", None, "1A"),
    ]

    def run(*statements: str) -> None:
        with engine.begin() as conn:
            for statement in statements:
                conn.execute(text(statement), ids)

    try:
        config = alembic_config(url_str)
        command.upgrade(config, "0006")
        run(
            "INSERT INTO organizations (id, name) VALUES (:org, 'Vieja')",
            "INSERT INTO users (id, organization_id, email, full_name, role)"
            " VALUES (:user, :org, 'a@example.com', 'Ana', 'owner')",
            "INSERT INTO buildings (id, organization_id, name) VALUES (:tower, :org, 'Torre'),"
            " (:row, :org, 'Casa Naco'), (:home, :org, 'Mi casa')",
            "INSERT INTO units (id, organization_id, building_id, code, address) VALUES"
            " (:t1, :org, :tower, '1A', NULL), (:h1, :org, :row, 'Casa 1', NULL),"
            " (:h2, :org, :row, 'Casa 2', NULL), (:c1, :org, :home, 'Casa', NULL),"
            " (:loose, :org, NULL, '2B', NULL), (:house, :org, NULL, 'Casa Naco', 'Calle 5')",
            "INSERT INTO tenants (id, organization_id, full_name, phone)"
            " VALUES (:tenant, :org, 'Luis', '+18095550101')",
            "INSERT INTO leases (id, organization_id, unit_id, tenant_id, rent_amount, due_day,"
            " deposit_amount, start_date, created_at) VALUES (:lease, :org, :t1, :tenant, 25000,"
            " 1, 0, '2024-01-01', '2026-10-01 02:00+00'),"
            " (:new_lease, :org, :loose, :tenant, 100, 1, 0, '2024-01-01', '2026-10-01 02:00+00')",
            "INSERT INTO ledger_entries (organization_id, lease_id, type, amount, period) VALUES"
            " (:org, :lease, 'charge', 25000, '2026-11'), (:org, :lease, 'charge', 25000,"
            " '2026-12'), (:org, :lease, 'adjustment', -10000, '2026-11')",
        )
        for _ in range(2):  # applied, undone and applied again
            command.upgrade(config, "0007")
            with engine.connect() as conn:
                assert [tuple(r) for r in conn.execute(units)] == expected
                assert conn.execute(balance).scalar() == 40_000
                billed = conn.execute(text("SELECT rent_amount, billed_from FROM leases")).all()
                # From the first charge; without any, from the (local) month it was added.
                assert {int(rent): month for rent, month in billed} == {
                    25_000: "2026-11",
                    100: "2026-09",
                }
            run(
                "INSERT INTO payments (id, organization_id, lease_id, amount, status, source,"
                " confirmed_by_user_id, confirmed_at) VALUES (:before, :org, :lease, 100,"
                " 'confirmed', 'before_app', :user, '2026-12-02 02:00+00')"
                " ON CONFLICT DO NOTHING"
            )
            command.downgrade(config, "0006")
            with engine.connect() as conn:
                assert conn.execute(balance).scalar() == 40_000
                row = conn.execute(text("SELECT source, method, paid_on FROM payments")).one()
                assert tuple(row)[:2] == ("owner_recorded", "other") and row.paid_on
        command.upgrade(config, "head")
    finally:
        engine.dispose()
        drop_database(url_str)
