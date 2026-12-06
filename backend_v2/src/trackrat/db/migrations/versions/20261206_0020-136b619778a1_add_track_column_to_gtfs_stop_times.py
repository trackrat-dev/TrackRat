"""add track column to gtfs_stop_times

Revision ID: 136b619778a1
Revises: cb5cba80e111
Create Date: 2026-12-06 00:20:38.242401

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "136b619778a1"
down_revision = "cb5cba80e111"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable track column to gtfs_stop_times."""
    op.add_column("gtfs_stop_times", sa.Column("track", sa.String(10)))


def downgrade() -> None:
    """Remove track column from gtfs_stop_times."""
    op.drop_column("gtfs_stop_times", "track")
