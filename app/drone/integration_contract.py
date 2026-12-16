from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any, Callable


def to_p12_utc(value: datetime | str | float | int | None) -> str | None:
    """Format timestamp as strict P12 UTC: YYYY-MM-DDTHH:MM:SS.sssZ."""
    if value is None:
        return None

    if isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    elif isinstance(value, datetime):
        dt = value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    else:
        raise TypeError(f"Unsupported timestamp type: {type(value).__name__}")

    ms = dt.microsecond // 1000
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}.{ms:03d}Z"


def validate_drone_id(drone_id: int) -> int:
    """P16 contract: drone_id must be an integer in 1..255."""
    if isinstance(drone_id, bool) or not isinstance(drone_id, int) or not (1 <= drone_id <= 255):
        raise ValueError(f"Invalid drone_id={drone_id!r}; expected integer in 1..255")
    return drone_id


def normalize_flight_log_position(record: dict[str, Any]) -> dict[str, Any]:
    """
    Convert flight-log position / position_track record into Brain-accepted
    'position' format with P12 UTC timestamp and no unaccepted extra fields (e.g. alt_m).
    """
    drone_id = validate_drone_id(int(record["drone_id"]))
    raw_time = record.get("time_utc") or record.get("timestamp_utc") or record.get("timestamp")
    time_utc = to_p12_utc(raw_time)
    if time_utc is None:
        raise ValueError("Missing or invalid timestamp for position evidence")

    lat = record.get("lat")
    lon = record.get("lon")
    if lat is None or lon is None:
        raise ValueError("Position evidence requires non-null lat and lon")

    return {
        "kind": "position",
        "drone_id": drone_id,
        "time_utc": time_utc,
        "lat": float(lat),
        "lon": float(lon),
    }


def build_telemetry_snapshot(
    *,
    drone_id: int,
    heartbeat_time: datetime | str | float | int | None,
    last_gps_time: datetime | str | float | int | None,
    battery_pct: float | int | None = None,
    lat: float | None = None,
    lon: float | None = None,
    alt_m: float | None = None,
    gps_fix: int | None = None,
) -> dict[str, Any]:
    """
    Preserve null/None for missing values without substituting zero.
    Keep heartbeat timestamp separate from last valid GPS timestamp.
    """
    has_valid_gps = lat is not None and lon is not None
    return {
        "drone_id": validate_drone_id(drone_id),
        "last_heartbeat_utc": to_p12_utc(heartbeat_time),
        "last_gps_utc": to_p12_utc(last_gps_time) if has_valid_gps else None,
        "battery_pct": float(battery_pct) if battery_pct is not None else None,
        "lat": float(lat) if lat is not None else None,
        "lon": float(lon) if lon is not None else None,
        "alt_m": float(alt_m) if alt_m is not None else None,
        "gps_fix": int(gps_fix) if gps_fix is not None else None,
    }


def format_closed_flight_window_jsonl(
    *,
    drone_id: int,
    source: str,
    window_start: datetime | str | float | int,
    window_end: datetime | str | float | int,
    trip: str | None = None,
) -> str:
    """Serialize a closed flight window as one JSONL line (no mission_id invented by A)."""
    if source not in ("live", "flight_log"):
        raise ValueError(f"Invalid window source={source!r}; expected 'live' or 'flight_log'")

    start_utc = to_p12_utc(window_start)
    end_utc = to_p12_utc(window_end)
    if start_utc is None or end_utc is None:
        raise ValueError("Closed flight window requires valid start and end timestamps")

    payload: dict[str, Any] = {
        "drone_id": validate_drone_id(drone_id),
        "source": source,
        "window_start_utc": start_utc,
        "window_end_utc": end_utc,
    }
    if trip:
        payload["trip"] = trip
    return json.dumps(payload, separators=(",", ":"))


@dataclass
class RelayAndEvidenceBatch:
    relay_telemetry: list[dict[str, Any]]
    stage6d_evidence: list[dict[str, Any]]


def route_relay_and_stage6d_evidence(
    *,
    telemetry_items: list[dict[str, Any]],
    raw_evidence_items: list[dict[str, Any]],
    in_dead_zone_fn: Callable[[float | None, float | None], bool],
) -> RelayAndEvidenceBatch:
    """
    Dead-zone check filters restricted relay telemetry only, while preserving all
    raw waypoint_reached and position evidence needed for Stage 6d association.
    """
    filtered_relay = [
        item for item in telemetry_items
        if not in_dead_zone_fn(item.get("lat"), item.get("lon"))
    ]

    preserved_evidence: list[dict[str, Any]] = []
    for ev in raw_evidence_items:
        kind = ev.get("kind")
        if kind == "position":
            preserved_evidence.append(normalize_flight_log_position(ev))
        elif kind == "waypoint_reached":
            ev_copy = dict(ev)
            ev_copy["drone_id"] = validate_drone_id(int(ev_copy["drone_id"]))
            ev_copy["time_utc"] = to_p12_utc(ev_copy["time_utc"])
            preserved_evidence.append(ev_copy)
        else:
            preserved_evidence.append(dict(ev))

    return RelayAndEvidenceBatch(
        relay_telemetry=filtered_relay,
        stage6d_evidence=preserved_evidence,
    )
