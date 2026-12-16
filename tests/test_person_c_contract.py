import json
import re
import sys

from app.drone.integration_contract import (
    build_telemetry_snapshot,
    format_closed_flight_window_jsonl,
    normalize_flight_log_position,
    route_relay_and_stage6d_evidence,
    to_p12_utc,
)

P12_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def main() -> None:
    print(f"Python runtime: {sys.version.split()[0]}")

    norm = normalize_flight_log_position({
        "kind": "position_track",
        "drone_id": 1,
        "timestamp": "2026-12-16T10:15:30Z",
        "lat": 19.2183,
        "lon": 72.9781,
        "alt_m": 45.2,
    })
    assert norm == {
        "kind": "position",
        "drone_id": 1,
        "time_utc": "2026-12-16T10:15:30.000Z",
        "lat": 19.2183,
        "lon": 72.9781,
    }
    assert "alt_m" not in norm
    assert P12_RE.match(norm["time_utc"])
    print("[PASS] 1. Flight-log position normalization & P12 UTC")

    snap = build_telemetry_snapshot(
        drone_id=2,
        heartbeat_time="2026-12-16T10:16:05.250Z",
        last_gps_time="2026-12-16T10:14:00.100Z",
        battery_pct=None,
        lat=None,
        lon=None,
        alt_m=None,
        gps_fix=None,
    )
    assert snap["battery_pct"] is None
    assert snap["lat"] is None
    assert snap["lon"] is None
    assert snap["alt_m"] is None
    assert snap["last_heartbeat_utc"] == "2026-12-16T10:16:05.250Z"
    assert snap["last_gps_utc"] is None
    print("[PASS] 2. Nullable telemetry fields preserved (no zero coercion)")
    print("[PASS] 3. Separate heartbeat and last-valid-GPS timestamps")

    line = format_closed_flight_window_jsonl(
        drone_id=1,
        source="flight_log",
        window_start="2026-12-16T10:00:00Z",
        window_end="2026-12-16T10:10:00.500Z",
        trip="TRIP-01",
    )
    parsed = json.loads(line)
    assert parsed["drone_id"] == 1
    assert parsed["source"] == "flight_log"
    assert P12_RE.match(parsed["window_start_utc"])
    assert P12_RE.match(parsed["window_end_utc"])
    assert "mission_id" not in parsed
    print("[PASS] 4. Closed flight-window JSONL format")

    batch = route_relay_and_stage6d_evidence(
        telemetry_items=[
            {"drone_id": 1, "lat": 19.1000, "lon": 72.8500},
            {"drone_id": 1, "lat": 19.3000, "lon": 72.9000},
        ],
        raw_evidence_items=[
            {"kind": "waypoint_reached", "drone_id": 1, "time_utc": "2026-12-16T10:05:00Z", "wp": 3},
            {"kind": "position", "drone_id": 1, "time_utc": "2026-12-16T10:05:01Z", "lat": 19.1000, "lon": 72.8500, "alt_m": 30},
        ],
        in_dead_zone_fn=lambda lat, lon: lat is not None and lon is not None and lat < 19.2,
    )
    assert len(batch.relay_telemetry) == 1
    assert len(batch.stage6d_evidence) == 2
    assert batch.stage6d_evidence[0]["kind"] == "waypoint_reached"
    assert batch.stage6d_evidence[1]["kind"] == "position"
    assert "alt_m" not in batch.stage6d_evidence[1]
    assert to_p12_utc("2026-12-16T10:05:00Z") == "2026-12-16T10:05:00.000Z"
    print("[PASS] 5. Dead-zone filtering preserves raw Stage 6d evidence")


if __name__ == "__main__":
    main()
