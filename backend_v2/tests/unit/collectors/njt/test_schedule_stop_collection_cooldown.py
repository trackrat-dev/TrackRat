"""The nightly NJT stop-list sweep waits out the upstream-5xx cooldown.

PR #2033 (issue #2007) short-circuits every NJT call for
``NJT_5XX_COOLDOWN_SECONDS`` after a burst of 5xx. The sweep in
``_collect_stop_lists_for_scheduled_trains`` asks for one train per ~0.25s, so
it ran straight through a 60s cooldown: ~240 trains skipped, each logged as
``failed_to_collect_stops_for_scheduled_train`` with a traceback, and never
retried that night. It now reads the client's deadline
(``njt_upstream_cooldown_remaining_seconds``) and sleeps until it passes.

The client is a real ``NJTransitClient`` with only its HTTP transport stubbed
(as in test_client_upstream_cooldown.py), so the cooldown check that would
skip the call is the production one. NJT answers each train with an all-null
body, which the real parser turns into ``NJTransitNullDataError`` — a no-write
outcome, so the test needs no stop fixtures. The cooldown is armed for a
fraction of a second; the process-global state is reset by the autouse
``reset_njt_upstream_cooldown`` fixture.
"""

import asyncio
import time
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from tests.unit.collectors.njt.test_client_error_observability import _stubbed_client
from tests.unit.collectors.njt.test_schedule_null_data_accounting import (  # noqa: F401
    _create_scheduled_journey,
    sqlite_engine,
    sqlite_session,
)
from trackrat.collectors.njt import client as client_module
from trackrat.collectors.njt import schedule as schedule_module
from trackrat.collectors.njt.client import NJT_REQUIRED_TRAIN_FIELDS
from trackrat.collectors.njt.schedule import NJTScheduleCollector

COOLDOWN_SECONDS = 0.4


def _null_data_response() -> Mock:
    body = dict.fromkeys(NJT_REQUIRED_TRAIN_FIELDS)
    response = Mock(spec=httpx.Response)
    response.status_code = 200
    response.text = str(body)
    response.raise_for_status = Mock(return_value=None)
    response.json = Mock(return_value=body)
    return response


@pytest.mark.asyncio
async def test_sweep_waits_out_an_active_cooldown_instead_of_skipping(
    sqlite_session: AsyncSession,  # noqa: F811
):
    for train_id in ("1000", "2000"):
        _create_scheduled_journey(sqlite_session, train_id=train_id)
    await sqlite_session.commit()

    client = await _stubbed_client()
    post_times: list[float] = []

    async def _post(*args, **kwargs):
        post_times.append(time.monotonic())
        return _null_data_response()

    client._client.post = AsyncMock(side_effect=_post)
    deadline = time.monotonic() + COOLDOWN_SECONDS
    client_module._njt_cooldown_until = deadline

    async def _in_transaction_mid_wait() -> bool:
        # Runs while the sweep sleeps out the cooldown before the first train.
        await asyncio.sleep(COOLDOWN_SECONDS / 2)
        return sqlite_session.in_transaction()

    with capture_logs() as entries:
        probe = asyncio.create_task(_in_transaction_mid_wait())
        stats = await NJTScheduleCollector(
            client
        )._collect_stop_lists_for_scheduled_trains(sqlite_session)
        in_transaction_mid_wait = await probe

    print(f"stats={stats} in_transaction_mid_wait={in_transaction_mid_wait}")
    print(f"deadline={deadline:.3f} post_times={[f'{t:.3f}' for t in post_times]}")
    print(f"events={[e.get('event') for e in entries]}")

    assert stats["stop_collections_attempted"] == 2, stats
    assert stats["stop_collections_failed"] == 0, (
        "trains were skipped through the cooldown instead of waiting it out: "
        f"{stats}"
    )
    assert (
        stats["stop_collections_no_upstream_data"] == 2
    ), f"both trains must actually reach NJT: {stats}"
    assert client._client.post.await_count == 2
    assert post_times[0] >= deadline, (
        f"first call reached NJT {deadline - post_times[0]:.3f}s before the "
        "cooldown ended"
    )

    waits = [
        e
        for e in entries
        if e.get("event") == "stop_collection_waiting_for_njt_cooldown"
    ]
    assert len(waits) == 1, f"only the first train sees an active cooldown: {waits}"
    assert 0 < waits[0]["wait_seconds"] <= COOLDOWN_SECONDS
    assert not in_transaction_mid_wait, (
        "the snapshot query's transaction was still open during the wait, "
        "pinning a pool connection for the whole cooldown"
    )


