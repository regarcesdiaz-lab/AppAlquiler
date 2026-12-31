"""property types, monthly charges, unlinking a tenant

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-26 22:10:00

"""
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0007'
down_revision: str | None = '0006'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SOURCES_BEFORE = "source IN ('owner_recorded', 'whatsapp_receipt', 'card_link', 'owner_upload')"
SOURCES_AFTER = "source IN ('owner_recorded', 'before_app', 'whatsapp_receipt', 'card_link', 'owner_upload')"
CANCELLED_ONCE = "type = 'adjustment' AND applies_to_entry_id IS NOT NULL"
NAME_LENGTH = 120


def _infer_types() -> None:
    """The type of today's buildings, from the codes of their units. The owner can correct it."""
    op.execute("""
        UPDATE buildings b SET type = CASE
          WHEN u.total = 1 AND u.named_casa = 1 THEN 'single_house'
          WHEN u.total > 0 AND u.houses = u.total THEN 'houses'
          ELSE 'apartments' END
        FROM (
          SELECT b2.id,
            count(u2.id) AS total,
            count(u2.id) FILTER (WHERE lower(trim(u2.code)) = 'casa') AS named_casa,
            count(u2.id) FILTER (WHERE lower(trim(u2.code)) LIKE 'casa%') AS houses
          FROM buildings b2 LEFT JOIN units u2 ON u2.building_id = b2.id
          GROUP BY b2.id
        ) u WHERE u.id = b.id""")


def _give_loose_units_a_property() -> None:
    """One property per loose unit. Grouping them by address would be a guess."""
    conn = op.get_bind()
    loose = conn.execute(sa.text(
        "SELECT id, organization_id, code, address FROM units WHERE building_id IS NULL ORDER BY created_at, code"
    )).all()
    for unit_id, org_id, code, address in loose:
        code = code.strip()
        house = code.lower().startswith('casa')
        base = code if house or code.lower().startswith(('apto', 'apt', 'apart')) else f'Apto {code}'
        name, n = base[:NAME_LENGTH], 1
        while conn.execute(
            sa.text('SELECT 1 FROM buildings WHERE organization_id = :org AND name = :name'),
            {'org': org_id, 'name': name},
        ).first():
            n += 1
            name = f'{base[:NAME_LENGTH - 6]} ({n})'
        building_id = uuid.uuid4()
        conn.execute(
            sa.text('INSERT INTO buildings (id, organization_id, name, type, address) VALUES (:id, :org, :name, :type, :address)'),
            {'id': building_id, 'org': org_id, 'name': name, 'type': 'single_house' if house else 'apartments', 'address': address},
        )
        conn.execute(
            sa.text('UPDATE units SET building_id = :building, address = NULL, code = :code WHERE id = :id'),
            {'building': building_id, 'code': 'Casa' if house else code, 'id': unit_id},
        )


