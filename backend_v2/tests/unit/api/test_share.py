"""Tests for the share-link OG-preview endpoints.

Covers:
- Pure string-formatting helpers (no DB)
- The HTML route's tag structure for found/not-found cases
- The image route's PNG output / 404 behavior

Helper-level tests use synthesized ``TrainJourney``/``JourneyStop`` instances
to avoid DB setup; route-level tests use the ``db_session`` fixture and the
``client`` fixture to hit FastAPI through ``TestClient``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.testclient import TestClient

from trackrat.api.share import (
    _arrival_at,
    _build_image_url,
    _build_spa_url,
    _departure_at,
    _format_clock_time,
    _format_share_copy,
    _format_share_strings,
    _format_time_range,
)
from trackrat.models.database import JourneyStop, TrainJourney

# Hoboken at 5:42 PM ET = 21:42 UTC
HOBOKEN_ARRIVAL_UTC = datetime(2026, 4, 24, 21, 42, tzinfo=UTC)


def _make_journey(
    *,
    train_id: str = "3957",
    data_source: str = "NJT",
    terminal: str = "HB",  # Hoboken
    is_cancelled: bool = False,
    observation_type: str = "OBSERVED",
    stops: list[JourneyStop] | None = None,
) -> TrainJourney:
    """Synthesize a TrainJourney. Not persisted — for pure-function tests."""
    j = TrainJourney(
        train_id=train_id,
        journey_date=date(2026, 4, 24),
        line_code="MC",
        line_name="Morris & Essex",
        destination="Hoboken",
        origin_station_code="DV",
        terminal_station_code=terminal,
        data_source=data_source,
        observation_type=observation_type,
        scheduled_departure=datetime(2026, 4, 24, 20, 30, tzinfo=UTC),
        is_cancelled=is_cancelled,
        has_complete_journey=True,
        stops_count=(len(stops) if stops is not None else 0),
    )
    j.stops = stops or []
    return j


# ---- pure-function helpers ----


class TestFormatClockTime:
    def test_pm_strips_leading_zero(self) -> None:
        # 21:42 UTC = 17:42 ET = "5:42 PM"
        from trackrat.utils.time import normalize_to_et

        assert _format_clock_time(normalize_to_et(HOBOKEN_ARRIVAL_UTC)) == "5:42 PM"

    def test_am_strips_leading_zero(self) -> None:
        from trackrat.utils.time import normalize_to_et

        # 12:15 UTC = 8:15 AM ET (during daylight savings)
        dt = datetime(2026, 4, 24, 12, 15, tzinfo=UTC)
        assert _format_clock_time(normalize_to_et(dt)) == "8:15 AM"


class TestArrivalAt:
    def test_prefers_actual_over_updated(self) -> None:
        actual = datetime(2026, 4, 24, 21, 40, tzinfo=UTC)
        updated = datetime(2026, 4, 24, 21, 50, tzinfo=UTC)
        scheduled = datetime(2026, 4, 24, 21, 30, tzinfo=UTC)
        stop = JourneyStop(
            station_code="HB",
            station_name="Hoboken",
            actual_arrival=actual,
            updated_arrival=updated,
            scheduled_arrival=scheduled,
        )
        journey = _make_journey(data_source="AMTRAK", stops=[stop])
        assert _arrival_at(journey, "HB") == actual

    def test_falls_back_to_scheduled_when_no_live_data(self) -> None:
        scheduled = datetime(2026, 4, 24, 21, 30, tzinfo=UTC)
        stop = JourneyStop(
            station_code="HB", station_name="Hoboken", scheduled_arrival=scheduled
        )
        journey = _make_journey(stops=[stop])
        assert _arrival_at(journey, "HB") == scheduled

    def test_njt_uses_max_of_updated_arrival_and_departure(self) -> None:
        """NJT semantic mismatch — updated_departure can be the live estimate."""
        updated_arr = datetime(2026, 4, 24, 21, 30, tzinfo=UTC)
        updated_dep = datetime(2026, 4, 24, 21, 50, tzinfo=UTC)  # later
        stop = JourneyStop(
            station_code="HB",
            station_name="Hoboken",
            updated_arrival=updated_arr,
            updated_departure=updated_dep,
        )
        journey = _make_journey(data_source="NJT", stops=[stop])
        assert _arrival_at(journey, "HB") == updated_dep

    def test_njt_terminal_skips_max_and_uses_arrival_estimate(self) -> None:
        """Issue #1492 applied to share previews: at the genuine terminal of a
        fully-sequenced NJT journey, ``DEP_TIME`` can be a later turnaround
        departure. The max() must not promote it into the shared arrival."""
        arrival_estimate = datetime(2026, 4, 24, 21, 30, tzinfo=UTC)  # live TIME
        turnaround_dep = datetime(2026, 4, 24, 21, 50, tzinfo=UTC)  # later DEP_TIME
        origin = JourneyStop(
            station_code="DV",
            station_name="Dover",
            stop_sequence=0,
            scheduled_departure=datetime(2026, 4, 24, 20, 30, tzinfo=UTC),
        )
        terminal = JourneyStop(
            station_code="HB",
            station_name="Hoboken",
            stop_sequence=1,
            updated_arrival=arrival_estimate,
            updated_departure=turnaround_dep,
        )
        journey = _make_journey(data_source="NJT", stops=[origin, terminal])
        assert (
            _arrival_at(journey, "HB") == arrival_estimate
        ), "Terminal arrival in share copy was inflated by the turnaround DEP_TIME"

    def test_njt_unsequenced_terminal_conservatively_keeps_max(self) -> None:
        """A not-yet-fully-collected journey (NULL stop_sequence) can't trust
        positional terminal detection (terminal_stop_index returns None), so the
        canonical max() stays in effect even at the terminal-coded stop."""
        updated_arr = datetime(2026, 4, 24, 21, 30, tzinfo=UTC)
        updated_dep = datetime(2026, 4, 24, 21, 50, tzinfo=UTC)
        stop = JourneyStop(
            station_code="HB",
            station_name="Hoboken",
            updated_arrival=updated_arr,
            updated_departure=updated_dep,
        )
        journey = _make_journey(data_source="NJT", stops=[stop])
        assert _arrival_at(journey, "HB") == updated_dep

    def test_njt_intermediate_stop_keeps_max_on_sequenced_journey(self) -> None:
        """The terminal exemption must not leak to intermediate stops: there the
        max() is what surfaces the live delayed estimate over the schedule."""
        schedule_dep = datetime(2026, 4, 24, 21, 10, tzinfo=UTC)  # DEP_TIME
        live_estimate = datetime(2026, 4, 24, 21, 25, tzinfo=UTC)  # TIME, delayed
        intermediate = JourneyStop(
            station_code="NP",
            station_name="Newark Penn",
            stop_sequence=1,
            updated_arrival=live_estimate,
            updated_departure=schedule_dep,
        )
        terminal = JourneyStop(
            station_code="HB",
            station_name="Hoboken",
            stop_sequence=2,
            scheduled_arrival=datetime(2026, 4, 24, 21, 45, tzinfo=UTC),
        )
        journey = _make_journey(data_source="NJT", stops=[intermediate, terminal])
        assert _arrival_at(journey, "NP") == live_estimate

    def test_returns_none_when_no_matching_stop_for_non_terminal(self) -> None:
        """User asked about XYZ which isn't a stop on this journey: return None,
        don't lie with the terminal time."""
        terminal_stop = JourneyStop(
            station_code="HB",
            station_name="Hoboken",
            actual_arrival=HOBOKEN_ARRIVAL_UTC,
        )
        journey = _make_journey(terminal="HB", stops=[terminal_stop])
        assert _arrival_at(journey, "XYZ") is None

    def test_falls_back_to_journey_arrival_when_terminal_has_no_stop_record(
        self,
    ) -> None:
        """Schedule-only journeys may not have JourneyStop rows yet; the
        journey-level arrival is the right fallback for the terminal."""
        scheduled_arrival = datetime(2026, 4, 24, 21, 30, tzinfo=UTC)
        journey = _make_journey(terminal="HB", stops=[])
        journey.scheduled_arrival = scheduled_arrival
        assert _arrival_at(journey, "HB") == scheduled_arrival


