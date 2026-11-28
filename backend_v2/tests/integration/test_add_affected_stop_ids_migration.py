"""
Integration tests for migration 5349902cd6cc (issue #2008), run against real
Postgres: service_alerts gains affected_stop_ids, existing rows read as an empty
list, and the downgrade drops the column again.
"""

import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

migration = importlib.import_module(
    "trackrat.db.migrations.versions."
    "20261128_2353-5349902cd6cc_add_affected_stop_ids_to_service_alerts"
)

HAS_COLUMN = text(
    "SELECT count(*) FROM information_schema.columns"
    " WHERE table_name = 'service_alerts' AND column_name = 'affected_stop_ids'"
)


def _run(session: Session, step: str) -> None:
    context = MigrationContext.configure(session.connection())
    with Operations.context(context):
        getattr(migration, step)()


class TestAddAffectedStopIds:
    async def test_upgrade_adds_column_and_existing_rows_read_empty(
        self, db_session: AsyncSession
    ) -> None:
        # The test schema is built from the models; put the table back to its
        # pre-migration shape, holding a row written before the column existed.
        await db_session.execute(
            text("ALTER TABLE service_alerts DROP COLUMN affected_stop_ids")
        )
        await db_session.execute(
            text(
                "INSERT INTO service_alerts (alert_id, data_source, alert_type,"
                " affected_route_ids, header_text, active_periods, is_active)"
                " VALUES ('lmm:planned_work:36507', 'SUBWAY', 'planned_work',"
                " '[\"7\"]', 'In Queens, no [7] at Flushing-Main St', '[]', true)"
            )
        )

        await db_session.run_sync(_run, "upgrade")

        stored = await db_session.scalar(
            text("SELECT affected_stop_ids::text FROM service_alerts")
        )
        print(f"pre-existing row after upgrade: affected_stop_ids={stored}")
        assert stored == "[]"

    async def test_downgrade_drops_the_column(self, db_session: AsyncSession) -> None:
        assert await db_session.scalar(HAS_COLUMN) == 1

        await db_session.run_sync(_run, "downgrade")

        remaining = await db_session.scalar(HAS_COLUMN)
        print(f"affected_stop_ids columns after downgrade: {remaining}")
        assert remaining == 0
