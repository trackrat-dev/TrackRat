# SEPTA Regional Rail GTFS-RT + static sample (issue #2001)

Real SEPTA data for `tests/integration/test_septa_rr_late_train_completion.py`.

- `rtTripUpdates_20261129T010410Z.pb`, `rtTripUpdates_20261129T010841Z.pb` —
  raw responses from `SEPTA_RR_GTFS_RT_FEED_URL`, captured 4.5 minutes apart on
  Sat 2026-11-28 (feed headers 20:03:53 and 20:08:23 ET), unmodified. Train 8352
  was running ~106–110 min late (SEPTA TrainView: between Fern Rock and Noble).
- `google_rail_trimmed.zip` — SEPTA's published `google_rail.zip`, reduced to
  the rows for trips `WTR8352_20261018_SID189800` and
  `MED3554_20261018_SID189800`: their `trips`, `stop_times`, `stops`, `routes`,
  `calendar` and `calendar_dates` rows, plus `agency.txt`, all copied verbatim.

To re-capture, fetch the feed with
`curl -s https://www3.septa.org/gtfsrt/septarail-pa-us/Trip/rtTripUpdates.pb`
and the bundle from `https://www3.septa.org/developer/google_rail.zip`, then keep
only the rows whose `trip_id` (and the `stop_id`, `route_id` and `service_id`
those trips reference) belong to the trips under test. A new capture needs the
test's expected times updated: it derives "now" from each feed's own header.