class TestDepartureAt:
    def test_prefers_actual_departure_over_updated_and_scheduled(self) -> None:
        actual = datetime(2026, 4, 24, 21, 3, tzinfo=UTC)
        updated = datetime(2026, 4, 24, 21, 5, tzinfo=UTC)
        scheduled = datetime(2026, 4, 24, 21, 0, tzinfo=UTC)
        stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn",
            actual_departure=actual,
            updated_departure=updated,
            scheduled_departure=scheduled,
        )
        journey = _make_journey(stops=[stop])
        assert _departure_at(journey, "NY") == actual

    def test_uses_later_updated_field_for_njt_live_estimate(self) -> None:
        updated_arr = datetime(2026, 4, 24, 21, 3, tzinfo=UTC)  # delayed estimate
        updated_dep = datetime(2026, 4, 24, 21, 0, tzinfo=UTC)  # schedule field
        stop = JourneyStop(
            station_code="NY",
            station_name="New York Penn",
            updated_arrival=updated_arr,
            updated_departure=updated_dep,
            scheduled_departure=updated_dep,
        )
        journey = _make_journey(stops=[stop])
        assert _departure_at(journey, "NY") == updated_arr

    def test_falls_back_to_journey_departure_for_origin_without_stop(self) -> None:
        scheduled_departure = datetime(2026, 4, 24, 20, 30, tzinfo=UTC)
        journey = _make_journey(stops=[])
        journey.scheduled_departure = scheduled_departure
        assert _departure_at(journey, "DV") == scheduled_departure


