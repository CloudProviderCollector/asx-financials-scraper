"""Store dated and versioned ASX listed-company rosters.

Revision ID: 0011_asx_list_snapshots
Revises: 0010_profile_capture_leases
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0011_asx_list_snapshots"
down_revision = "0010_profile_capture_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "asx_listed_companies_snapshots",
        sa.Column("snapshot_id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("snapshot_date", sa.Date(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("companies", JSONB(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("version > 0", name="ck_asx_listed_companies_version"),
    )
    op.create_index(
        "uq_asx_listed_companies_date_version",
        "asx_listed_companies_snapshots",
        ["snapshot_date", "version"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(
        "uq_asx_listed_companies_date_version", table_name="asx_listed_companies_snapshots"
    )
    op.drop_table("asx_listed_companies_snapshots")