@pytest.mark.asyncio
async def test_sweep_does_not_wait_without_a_cooldown(
    sqlite_session: AsyncSession,  # noqa: F811
):
    """Control: with no cooldown the sweep neither logs a wait nor stalls."""
    _create_scheduled_journey(sqlite_session, train_id="1000")
    await sqlite_session.commit()

    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_null_data_response())

    with capture_logs() as entries:
        stats = await NJTScheduleCollector(
            client
        )._collect_stop_lists_for_scheduled_trains(sqlite_session)

    events = [e.get("event") for e in entries]
    print(f"stats={stats} events={events}")
    assert stats["stop_collections_no_upstream_data"] == 1, stats
    assert "stop_collection_waiting_for_njt_cooldown" not in events


@pytest.mark.asyncio
async def test_sweep_abandons_once_cooldown_waits_exceed_budget(
    sqlite_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """A cooldown longer than the remaining wait budget ends the sweep.

    In a sustained outage NJT re-arms the cooldown every few trains; waiting
    through each one stretched the sweep to hours while every train still
    failed. Past the budget the remaining trains are counted as abandoned and
    NJT is not called at all.
    """
    for train_id in ("1000", "2000"):
        _create_scheduled_journey(sqlite_session, train_id=train_id)
    await sqlite_session.commit()

    monkeypatch.setattr(
        schedule_module,
        "STOP_COLLECTION_COOLDOWN_WAIT_BUDGET_SECONDS",
        COOLDOWN_SECONDS / 2,
    )
    client = await _stubbed_client()
    client._client.post = AsyncMock(return_value=_null_data_response())
    client_module._njt_cooldown_until = time.monotonic() + COOLDOWN_SECONDS

    began = time.monotonic()
    with capture_logs() as entries:
        stats = await NJTScheduleCollector(
            client
        )._collect_stop_lists_for_scheduled_trains(sqlite_session)
    elapsed = time.monotonic() - began

    events = [e.get("event") for e in entries]
    print(f"stats={stats} elapsed={elapsed:.3f}s events={events}")
    assert stats["stop_collections_abandoned"] == 2, stats
    assert stats["stop_collections_attempted"] == 0, stats
    assert stats["stop_collections_failed"] == 0, stats
    assert client._client.post.await_count == 0
    assert "stop_collection_waiting_for_njt_cooldown" not in events
    abandoned = [
        e for e in entries if e.get("event") == "stop_collection_abandoned_njt_cooldown"
    ]
    assert len(abandoned) == 1, abandoned
    assert abandoned[0]["remaining_trains"] == 2
    assert elapsed < COOLDOWN_SECONDS, "the sweep waited instead of abandoning"


@pytest.mark.asyncio
async def test_cooldown_wait_budget_resets_after_a_train_reaches_njt(
    sqlite_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """The budget bounds consecutive waiting, not the whole night's.

    Two cooldowns, each within the budget but together over it, are separated
    by a train that reached NJT: a blip recovered from, so both trains are
    collected rather than the second being abandoned.
    """
    for train_id in ("1000", "2000"):
        _create_scheduled_journey(sqlite_session, train_id=train_id)
    await sqlite_session.commit()

    monkeypatch.setattr(
        schedule_module,
        "STOP_COLLECTION_COOLDOWN_WAIT_BUDGET_SECONDS",
        COOLDOWN_SECONDS * 1.5,
    )
    client = await _stubbed_client()

    async def _post_then_rearm(*args, **kwargs):
        # The first train reaches NJT; another job then trips the cooldown.
        client_module._njt_cooldown_until = time.monotonic() + COOLDOWN_SECONDS
        return _null_data_response()

    client._client.post = AsyncMock(side_effect=_post_then_rearm)
    client_module._njt_cooldown_until = time.monotonic() + COOLDOWN_SECONDS

    with capture_logs() as entries:
        stats = await NJTScheduleCollector(
            client
        )._collect_stop_lists_for_scheduled_trains(sqlite_session)

    events = [e.get("event") for e in entries]
    print(f"stats={stats} events={events}")
    assert (
        stats["stop_collections_abandoned"] == 0
    ), f"waits before the first train counted against the second: {stats}"
    assert stats["stop_collections_no_upstream_data"] == 2, stats
    assert events.count("stop_collection_waiting_for_njt_cooldown") == 2, events