def upgrade() -> None:
    # Properties
    op.add_column('buildings', sa.Column('type', sa.String(length=32), nullable=True))
    op.add_column('buildings', sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True))
    _infer_types()
    _give_loose_units_a_property()
    op.alter_column('buildings', 'type', nullable=False)
    op.create_check_constraint(op.f('ck_buildings_property_type'), 'buildings', "type IN ('apartments', 'houses', 'single_house')")
    op.alter_column('units', 'building_id', existing_type=sa.Uuid(), nullable=False)

    # The first month the app charges for
    op.add_column('leases', sa.Column('billed_from', sa.String(length=7), nullable=True))
    op.execute("""
        UPDATE leases l SET billed_from = coalesce(
          (SELECT min(e.period) FROM ledger_entries e WHERE e.lease_id = l.id AND e.type = 'charge'),
          to_char(greatest(l.start_date, (l.created_at AT TIME ZONE o.timezone)::date), 'YYYY-MM'))
        FROM organizations o WHERE o.id = l.organization_id""")
    op.alter_column('leases', 'billed_from', nullable=False)
    op.create_check_constraint(op.f('ck_leases_billed_from_format'), 'leases', r"billed_from ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'")

    # The ledger only gets new, empty columns: no row is touched.
    op.add_column('ledger_entries', sa.Column('due_on', sa.Date(), nullable=True))
    op.add_column('ledger_entries', sa.Column('applies_to_entry_id', sa.Uuid(), nullable=True))
    op.add_column('ledger_entries', sa.Column('reason', sa.String(length=300), nullable=True))
    op.add_column('ledger_entries', sa.Column('created_by_user_id', sa.Uuid(), nullable=True))
    op.add_column('ledger_entries', sa.Column('idempotency_key', sa.Uuid(), nullable=True))
    op.create_foreign_key(op.f('fk_ledger_entries_organization_id_applies_to_entry_id'), 'ledger_entries', 'ledger_entries', ['organization_id', 'applies_to_entry_id'], ['organization_id', 'id'])
    op.create_foreign_key(op.f('fk_ledger_entries_organization_id_created_by_user_id'), 'ledger_entries', 'users', ['organization_id', 'created_by_user_id'], ['organization_id', 'id'])
    op.create_unique_constraint(op.f('uq_ledger_entries_organization_id_idempotency_key'), 'ledger_entries', ['organization_id', 'idempotency_key'])
    op.create_check_constraint(op.f('ck_ledger_entries_owner_entry_has_reason'), 'ledger_entries', 'num_nonnulls(created_by_user_id, reason) IN (0, 2)')
    op.create_check_constraint(op.f('ck_ledger_entries_only_credits_apply_to_an_entry'), 'ledger_entries', "applies_to_entry_id IS NULL OR (type IN ('payment', 'adjustment') AND amount < 0)")
    op.create_index('uq_ledger_entries_cancelled_once', 'ledger_entries', ['applies_to_entry_id'], unique=True, postgresql_where=sa.text(CANCELLED_ONCE))

    # "Pagado antes de usar la app": no date and no method, because nobody gave them.
    op.alter_column('payments', 'paid_on', existing_type=sa.Date(), nullable=True)
    op.drop_constraint(op.f('ck_payments_payment_source'), 'payments', type_='check')
    op.create_check_constraint(op.f('ck_payments_payment_source'), 'payments', SOURCES_AFTER)
    op.create_check_constraint(op.f('ck_payments_only_before_app_has_no_date'), 'payments', "(source = 'before_app') = (paid_on IS NULL) AND (source <> 'before_app' OR method IS NULL)")


def downgrade() -> None:
    op.drop_constraint(op.f('ck_payments_only_before_app_has_no_date'), 'payments', type_='check')
    op.drop_constraint(op.f('ck_payments_payment_source'), 'payments', type_='check')
    # The previous version needs a date and a method: the day it was recorded, and "other".
    op.execute("""
        UPDATE payments p SET source = 'owner_recorded', method = 'other',
          paid_on = (p.created_at AT TIME ZONE o.timezone)::date
        FROM organizations o WHERE o.id = p.organization_id AND p.source = 'before_app'""")
    op.create_check_constraint(op.f('ck_payments_payment_source'), 'payments', SOURCES_BEFORE)
    op.alter_column('payments', 'paid_on', existing_type=sa.Date(), nullable=False)

    # The movements stay, with the same amounts: no balance changes. The owner's reasons are
    # also in the timeline.
    op.drop_index('uq_ledger_entries_cancelled_once', table_name='ledger_entries', postgresql_where=sa.text(CANCELLED_ONCE))
    op.drop_constraint(op.f('ck_ledger_entries_only_credits_apply_to_an_entry'), 'ledger_entries', type_='check')
    op.drop_constraint(op.f('ck_ledger_entries_owner_entry_has_reason'), 'ledger_entries', type_='check')
    op.drop_constraint(op.f('uq_ledger_entries_organization_id_idempotency_key'), 'ledger_entries', type_='unique')
    op.drop_constraint(op.f('fk_ledger_entries_organization_id_created_by_user_id'), 'ledger_entries', type_='foreignkey')
    op.drop_constraint(op.f('fk_ledger_entries_organization_id_applies_to_entry_id'), 'ledger_entries', type_='foreignkey')
    for column in ('idempotency_key', 'created_by_user_id', 'reason', 'applies_to_entry_id', 'due_on'):
        op.drop_column('ledger_entries', column)

    op.drop_constraint(op.f('ck_leases_billed_from_format'), 'leases', type_='check')
    op.drop_column('leases', 'billed_from')

    # The properties created for loose units stay.
    op.alter_column('units', 'building_id', existing_type=sa.Uuid(), nullable=True)
    op.drop_constraint(op.f('ck_buildings_property_type'), 'buildings', type_='check')
    op.drop_column('buildings', 'archived_at')
    op.drop_column('buildings', 'type')
