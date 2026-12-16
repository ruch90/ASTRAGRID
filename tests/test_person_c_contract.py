from datetime import datetime, timezone
import json
import re
import sys

from app.drone.flight_log import gps_row_to_record
from app.drone.integration_contract import (
    TimestampContractError,
    build_readonly_telemetry_snapshot,
    closed_flight_window_to_jsonl,
    format_closed_flight_window_record,
    gps_week_ms_to_utc_info,
    interpolate_time_us_from_anchor,
    normalize_position_record,
    route_relay_and_stage6d_evidence,
    to_p12_utc,
)

P12_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def _assert_raises(exc_type, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type:
        return
    except Exception as exc:
        raise AssertionError(f"Expected {exc_type}, got {type(exc)}: {exc}") from exc
    raise AssertionError(f"Expected {exc_type}, but no exception was raised")


def main() -> None:
    print(f"Python version: {sys.version.split()[0]}")

    # 1. Naive timestamps rejected (never assumed UTC)
    _assert_raises(TimestampContractError, to_p12_utc, datetime(2026, 12, 16, 10, 15, 30, 123000))
    _assert_raises(TimestampContractError, to_p12_utc, "2026-12-16T10:15:30.123")
    # Whole-second timestamps rejected when require_ms=True (no fabricated .000)
    _assert_raises(TimestampContractError, to_p12_utc, "2026-12-16T10:15:30Z", require_ms=True)
    # Aware timestamp with offset converted to UTC P12
    assert to_p12_utc("2026-12-16T15:42:30.456+05:30") == "2026-12-16T10:12:30.456Z"

    # 2. Leap seconds & GPS week rollover
    # 2016-06-01 -> 17s leap offset; 2026-12-16 -> 18s leap offset
    ref_2016 = datetime(2016, 6, 1, tzinfo=timezone.utc)
    # GPS week since 1980-01-06 to 2016-06-01 is ~1899 weeks; wrapped 10-bit week = 1899 % 1024 = 875
    conv_2016 = gps_week_ms_to_utc_info(875, 1000.0, reference_utc=ref_2016)
    assert conv_2016.provenance["leap_seconds_applied"] == 17
    assert conv_2016.provenance["rollovers_added"] == 1
    assert P12_RE.match(conv_2016.p12_utc)

    ref_2026 = datetime(2026, 12, 16, tzinfo=timezone.utc)
    # Wrapped 10-bit week for late 2026 (~2449 % 1024 = 401), 2 rollovers added
    conv_2026 = gps_week_ms_to_utc_info(401, 2500.0, reference_utc=ref_2026)
    assert conv_2026.provenance["leap_seconds_applied"] == 18
    assert conv_2026.provenance["rollovers_added"] == 2
    assert P12_RE.match(conv_2026.p12_utc)

    # 3. TimeUS interpolation including before first GPS anchor
    _, pre_p12, pre_prov = interpolate_time_us_from_anchor(
        anchor_gps_utc=conv_2026.utc_dt,
        anchor_time_us=2_000_000,
        target_time_us=1_500_000,  # 500ms before anchor
        base_provenance=conv_2026.provenance,
    )
    assert pre_prov["delta_us"] == -500_000
    assert P12_RE.match(pre_p12)

    # 4. Strict drone_id (1..255, no bool or str) & Brain position shape ('type': 'position', no alt_m)
    _assert_raises(ValueError, normalize_position_record, {
        "type": "position", "source": "flight_log", "drone_id": True,
        "time_utc": "2026-12-16T10:15:30.123Z", "lat": 19.2, "lon": 72.9,
    })
    _assert_raises(ValueError, normalize_position_record, {
        "type": "position", "source": "flight_log", "drone_id": "1",
        "time_utc": "2026-12-16T10:15:30.123Z", "lat": 19.2, "lon": 72.9,
    })
    _assert_raises(ValueError, normalize_position_record, {
        "type": "position", "source": "flight_log", "drone_id": 0,
        "time_utc": "2026-12-16T10:15:30.123Z", "lat": 19.2, "lon": 72.9,
    })

    rec = gps_row_to_record(
        drone_id=3,
        log_name="flight_01.BIN",
        status=3,
        week=401,
        time_ms=12345.0,
        lat=19.2183,
        lon=72.9781,
        alt_m=42.5,
        source="flight_log",
        reference_utc=ref_2026,
    )
    assert rec is not None
    assert rec["type"] == "position"
    assert rec["drone_id"] == 3
    assert "alt_m" not in rec
    assert P12_RE.match(rec["time_utc"])

    # 5. Nullable read-only telemetry with separate heartbeat & GPS timestamps
    snap = build_readonly_telemetry_snapshot(
        drone_id=3,
        health="suspect",
        last_heartbeat_utc="2026-12-16T10:16:05.250Z",
        last_gps_utc=None,
        battery_percent=None,
        lat=None,
        lon=None,
        alt_m=None,
    )
    assert snap["last_heartbeat_utc"] == "2026-12-16T10:16:05.250Z"
    assert snap["last_gps_utc"] is None
    assert snap["battery_percent"] is None
    assert snap["lat"] is None

    # 6. Closed flight window record (started_utc / ended_utc, trip omitted by default)
    win = format_closed_flight_window_record(
        drone_id=3,
        source="flight_log",
        started_utc="2026-12-16T10:00:00.000Z",
        ended_utc="2026-12-16T10:10:00.500Z",
    )
    assert set(win.keys()) == {"drone_id", "started_utc", "ended_utc", "source"}
    assert "trip" not in win
    assert json.loads(closed_flight_window_to_jsonl(win)) == win

    # 7. Dead-zone filter keeps Stage 6d raw evidence
    batch = route_relay_and_stage6d_evidence(
        telemetry_items=[
            {"drone_id": 3, "lat": 19.1, "lon": 72.8},
            {"drone_id": 3, "lat": 19.3, "lon": 72.9},
        ],
        raw_evidence_items=[
            {"type": "waypoint_reached", "drone_id": 3, "time_utc": "2026-12-16T10:05:00.000Z", "waypoint": 2},
            {"type": "position", "source": "flight_log", "drone_id": 3, "time_utc": "2026-12-16T10:05:01.250Z", "lat": 19.1, "lon": 72.8, "alt_m": 25},
        ],
        in_dead_zone_fn=lambda lat, lon: lat is not None and lat < 19.2,
    )
    assert len(batch.relay_telemetry) == 1
    assert len(batch.stage6d_evidence) == 2
    assert "alt_m" not in batch.stage6d_evidence[1]

    print("ALL PERSON C CONTRACT CHECKS PASSED")


if __name__ == "__main__":
    main()
