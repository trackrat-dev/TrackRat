"""Train crowding: one scale for every source, plus the rider-facing cue.

Collectors map their source's ratings onto LEVELS and store:

- ``TrainJourney.car_count``: cars in the train (actual when known, else planned).
- ``TrainJourney.crowding``: the latest live reading, a dict with
  ``observed_at`` (ISO timestamp), ``level`` and ``quieter_section``.
- ``JourneyStop.crowding_forecast``: the agency's forecast for the train at that stop.
- ``JourneyStop.crowding_observed``: the train's level just after it left that
  stop. Nothing reads it yet: it is the history a later "usually busy" cue needs.

Sources: TrainTime (Metro-North and LIRR, ``collectors/traintime.py``) and the
train-level load in NJT's ``CAPACITY`` field (``collectors/njt/capacity.py``).
"""

from datetime import datetime, timedelta
from statistics import mean
from typing import TYPE_CHECKING, Any

from trackrat.models.api import Crowding
from trackrat.utils.train import stop_sequence_sort_key

if TYPE_CHECKING:
    from trackrat.models.database import JourneyStop, TrainJourney

# Ordered emptiest to fullest, after GTFS-RT's OccupancyStatus.
LEVELS = ("EMPTY", "MANY_SEATS", "FEW_SEATS", "STANDING", "FULL")
SECTIONS = ("front", "middle", "rear")

# An older live reading no longer describes the train well enough to show.
LIVE_MAX_AGE = timedelta(minutes=10)

_PHRASES = {
    "EMPTY": "Plenty of seats",
    "MANY_SEATS": "Plenty of seats",
    "FEW_SEATS": "Few seats left",
    "STANDING": "Standing room only",
    "FULL": "Packed",
}
_SECTION_WORDS = {"front": "front", "middle": "middle", "rear": "back"}


def quieter_section(car_levels: list[str]) -> str | None:
    """Name the clearly quietest third of the train, front car first.

    Each third's level is the mean of its cars' levels. A section is named only
    when it is at least one full level quieter than the busiest third and no
    other third ties it: sending a rider to the wrong end is worse than saying
    nothing.
    """
    count = len(car_levels)
    if count < len(SECTIONS):
        return None
    thirds: list[list[int]] = [[] for _ in SECTIONS]
    for position, level in enumerate(car_levels):
        thirds[int((position + 0.5) * len(SECTIONS) / count)].append(
            LEVELS.index(level)
        )
    means = [mean(third) for third in thirds]
    quietest = min(means)
    if max(means) - quietest < 1 or means.count(quietest) > 1:
        return None
    return SECTIONS[means.index(quietest)]


def live_reading(
    level: str, observed_at: datetime, car_levels: list[str] | None
) -> dict[str, Any]:
    """Build the value stored in ``TrainJourney.crowding``."""
    return {
        "observed_at": observed_at.isoformat(),
        "level": level,
        "quieter_section": quieter_section(car_levels) if car_levels else None,
    }


def is_newer_reading(stored: dict[str, Any] | None, observed_at: datetime) -> bool:
    """True if a reading taken at ``observed_at`` is newer than ``stored``.

    Sources repeat a reading until the train reports again, so an equal or
    older one changes nothing.
    """
    return not stored or datetime.fromisoformat(stored["observed_at"]) < observed_at


def record_departure_crowding(
    stops: list["JourneyStop"], level: str, observed_at: datetime
) -> None:
    """Store ``level`` on the stop the train had most recently left.

    Only the first reading after a departure is kept, and only while the train
    is still short of the next stop, so it reflects everyone who boarded there.
    """
    ordered = sorted(stops, key=stop_sequence_sort_key)
    for index in range(len(ordered) - 2, -1, -1):
        stop, next_stop = ordered[index], ordered[index + 1]
        if stop.actual_departure is None or stop.actual_departure > observed_at:
            continue
        reached_next = (
            next_stop.actual_arrival is not None
            and next_stop.actual_arrival <= observed_at
        )
        if not reached_next and stop.crowding_observed is None:
            stop.crowding_observed = level
        return


def crowding_cue(
    journey: "TrainJourney", stop: "JourneyStop | None", now: datetime
) -> Crowding | None:
    """Pick what to tell a rider: a fresh live reading, else the forecast for
    their stop, else nothing."""
    if journey.is_cancelled or journey.is_completed:
        return None
    live = journey.crowding
    if live:
        observed_at = datetime.fromisoformat(live["observed_at"])
        if now - observed_at <= LIVE_MAX_AGE:
            return Crowding(
                level=live["level"],
                quieter_section=live["quieter_section"],
                source="live",
                observed_at=observed_at,
                summary=_summary(live["level"], live["quieter_section"]),
            )
    if stop is not None and stop.crowding_forecast:
        return Crowding(
            level=stop.crowding_forecast,
            quieter_section=None,
            source="forecast",
            observed_at=None,
            summary=f"Expected: {_summary(stop.crowding_forecast, None).lower()}",
        )
    return None


def _summary(level: str, section: str | None) -> str:
    phrase = _PHRASES[level]
    if section:
        return f"{phrase} · more room in the {_SECTION_WORDS[section]}"
    return phrase
