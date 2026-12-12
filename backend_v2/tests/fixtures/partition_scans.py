"""Report which partitions of a partitioned table a query actually reads (issues #1993, #2090).

Monthly-partitioned tables (journey_stops, segment_transit_times) read every
partition when a query omits partition-key bounds: invisible on a test-sized
table, a statement timeout on production's. This replays the exact statement
(and bound parameters) a code path sent under EXPLAIN ANALYZE and returns the
partitions whose scans executed, so tests can pin pruning rather than just
results.
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession


def _scan_regex(table_name: str) -> re.Pattern[str]:
    return re.compile(
        rf" on ({re.escape(table_name)}_(?:y\d{{4}}_m\d{{2}}|default))\b(?:(?! on ).)*?\((?P<run>actual|never executed)"
    )


async def partitions_read(
    db: AsyncSession,
    table_name: str,
    run_query: Callable[[], Awaitable[Any]],
) -> tuple[set[str], str]:
    """Run ``run_query``, then EXPLAIN ANALYZE each statement touching ``table_name``.

    Returns (partitions whose scan executed at least once, full plan text).
    A partition pruned at plan time is absent from the plan; one pruned at
    run time is listed as "(never executed)". Neither counts as read.
    """
    statements: list[tuple[str, Any]] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        if table_name in statement and not statement.startswith("EXPLAIN"):
            statements.append((statement, parameters))

    sync_engine = db.bind.sync_engine
    event.listen(sync_engine, "before_cursor_execute", _capture)
    try:
        await run_query()
    finally:
        event.remove(sync_engine, "before_cursor_execute", _capture)

    assert statements, f"query under test sent no {table_name} statement"
    conn = await db.connection()
    plans = []
    for statement, parameters in statements:
        result = await conn.exec_driver_sql(
            "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF) " + statement,
            parameters,
        )
        plans.append("\n".join(row[0] for row in result))
    plan = "\n\n".join(plans)
    scan_re = _scan_regex(table_name)
    read = {
        m.group(1)
        for line in plan.splitlines()
        if (m := scan_re.search(line)) and m.group("run") == "actual"
    }
    return read, plan


async def journey_stops_partitions_read(
    db: AsyncSession, run_query: Callable[[], Awaitable[Any]]
) -> tuple[set[str], str]:
    """Run ``run_query`` and return which journey_stops partitions executed."""
    return await partitions_read(db, "journey_stops", run_query)
