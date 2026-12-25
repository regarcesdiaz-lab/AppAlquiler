"""owner's WhatsApp, recorded and voided payments, attachments

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-24 10:12:41.502877

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0006'
down_revision: str | None = '0005'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Enum columns are text + CHECK: new values mean a new constraint. (table, constraint, column,
# values before, values after)
ENUM_CHECKS = (
    ('payments', 'payment_status', 'status',
     ('reported', 'confirmed', 'rejected'),
     ('reported', 'confirmed', 'rejected', 'voided')),
    ('payments', 'payment_source', 'source',
     ('whatsapp_receipt', 'manual_cash', 'card_link', 'owner_upload'),
     ('owner_recorded', 'whatsapp_receipt', 'card_link', 'owner_upload')),
    ('payment_promises', 'promise_status', 'status',
     ('active', 'kept', 'broken'),
     ('active', 'kept', 'broken', 'replaced')),
    ('documents', 'document_type', 'type',
     ('lease_contract', 'id_card', 'other'),
     ('lease_contract', 'id_card', 'receipt', 'unit_condition', 'other')),
    ('consent_records', 'consent_method', 'method',
     ('contract_clause', 'whatsapp_reply', 'portal'),
     ('contract_clause', 'whatsapp_reply', 'portal', 'owner_recorded')),
)


def _drop_enum_checks() -> None:
    for table, name, *_ in ENUM_CHECKS:
        op.drop_constraint(op.f(f'ck_{table}_{name}'), table, type_='check')


def _create_enum_checks(after: bool) -> None:
    for table, name, column, old, new in ENUM_CHECKS:
        listed = ", ".join(f"'{v}'" for v in (new if after else old))
        op.create_check_constraint(op.f(f'ck_{table}_{name}'), table, f"{column} IN ({listed})")


def upgrade() -> None:
    op.add_column('organizations', sa.Column('contact_phone', sa.String(length=16), nullable=True))
    op.create_check_constraint(op.f('ck_organizations_contact_phone_e164'), 'organizations', r"contact_phone ~ '^\+[1-9][0-9]{7,14}$'")

    op.add_column('payments', sa.Column('method', sa.String(length=32), nullable=True))
    op.add_column('payments', sa.Column('note', sa.String(length=500), nullable=True))
    op.add_column('payments', sa.Column('idempotency_key', sa.Uuid(), nullable=True))
    op.add_column('payments', sa.Column('voided_by_user_id', sa.Uuid(), nullable=True))
    op.add_column('payments', sa.Column('voided_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('payments', sa.Column('void_reason', sa.String(length=300), nullable=True))
    op.create_unique_constraint(op.f('uq_payments_organization_id_idempotency_key'), 'payments', ['organization_id', 'idempotency_key'])
    op.create_foreign_key(op.f('fk_payments_organization_id_voided_by_user_id'), 'payments', 'users', ['organization_id', 'voided_by_user_id'], ['organization_id', 'id'])

    op.create_index('uq_ledger_entries_payment_void', 'ledger_entries', ['payment_id'], unique=True, postgresql_where=sa.text("type = 'adjustment' AND payment_id IS NOT NULL"))

    op.add_column('payment_promises', sa.Column('note', sa.String(length=500), nullable=True))
    op.add_column('payment_promises', sa.Column('closed_by_payment_id', sa.Uuid(), nullable=True))
    op.create_foreign_key(op.f('fk_payment_promises_organization_id_closed_by_payment_id'), 'payment_promises', 'payments', ['organization_id', 'closed_by_payment_id'], ['organization_id', 'id'])

    op.add_column('documents', sa.Column('payment_id', sa.Uuid(), nullable=True))
    op.add_column('documents', sa.Column('note', sa.String(length=500), nullable=True))
    op.create_foreign_key(op.f('fk_documents_organization_id_payment_id'), 'documents', 'payments', ['organization_id', 'payment_id'], ['organization_id', 'id'])

    _drop_enum_checks()
    # Cash payments were recorded by the owner; their note was kept in "reference".
    op.execute("UPDATE payments SET source = 'owner_recorded', method = 'cash', note = reference, reference = NULL WHERE source = 'manual_cash'")
    _create_enum_checks(after=True)
    op.create_check_constraint(op.f('ck_payments_payment_method'), 'payments', "method IN ('transfer', 'cash', 'deposit', 'other')")
    op.create_check_constraint(op.f('ck_payments_owner_recorded_has_method'), 'payments', "source <> 'owner_recorded' OR method IS NOT NULL")
    op.create_check_constraint(op.f('ck_payments_voided_by_a_user_with_a_reason'), 'payments', "num_nonnulls(voided_at, voided_by_user_id, void_reason) = CASE WHEN status = 'voided' THEN 3 ELSE 0 END")

    # Notices prepared with the old text mention the tenant's link, which no longer opens.
    op.execute("UPDATE inbox_items SET status = 'dismissed', resolved_at = now() WHERE type = 'notice_ready' AND status = 'open'")
    op.execute("UPDATE messages SET status = 'expired' WHERE status = 'ready'")


def downgrade() -> None:
    _drop_enum_checks()
    op.drop_constraint(op.f('ck_payments_voided_by_a_user_with_a_reason'), 'payments', type_='check')
    op.drop_constraint(op.f('ck_payments_owner_recorded_has_method'), 'payments', type_='check')
    op.drop_constraint(op.f('ck_payments_payment_method'), 'payments', type_='check')
    # Rows with values the previous version doesn't know are mapped to the closest one. The
    # ledger keeps a voided payment and its contrary movement, so no balance changes.
    op.execute("UPDATE payments SET status = 'confirmed' WHERE status = 'voided'")
    op.execute("UPDATE payments SET source = 'manual_cash', reference = coalesce(left(note, 100), reference) WHERE source = 'owner_recorded'")
    op.execute("UPDATE payment_promises SET status = 'broken' WHERE status = 'replaced'")
    op.execute("UPDATE documents SET type = 'other' WHERE type IN ('receipt', 'unit_condition')")
    op.execute("UPDATE consent_records SET method = 'whatsapp_reply' WHERE method = 'owner_recorded'")
    _create_enum_checks(after=False)

    op.drop_constraint(op.f('fk_documents_organization_id_payment_id'), 'documents', type_='foreignkey')
    op.drop_column('documents', 'note')
    op.drop_column('documents', 'payment_id')
    op.drop_constraint(op.f('fk_payment_promises_organization_id_closed_by_payment_id'), 'payment_promises', type_='foreignkey')
    op.drop_column('payment_promises', 'closed_by_payment_id')
    op.drop_column('payment_promises', 'note')
    op.drop_index('uq_ledger_entries_payment_void', table_name='ledger_entries', postgresql_where=sa.text("type = 'adjustment' AND payment_id IS NOT NULL"))
    op.drop_constraint(op.f('fk_payments_organization_id_voided_by_user_id'), 'payments', type_='foreignkey')
    op.drop_constraint(op.f('uq_payments_organization_id_idempotency_key'), 'payments', type_='unique')
    op.drop_column('payments', 'void_reason')
    op.drop_column('payments', 'voided_at')
    op.drop_column('payments', 'voided_by_user_id')
    op.drop_column('payments', 'idempotency_key')
    op.drop_column('payments', 'note')
    op.drop_column('payments', 'method')
    op.drop_constraint(op.f('ck_organizations_contact_phone_e164'), 'organizations', type_='check')
    op.drop_column('organizations', 'contact_phone')