class TestFormatShareStrings:
    def test_normal_arriving(self) -> None:
        stop = JourneyStop(
            station_code="HB",
            station_name="Hoboken",
            actual_arrival=HOBOKEN_ARRIVAL_UTC,
        )
        journey = _make_journey(data_source="NJT", stops=[stop])
        headline, status = _format_share_strings(journey, None)
        assert headline == "NJT 3957 to Hoboken"
        assert status == "Arriving 5:42 PM"

    def test_cancelled_overrides_arrival(self) -> None:
        stop = JourneyStop(
            station_code="HB",
            station_name="Hoboken",
            actual_arrival=HOBOKEN_ARRIVAL_UTC,
        )
        journey = _make_journey(is_cancelled=True, stops=[stop])
        headline, status = _format_share_strings(journey, None)
        assert headline == "NJT 3957 to Hoboken"
        assert status == "Cancelled"

    def test_scheduled_observation_type(self) -> None:
        stop = JourneyStop(
            station_code="HB",
            station_name="Hoboken",
            scheduled_arrival=HOBOKEN_ARRIVAL_UTC,
        )
        journey = _make_journey(observation_type="SCHEDULED", stops=[stop])
        _, status = _format_share_strings(journey, None)
        assert status == "Scheduled 5:42 PM"

    def test_user_to_station_overrides_terminal(self) -> None:
        # User shared from NY → Newark Penn (NP), train terminates at HB
        np_arrival = datetime(2026, 4, 24, 21, 0, tzinfo=UTC)  # 5:00 PM ET
        stops = [
            JourneyStop(
                station_code="NP", station_name="Newark", actual_arrival=np_arrival
            ),
            JourneyStop(
                station_code="HB",
                station_name="Hoboken",
                actual_arrival=HOBOKEN_ARRIVAL_UTC,
            ),
        ]
        journey = _make_journey(stops=stops)
        headline, status = _format_share_strings(journey, "NP")
        assert "to Newark" in headline
        assert status == "Arriving 5:00 PM"

    def test_no_eta_falls_back_to_generic_status(self) -> None:
        # Stop is at terminal but has no times set (rare edge case)
        stop = JourneyStop(station_code="HB", station_name="Hoboken")
        journey = _make_journey(stops=[stop])
        _, status = _format_share_strings(journey, None)
        assert status == "View train details"


class TestFormatShareCopy:
    def test_title_includes_from_to_time_range_when_available(self) -> None:
        departure = datetime(2026, 4, 24, 21, 3, tzinfo=UTC)  # 5:03 PM ET
        arrival = datetime(2026, 4, 24, 22, 10, tzinfo=UTC)  # 6:10 PM ET
        journey = _make_journey(
            terminal="HL",
            stops=[
                JourneyStop(
                    station_code="NY",
                    station_name="New York Penn",
                    actual_departure=departure,
                ),
                JourneyStop(
                    station_code="HL",
                    station_name="Hamilton",
                    actual_arrival=arrival,
                ),
            ],
        )

        copy = _format_share_copy(journey, "NY", "HL")

        assert copy.headline == "NJT 3957 to Hamilton"
        assert copy.title == "NJT 3957 to Hamilton from 5:03 to 6:10 PM"
        assert copy.status == "Arriving 6:10 PM"

    def test_title_falls_back_to_headline_when_range_is_incomplete(self) -> None:
        journey = _make_journey(
            terminal="HB",
            stops=[
                JourneyStop(
                    station_code="HB",
                    station_name="Hoboken",
                    actual_arrival=HOBOKEN_ARRIVAL_UTC,
                )
            ],
        )

        copy = _format_share_copy(journey, "MISSING", "HB")

        assert copy.title == "NJT 3957 to Hoboken"
        assert copy.status == "Arriving 5:42 PM"

    def test_cancelled_title_omits_time_range(self) -> None:
        journey = _make_journey(
            terminal="HB",
            is_cancelled=True,
            stops=[
                JourneyStop(
                    station_code="DV",
                    station_name="Denville",
                    actual_departure=datetime(2026, 4, 24, 20, 30, tzinfo=UTC),
                ),
                JourneyStop(
                    station_code="HB",
                    station_name="Hoboken",
                    actual_arrival=HOBOKEN_ARRIVAL_UTC,
                ),
            ],
        )

        copy = _format_share_copy(journey, "DV", "HB")

        assert copy.title == "NJT 3957 to Hoboken"
        assert copy.status == "Cancelled"


