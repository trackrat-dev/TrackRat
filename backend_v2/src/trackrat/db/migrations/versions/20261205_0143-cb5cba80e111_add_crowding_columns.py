"""add crowding columns

Revision ID: cb5cba80e111
Revises: 838da805b4d7
Create Date: 2026-12-05 01:43:25.894196

Train crowding and car counts (services/crowding.py). All nullable, so
adding them is metadata-only on Postgres, including on the partitioned
journey_stops table.
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "cb5cba80e111"
down_revision = "838da805b4d7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add crowding columns to train_journeys and journey_stops."""
    op.add_column("train_journeys", sa.Column("car_count", sa.Integer()))
    op.add_column("train_journeys", sa.Column("crowding", sa.JSON()))
    op.add_column("journey_stops", sa.Column("crowding_forecast", sa.String(15)))
    op.add_column("journey_stops", sa.Column("crowding_observed", sa.String(15)))


def downgrade() -> None:
    """Remove crowding columns."""
    op.drop_column("journey_stops", "crowding_observed")
    op.drop_column("journey_stops", "crowding_forecast")
    op.drop_column("train_journeys", "crowding")
    op.drop_column("train_journeys", "car_count")
