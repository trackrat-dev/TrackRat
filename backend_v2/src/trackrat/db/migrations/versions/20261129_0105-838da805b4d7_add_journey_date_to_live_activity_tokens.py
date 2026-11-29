"""add journey_date to live_activity_tokens

Revision ID: 838da805b4d7
Revises: 5349902cd6cc
Create Date: 2026-11-29 01:05:11.896944

Records which run of a train number a Live Activity follows, so the push job
can tell tonight's overnight run (dated tomorrow) from this morning's
completed run of the same number (issue #2046). Nullable: tokens from older
clients, and existing rows, keep the 2-day window lookup.
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "838da805b4d7"
down_revision = "5349902cd6cc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add live_activity_tokens.journey_date."""
    op.add_column(
        "live_activity_tokens",
        sa.Column("journey_date", sa.Date(), nullable=True),
    )


def downgrade() -> None:
    """Remove live_activity_tokens.journey_date."""
    op.drop_column("live_activity_tokens", "journey_date")