class TestFormatTimeRange:
    def test_compacts_same_day_same_meridiem(self) -> None:
        start = datetime(2026, 4, 24, 17, 3, tzinfo=UTC)
        end = datetime(2026, 4, 24, 18, 10, tzinfo=UTC)
        assert _format_time_range(start, end) == "5:03 to 6:10 PM"

    def test_keeps_both_meridiems_when_they_differ(self) -> None:
        start = datetime(2026, 4, 24, 11, 45, tzinfo=UTC)
        end = datetime(2026, 4, 24, 12, 15, tzinfo=UTC)
        assert _format_time_range(start, end) == "11:45 AM to 12:15 PM"


# ---- URL builders ----


class TestBuildSpaUrl:
    def test_no_params(self) -> None:
        assert (
            _build_spa_url("3957", None, None, None)
            == "https://trackrat.net/train/3957"
        )

    def test_full_params(self) -> None:
        url = _build_spa_url("3957", date(2026, 4, 24), "NY", "HB")
        assert url == "https://trackrat.net/train/3957?date=2026-04-24&from=NY&to=HB"

    def test_train_id_with_special_chars_is_escaped(self) -> None:
        """A malicious train_id must not be able to inject URL structure."""
        # Path traversal attempt
        url = _build_spa_url("../evil.com", None, None, None)
        assert url == "https://trackrat.net/train/..%2Fevil.com"
        # Query-string injection attempt
        url2 = _build_spa_url("3957?x=evil", date(2026, 4, 24), None, None)
        assert url2 == "https://trackrat.net/train/3957%3Fx%3Devil?date=2026-04-24"

    def test_forwards_data_source(self) -> None:
        url = _build_spa_url(
            "409", date(2026, 4, 24), "TR", "PH", data_source="SEPTA_RR"
        )
        assert (
            url
            == "https://trackrat.net/train/409?date=2026-04-24&from=TR&to=PH&data_source=SEPTA_RR"
        )


class TestBuildImageUrl:
    def test_uses_request_host_and_drops_from_param(self) -> None:
        from unittest.mock import MagicMock

        request = MagicMock()
        request.url.scheme = "https"
        request.url.netloc = "apiv2.trackrat.net"
        request.headers = {}
        url = _build_image_url(request, "3957", date(2026, 4, 24), "NY", "HB")
        assert url == (
            "https://apiv2.trackrat.net/share/train/3957/image?date=2026-04-24&to=HB"
        )

    def test_forwards_data_source(self) -> None:
        from unittest.mock import MagicMock

        request = MagicMock()
        request.url.scheme = "https"
        request.url.netloc = "apiv2.trackrat.net"
        request.headers = {}
        url = _build_image_url(
            request, "409", date(2026, 4, 24), "TR", "PH", data_source="SEPTA_RR"
        )
        assert url == (
            "https://apiv2.trackrat.net/share/train/409/image"
            "?date=2026-04-24&to=PH&data_source=SEPTA_RR"
        )

    def test_honors_x_forwarded_proto_for_https_behind_lb(self) -> None:
        """Behind GCP's LB, request.url.scheme is http; X-Forwarded-Proto must win."""
        from unittest.mock import MagicMock

        request = MagicMock()
        request.url.scheme = "http"  # what the app sees behind TLS-terminating LB
        request.url.netloc = "apiv2.trackrat.net"
        request.headers = {"x-forwarded-proto": "https"}
        url = _build_image_url(request, "3957", None, None, None)
        assert url.startswith("https://apiv2.trackrat.net/")


# ---- Route-level smoke tests (no DB data; mock client returns None) ----


