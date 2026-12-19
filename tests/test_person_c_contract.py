import json
import re
import sys

import pytest

from app.drone.integration_contract import (
    build_readonly_telemetry_snapshot,
    closed_flight_window_to_jsonl,
    format_closed_flight_window_record,
    normalize_position_record,
    route_relay_and_stage6d_evidence,
    to_p12_utc,
)

P12_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def test_position_normalization_uses_current_brain_contract():
    norm = normalize_position_record({
        "type": "position",
        "source": "flight_log",
        "drone_id": 1,
        "time_utc": "2026-12-16T10:15:30.123Z",
        "lat": 19.2183,
        "lon": 72.9781,
        "alt_m": 45.2,
    })

    assert norm == {
        "type": "position",
        "source": "flight_log",
        "drone_id": 1,
        "time_utc": "2026-12-16T10:15:30.123Z",
        "lat": 19.2183,
        "lon": 72.9781,
    }
    assert "alt_m" not in norm
    assert P12_RE.fullmatch(norm["time_utc"])


def test_position_normalization_rejects_timestamp_without_milliseconds():
    with pytest.raises(ValueError):
        normalize_position_record({
            "type": "position",
            "source": "flight_log",
            "drone_id": 1,
            "time_utc": "2026-12-16T10:15:30Z",
            "lat": 19.2183,
            "lon": 72.9781,
        })


def test_readonly_telemetry_preserves_nulls_and_separate_timestamps():
    snap = build_readonly_telemetry_snapshot(
        drone_id=2,
        health="suspect",
        last_heartbeat_utc="2026-12-16T10:16:05.250Z",
        last_gps_utc=None,
        battery_percent=None,
        lat=None,
        lon=None,
        alt_m=None,
    )

    assert snap["drone_id"] == 2
    assert snap["health"] == "suspect"
    assert snap["battery_percent"] is None
    assert snap["lat"] is None
    assert snap["lon"] is None
    assert snap["alt_m"] is None
    assert snap["last_heartbeat_utc"] == "2026-12-16T10:16:05.250Z"
    assert snap["last_gps_utc"] is None
    assert P12_RE.fullmatch(snap["last_heartbeat_utc"])


def test_closed_flight_window_jsonl_uses_current_field_names():
    record = format_closed_flight_window_record(
        drone_id=1,
        source="flight_log",
        started_utc="2026-12-16T10:00:00.000Z",
        ended_utc="2026-12-16T10:10:00.500Z",
        include_trip=True,
        trip=1,
    )

    parsed = json.loads(closed_flight_window_to_jsonl(record))

    assert parsed["drone_id"] == 1
    assert parsed["source"] == "flight_log"
    assert parsed["started_utc"] == "2026-12-16T10:00:00.000Z"
    assert parsed["ended_utc"] == "2026-12-16T10:10:00.500Z"
    assert parsed["trip"] == 1
    assert P12_RE.fullmatch(parsed["started_utc"])
    assert P12_RE.fullmatch(parsed["ended_utc"])
    assert "mission_id" not in parsed
    assert "window_start_utc" not in parsed
    assert "window_end_utc" not in parsed


def test_dead_zone_filtering_preserves_and_normalizes_stage6d_evidence():
    batch = route_relay_and_stage6d_evidence(
        telemetry_items=[
            {"drone_id": 1, "lat": 19.1000, "lon": 72.8500},
            {"drone_id": 1, "lat": 19.3000, "lon": 72.9000},
        ],
        raw_evidence_items=[
            {
                "type": "waypoint_reached",
                "drone_id": 1,
                "time_utc": "2026-12-16T10:05:00.000Z",
                "wp": 3,
            },
            {
                "type": "position",
                "source": "flight_log",
                "drone_id": 1,
                "time_utc": "2026-12-16T10:05:01.000Z",
                "lat": 19.1000,
                "lon": 72.8500,
                "alt_m": 30,
            },
        ],
        in_dead_zone_fn=lambda lat, lon: (
            lat is not None and lon is not None and lat < 19.2
        ),
    )

    assert len(batch.relay_telemetry) == 1
    assert batch.relay_telemetry[0]["lat"] == 19.3000

    assert len(batch.stage6d_evidence) == 2
    assert batch.stage6d_evidence[0]["type"] == "waypoint_reached"
    assert batch.stage6d_evidence[1]["type"] == "position"
    assert batch.stage6d_evidence[1]["source"] == "flight_log"
    assert "alt_m" not in batch.stage6d_evidence[1]
    assert P12_RE.fullmatch(batch.stage6d_evidence[0]["time_utc"])
    assert P12_RE.fullmatch(batch.stage6d_evidence[1]["time_utc"])


def test_to_p12_utc_requires_explicit_milliseconds():
    assert to_p12_utc(
        "2026-12-16T10:05:00.123Z"
    ) == "2026-12-16T10:05:00.123Z"

    with pytest.raises(ValueError):
        to_p12_utc("2026-12-16T10:05:00Z")


def main():
    print(f"Python runtime: {sys.version.split()[0]}")
    print("Person C integration contract checks are defined as pytest tests.")


if __name__ == "__main__":
    main()
