"""
Unit tests for Live Activity content-state station equivalence (issue #2181).

Riders pick Newark Penn as ``NP`` (and Hoboken as ``HB``), and that code is
stored unchanged as the token's origin/destination. The PATH collector files
the same physical stops as ``PNK`` / ``PHO``. ``_calculate_live_activity_content_state``
matched the token codes with ``==``, so for a PATH ride from Newark Penn it
never found the origin stop: ``hasTrainDeparted`` stayed False and
``scheduledDepartureTime`` stayed None on every push, and the lock screen kept
reverting to "Preparing to depart" while the iOS foreground refresh (which
matches by equivalence) kept flipping it back to "en route".
"""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from trackrat.models.database import JourneyStop, LiveActivityToken, TrainJourney
from trackrat.services.scheduler import SchedulerService
from trackrat.settings import Settings
from trackrat.utils.time import now_et

# NWK-WTC stop order as stored by the PATH collector.
PATH_NWK_WTC = [
    ("PNK", "Newark"),
    ("PHR", "Harrison"),
    ("PJS", "Journal Square"),
    ("PGR", "Grove Street"),
    ("PEX", "Exchange Place"),
    ("PWC", "World Trade Center"),
]


@pytest.fixture
def scheduler_service():
    settings = Settings(
        njt_api_token="test_token",
        environment="testing",
    )
    with patch("trackrat.services.scheduler.NJTransitClient"):
        return SchedulerService(settings=settings, apns_service=AsyncMock())


def _path_journey(origin_departure, departed_codes):
    """PATH NWK-WTC journey with stops 4 minutes apart from ``origin_departure``."""
    journey = TrainJourney(
        train_id="PATH_PNK_worldtrad_1797442800",
        journey_date=origin_departure.date(),
        line_code="NWK-WTC",
        line_name="Newark - World Trade Center",
        destination="World Trade Center",
        origin_station_code="PNK",
        terminal_station_code="PWC",
        data_source="PATH",
        observation_type="OBSERVED",
        scheduled_departure=origin_departure,
        has_complete_journey=True,
        is_cancelled=False,
        is_completed=False,
    )
    journey.stops = [
        JourneyStop(
            station_code=code,
            station_name=name,
            stop_sequence=i,
            scheduled_arrival=origin_departure + timedelta(minutes=4 * i),
            scheduled_departure=origin_departure + timedelta(minutes=4 * i),
            has_departed_station=code in departed_codes,
        )
        for i, (code, name) in enumerate(PATH_NWK_WTC)
    ]
    return journey


def _token(origin_code, destination_code):
    return LiveActivityToken(
        push_token="test-push-token",
        activity_id="test-activity",
        train_number="PATH_PNK_worldtrad_1797442800",
        origin_code=origin_code,
        destination_code=destination_code,
        is_active=True,
    )


class TestLiveActivityStationEquivalence:
    def test_np_origin_finds_pnk_stop_after_departure(self, scheduler_service):
        """The reported case: the rider's NP origin must resolve to the PATH
        collector's PNK stop, so a train that left Newark 8 minutes ago is
        pushed as departed/en route, not "Preparing to depart"."""
        origin_departure = (now_et() - timedelta(minutes=8)).replace(microsecond=0)
        journey = _path_journey(origin_departure, departed_codes={"PNK", "PHR"})

        state = scheduler_service._calculate_live_activity_content_state(
            journey, _token("NP", "PWC"), None
        )
        print(f"content state for NP->PWC after departure: {state}")

        assert (
            state["hasTrainDeparted"] is True
        ), "PNK has departed; the NP token must find it via station equivalence"
        assert state["status"] == "EN ROUTE"
        assert state["scheduledDepartureTime"] == origin_departure.isoformat()
        assert (
            state["scheduledArrivalTime"]
            == (origin_departure + timedelta(minutes=20)).isoformat()
        )
        assert state["currentStopName"] == "Harrison"
        assert state["nextStopCode"] == "PJS"
        # Progress is computed over the rider's segment (2 of 6 departed), not
        # the origin_destination_not_found fallback.
        assert state["journeyProgress"] == pytest.approx(2 / 6)
        # The token's own codes are echoed back unchanged for the client.
        assert state["originStationCode"] == "NP"

    def test_np_origin_before_departure_has_departure_time(self, scheduler_service):
        """Before departure the widget needs scheduledDepartureTime for its
        countdown; a None here is what rendered "Preparing to depart"."""
        origin_departure = (now_et() + timedelta(minutes=6)).replace(microsecond=0)
        journey = _path_journey(origin_departure, departed_codes=set())

        state = scheduler_service._calculate_live_activity_content_state(
            journey, _token("NP", "PWC"), None
        )
        print(f"content state for NP->PWC before departure: {state}")

        assert state["hasTrainDeparted"] is False
        assert state["scheduledDepartureTime"] == origin_departure.isoformat()
        assert (
            state["nextStopCode"] == "PNK"
        ), "Before departure the next stop is the rider's origin (stored as PNK)"

    def test_hb_destination_finds_pho_stop(self, scheduler_service):
        """Destination matching uses equivalence too: a WTC->Hoboken ride whose
        token says HB must get its arrival time from the PHO stop."""
        origin_departure = (now_et() - timedelta(minutes=3)).replace(microsecond=0)
        journey = TrainJourney(
            train_id="PATH_PWC_hoboken_1797442800",
            journey_date=origin_departure.date(),
            line_code="HOB-WTC",
            line_name="Hoboken - World Trade Center",
            destination="Hoboken",
            origin_station_code="PWC",
            terminal_station_code="PHO",
            data_source="PATH",
            observation_type="OBSERVED",
            scheduled_departure=origin_departure,
            has_complete_journey=True,
            is_cancelled=False,
            is_completed=False,
        )
        journey.stops = [
            JourneyStop(
                station_code="PWC",
                station_name="World Trade Center",
                stop_sequence=0,
                scheduled_departure=origin_departure,
                has_departed_station=True,
            ),
            JourneyStop(
                station_code="PEX",
                station_name="Exchange Place",
                stop_sequence=1,
                scheduled_arrival=origin_departure + timedelta(minutes=4),
                scheduled_departure=origin_departure + timedelta(minutes=4),
                has_departed_station=False,
            ),
            JourneyStop(
                station_code="PHO",
                station_name="Hoboken",
                stop_sequence=2,
                scheduled_arrival=origin_departure + timedelta(minutes=10),
                has_departed_station=False,
            ),
        ]

        state = scheduler_service._calculate_live_activity_content_state(
            journey, _token("PWC", "HB"), None
        )
        print(f"content state for PWC->HB: {state}")

        assert state["hasTrainDeparted"] is True
        assert (
            state["scheduledArrivalTime"]
            == (origin_departure + timedelta(minutes=10)).isoformat()
        )
        assert state["nextStopCode"] == "PEX"
        assert state["journeyProgress"] == pytest.approx(1 / 3)

    def test_unrelated_origin_still_not_matched(self, scheduler_service):
        """Equivalence must not over-match: an origin with no equivalent stop
        on the journey still falls back (no departure time, not departed)."""
        origin_departure = (now_et() - timedelta(minutes=8)).replace(microsecond=0)
        journey = _path_journey(origin_departure, departed_codes={"PNK", "PHR"})

        state = scheduler_service._calculate_live_activity_content_state(
            journey, _token("TR", "PWC"), None
        )
        print(f"content state for unrelated TR origin: {state}")

        assert state["hasTrainDeparted"] is False
        assert state["scheduledDepartureTime"] is None
