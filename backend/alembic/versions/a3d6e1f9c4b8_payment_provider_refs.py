"""Provider invoice / payment-intent ids on payments.

Additive only: two nullable, indexed columns. Existing rows keep NULL.

Revision ID: a3d6e1f9c4b8
Revises: f2c7a9d3b1e5
Create Date: 2026-12-25 00:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a3d6e1f9c4b8"
down_revision: Union[str, None] = "f2c7a9d3b1e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("payments", sa.Column("provider_invoice_id", sa.String(), nullable=True))
    op.add_column("payments", sa.Column("provider_payment_intent_id", sa.String(), nullable=True))
    op.create_index("ix_payments_provider_invoice_id", "payments", ["provider_invoice_id"])
    op.create_index("ix_payments_provider_payment_intent_id", "payments", ["provider_payment_intent_id"])


def downgrade() -> None:
    op.drop_index("ix_payments_provider_payment_intent_id", table_name="payments")
    op.drop_index("ix_payments_provider_invoice_id", table_name="payments")
    op.drop_column("payments", "provider_payment_intent_id")
    op.drop_column("payments", "provider_invoice_id")