class TestShareRoutes:
    def test_html_returns_fallback_when_train_not_found(
        self, client: TestClient
    ) -> None:
        resp = client.get("/share/train/UNKNOWN")
        assert resp.status_code == 200
        body = resp.text
        assert resp.headers["content-type"].startswith("text/html")
        # OG tags present
        assert '<meta property="og:title" content="TrackRat">' in body
        assert "Real-time train tracking" in body
        # No og:image when train missing
        assert "og:image" not in body
        # Redirect to SPA
        assert (
            'http-equiv="refresh" content="0; url=https://trackrat.net/train/UNKNOWN"'
            in body
        )

    def test_image_returns_404_when_train_not_found(self, client: TestClient) -> None:
        resp = client.get("/share/train/UNKNOWN/image")
        assert resp.status_code == 404

    def test_disabled_explicit_data_source_returns_404(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from trackrat.settings import get_settings

        monkeypatch.setenv("TRACKRAT_DISABLED_DATA_SOURCES", "BART")
        get_settings.cache_clear()
        try:
            html_resp = client.get("/share/train/123?data_source=BART")
            assert html_resp.status_code == 404
            image_resp = client.get("/share/train/123/image?data_source=BART")
            assert image_resp.status_code == 404
        finally:
            get_settings.cache_clear()


class TestAppleAppSiteAssociation:
    """The AASA file enables Universal Links into the iOS app for /share/train/*."""

    def test_returns_json_with_correct_appid_and_path(self, client: TestClient) -> None:
        resp = client.get("/.well-known/apple-app-site-association")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/json"

        data = resp.json()
        details = data["applinks"]["details"]
        assert len(details) == 1
        assert details[0]["appIDs"] == ["D5RZZ55J9R.net.trackrat.TrackRat"]
        components = details[0]["components"]
        assert any(c.get("/") == "/share/train/*" for c in components)


# ---- DB-backed integration tests for the happy path ----


@pytest.mark.asyncio
class TestShareRoutesWithRealJourney:
    async def test_html_includes_rich_og_tags_when_journey_present(
        self, db_session: AsyncSession, e2e_client: TestClient
    ) -> None:
        # Insert a journey
        journey = TrainJourney(
            train_id="3957",
            journey_date=date(2026, 4, 24),
            line_code="MC",
            line_name="Morris & Essex",
            destination="Hoboken",
            origin_station_code="DV",
            terminal_station_code="HB",
            data_source="NJT",
            observation_type="OBSERVED",
            scheduled_departure=datetime(2026, 4, 24, 20, 30, tzinfo=UTC),
            is_cancelled=False,
            has_complete_journey=True,
            stops_count=1,
        )
        db_session.add(journey)
        await db_session.flush()
        db_session.add(
            JourneyStop(
                journey_id=journey.id,
                journey_date=journey.journey_date,
                station_code="HB",
                station_name="Hoboken",
                stop_sequence=0,
                actual_arrival=HOBOKEN_ARRIVAL_UTC,
            )
        )
        await db_session.commit()

        resp = e2e_client.get("/share/train/3957?date=2026-04-24")
        assert resp.status_code == 200
        body = resp.text
        expected_title = "NJT 3957 to Hoboken from 4:30 to 5:42 PM"
        assert f"<title>{expected_title}</title>" in body
        assert f'<meta property="og:title" content="{expected_title}">' in body
        assert '<meta property="og:description" content="Arriving 5:42 PM">' in body
        assert "og:image" in body  # exact URL depends on TestClient host
        assert (
            'http-equiv="refresh" content="0; url=https://trackrat.net/train/3957?date=2026-04-24"'
            in body
        )

    async def test_image_returns_png_when_journey_present(
        self, db_session: AsyncSession, e2e_client: TestClient
    ) -> None:
        journey = TrainJourney(
            train_id="3957",
            journey_date=date(2026, 4, 24),
            line_code="MC",
            line_name="Morris & Essex",
            destination="Hoboken",
            origin_station_code="DV",
            terminal_station_code="HB",
            data_source="NJT",
            observation_type="OBSERVED",
            scheduled_departure=datetime(2026, 4, 24, 20, 30, tzinfo=UTC),
            is_cancelled=False,
            has_complete_journey=True,
            stops_count=1,
        )
        db_session.add(journey)
        await db_session.flush()
        db_session.add(
            JourneyStop(
                journey_id=journey.id,
                journey_date=journey.journey_date,
                station_code="HB",
                station_name="Hoboken",
                stop_sequence=0,
                actual_arrival=HOBOKEN_ARRIVAL_UTC,
            )
        )
        await db_session.commit()

        resp = e2e_client.get("/share/train/3957/image?date=2026-04-24")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/png"
        assert resp.content.startswith(b"\x89PNG\r\n\x1a\n")
        assert "max-age=" in resp.headers.get("cache-control", "")

    async def test_data_source_disambiguates_colliding_train_ids(
        self, db_session: AsyncSession, e2e_client: TestClient
    ) -> None:
        """NJT and SEPTA_RR sharing train_id 409 are disambiguated by ?data_source=."""
        journey_date = date(2026, 4, 24)
        njt = TrainJourney(
            train_id="409",
            journey_date=journey_date,
            line_code="NE",
            line_name="Northeast Corridor",
            destination="New York Penn",
            origin_station_code="TR",
            terminal_station_code="NY",
            data_source="NJT",
            observation_type="OBSERVED",
            scheduled_departure=datetime(2026, 4, 24, 20, 0, tzinfo=UTC),
            last_updated_at=datetime(2026, 4, 24, 20, 5, tzinfo=UTC),
            is_cancelled=False,
            has_complete_journey=True,
            stops_count=1,
        )
        septa = TrainJourney(
            train_id="409",
            journey_date=journey_date,
            line_code="TRE",
            line_name="Trenton Line",
            destination="Philadelphia",
            origin_station_code="TR",
            terminal_station_code="PH",
            data_source="SEPTA_RR",
            observation_type="OBSERVED",
            scheduled_departure=datetime(2026, 4, 24, 20, 10, tzinfo=UTC),
            last_updated_at=datetime(2026, 4, 24, 20, 1, tzinfo=UTC),
            is_cancelled=False,
            has_complete_journey=True,
            stops_count=1,
        )
        db_session.add_all([njt, septa])
        await db_session.flush()
        db_session.add_all(
            [
                JourneyStop(
                    journey_id=njt.id,
                    journey_date=journey_date,
                    station_code="NY",
                    station_name="New York Penn",
                    stop_sequence=1,
                    actual_arrival=datetime(2026, 4, 24, 21, 15, tzinfo=UTC),
                ),
                JourneyStop(
                    journey_id=septa.id,
                    journey_date=journey_date,
                    station_code="PH",
                    station_name="30th Street Station",
                    stop_sequence=1,
                    actual_arrival=datetime(2026, 4, 24, 21, 0, tzinfo=UTC),
                ),
            ]
        )
        await db_session.commit()

        # Without data_source, NJT has the newer last_updated_at; with
        # data_source=SEPTA_RR, SEPTA_RR must be served and forwarded.
        resp = e2e_client.get("/share/train/409?date=2026-04-24&data_source=SEPTA_RR")
        assert resp.status_code == 200
        body = resp.text
        assert "SEPTA_RR 409" in body
        assert "NJT 409" not in body
        assert (
            'http-equiv="refresh" content="0; url=https://trackrat.net/train/409?date=2026-04-24&amp;data_source=SEPTA_RR"'
            in body
        )
        assert "/share/train/409/image?date=2026-04-24&amp;data_source=SEPTA_RR" in body

        img_resp = e2e_client.get(
            "/share/train/409/image?date=2026-04-24&data_source=SEPTA_RR"
        )
        assert img_resp.status_code == 200
        assert img_resp.content.startswith(b"\x89PNG\r\n\x1a\n")

    async def test_resolved_disabled_source_returns_404(
        self,
        db_session: AsyncSession,
        e2e_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Even without ?data_source=, a residual disabled-source row returns 404."""
        from trackrat.settings import get_settings

        journey_date = date(2026, 4, 24)
        bart = TrainJourney(
            train_id="BART999",
            journey_date=journey_date,
            line_code="YELLOW",
            line_name="Yellow Line",
            destination="Antioch",
            origin_station_code="SFO",
            terminal_station_code="ANTC",
            data_source="BART",
            observation_type="OBSERVED",
            scheduled_departure=datetime(2026, 4, 24, 20, 0, tzinfo=UTC),
            is_cancelled=False,
            has_complete_journey=True,
            stops_count=0,
        )
        db_session.add(bart)
        await db_session.commit()

        monkeypatch.setenv("TRACKRAT_DISABLED_DATA_SOURCES", "BART")
        get_settings.cache_clear()
        try:
            assert (
                e2e_client.get("/share/train/BART999?date=2026-04-24").status_code
                == 404
            )
            assert (
                e2e_client.get("/share/train/BART999/image?date=2026-04-24").status_code
                == 404
            )
        finally:
            get_settings.cache_clear()
