"""add affected_stop_ids to service_alerts

Revision ID: 5349902cd6cc
Revises: 74985c32620b
Create Date: 2026-11-28 23:53:22.228927

Persists the raw feed stop_ids each alert names, so /alerts/service can expose
them and the E2E suite can tell a closure of a trip pair's own endpoint
("no [7] at Flushing-Main St") from one elsewhere on the line (issue #2008).
Existing rows start empty and fill on the next alert poll.
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "5349902cd6cc"
down_revision = "74985c32620b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add service_alerts.affected_stop_ids, defaulting to an empty list."""
    op.add_column(
        "service_alerts",
        sa.Column("affected_stop_ids", sa.JSON(), server_default="[]", nullable=False),
    )


def downgrade() -> None:
    """Remove service_alerts.affected_stop_ids."""
    op.drop_column("service_alerts", "affected_stop_ids")
