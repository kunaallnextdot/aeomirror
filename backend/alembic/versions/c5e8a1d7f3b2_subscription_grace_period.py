"""Grace period for failed subscription payments; provider-confirmed cancellations;
claims on paid work.

Additive only: four nullable columns and one table. Subscriptions that are already past due keep NULL, so
nobody who has already lost access gets it back for free. Existing cancellations keep NULL
too: "not confirmed by the provider", which is what scripts/reconcile_subscriptions.py fixes.

Revision ID: c5e8a1d7f3b2
Revises: b7f2c5a8d0e3
Create Date: 2026-12-25 12:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c5e8a1d7f3b2"
down_revision: Union[str, None] = "b7f2c5a8d0e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("subscriptions", sa.Column("past_due_since", sa.DateTime(), nullable=True))
    op.add_column("subscriptions", sa.Column("payment_url", sa.String(), nullable=True))
    op.add_column("subscriptions", sa.Column("grace_ended_notice_at", sa.DateTime(), nullable=True))
    op.add_column("subscriptions", sa.Column("cancel_confirmed_at", sa.DateTime(), nullable=True))
    op.create_table(
        "inflight_claims",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("token", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False))


def downgrade() -> None:
    op.drop_table("inflight_claims")
    op.drop_column("subscriptions", "cancel_confirmed_at")
    op.drop_column("subscriptions", "grace_ended_notice_at")
    op.drop_column("subscriptions", "payment_url")
    op.drop_column("subscriptions", "past_due_since")
