"""Add renewable profile capture leases.

Revision ID: 0010_profile_capture_leases
Revises: 0009_exchange_rates
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_profile_capture_leases"
down_revision = "0009_exchange_rates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "profile_capture_leases",
        sa.Column("name", sa.String(80), primary_key=True),
        sa.Column("owner_id", sa.String(36), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("profile_capture_leases")
