"""Store source-separated nominal government bond benchmark yields.

Revision ID: 0012_government_bond_yields
Revises: 0011_asx_list_snapshots
"""

import sqlalchemy as sa
from alembic import op

revision = "0012_government_bond_yields"
down_revision = "0011_asx_list_snapshots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "government_bond_yields",
        sa.Column("country", sa.String(2), nullable=False),
        sa.Column("tenor_years", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(40), nullable=False),
        sa.Column("source_series", sa.String(40), nullable=False),
        sa.Column("observation_date", sa.Date(), nullable=False),
        sa.Column("yield_percent", sa.Numeric(16, 8), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("tenor_years IN (2, 3, 5, 10)", name="ck_bond_yields_tenor"),
        sa.PrimaryKeyConstraint("source", "source_series", "observation_date"),
    )
    op.create_index(
        "ix_bond_yields_lookup",
        "government_bond_yields",
        ["country", "tenor_years", sa.text("observation_date DESC")],
    )
    op.create_table(
        "government_bond_yield_progress",
        sa.Column("source", sa.String(40), nullable=False),
        sa.Column("source_series", sa.String(40), nullable=False),
        sa.Column("last_observation_date", sa.Date(), nullable=False),
        sa.Column("checked_through", sa.Date(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("source", "source_series"),
    )


def downgrade() -> None:
    op.drop_table("government_bond_yield_progress")
    op.drop_index("ix_bond_yields_lookup", table_name="government_bond_yields")
    op.drop_table("government_bond_yields")
