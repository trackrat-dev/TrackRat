"""Report which journey_stops partitions a query actually reads (issue #1993).

journey_stops is RANGE-partitioned by journey_date. A query that never bounds
journey_date reads every partition: invisible on a test-sized table, a
statement timeout on production's. This replays the exact statement (and bound
parameters) a code path sent under EXPLAIN ANALYZE and returns the partitions
whose scans executed, so tests can pin pruning rather than just results.
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

_SCAN_RE = re.compile(
    r" on (journey_stops_(?:y\d{4}_m\d{2}|default))\b(?:(?! on ).)*?\((?P<run>actual|never executed)"
)


async def journey_stops_partitions_read(
    db: AsyncSession, run_query: Callable[[], Awaitable[Any]]
) -> tuple[set[str], str]:
    """Run ``run_query``, then EXPLAIN ANALYZE each statement it sent.

    Returns (partitions whose scan executed at least once, full plan text).
    A partition pruned at plan time is absent from the plan; one pruned at
    run time is listed as "(never executed)". Neither counts as read.
    """
    statements: list[tuple[str, Any]] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        if "journey_stops" in statement and not statement.startswith("EXPLAIN"):
            statements.append((statement, parameters))

    sync_engine = db.bind.sync_engine
    event.listen(sync_engine, "before_cursor_execute", _capture)
    try:
        await run_query()
    finally:
        event.remove(sync_engine, "before_cursor_execute", _capture)

    assert statements, "query under test sent no journey_stops statement"
    conn = await db.connection()
    plans = []
    for statement, parameters in statements:
        result = await conn.exec_driver_sql(
            "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF) " + statement,
            parameters,
        )
        plans.append("\n".join(row[0] for row in result))
    plan = "\n\n".join(plans)
    read = {
        m.group(1)
        for line in plan.splitlines()
        if (m := _SCAN_RE.search(line)) and m.group("run") == "actual"
    }
    return read, plan
