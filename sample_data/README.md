# Sample data (fake feed)

Made by scripts/make_fake_feed.py. One JSON record per line. Times are UTC. Distances are metres.

## drone_updates.jsonl (Contract 3)
drone_id, health (fine, suspect, lost), battery_percent, lat, lon, alt_m, time_utc

## evidence_records.jsonl (Contract 4)
type (waypoint_reached, position, footage), drone_id, time_utc, lat, lon
Optional: waypoint, file, duration_s, source (live, flight_log, video_file)

## What the scenario tests
- Drone 2 goes quiet after 30 s (suspect, then lost) but keeps flying: its later positions arrive only as flight_log evidence.
- Drone 2's video lasts 45 s instead of 60 s, so some of its stretches have no footage.
