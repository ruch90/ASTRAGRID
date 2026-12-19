from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
import re
from typing import Any, Callable

GPS_EPOCH = datetime(1980, 1, 6, tzinfo=timezone.utc)
GPS_WEEK_MS = 7 * 24 * 3600 * 1000
GPS_ROLLOVER_WEEKS = 1024

# Historical GPS-minus-UTC leap-second offset by UTC effective date.
# 18s applies from 2017-01-01 00:00:00 UTC onward.
_LEAP_SECOND_STEPS: list[tuple[datetime, int]] = [
    (datetime(1980, 1, 6, tzinfo=timezone.utc), 0),
    (datetime(1981, 7, 1, tzinfo=timezone.utc), 1),
    (datetime(1982, 7, 1, tzinfo=timezone.utc), 2),
    (datetime(1983, 7, 1, tzinfo=timezone.utc), 3),
    (datetime(1985, 7, 1, tzinfo=timezone.utc), 4),
    (datetime(1988, 1, 1, tzinfo=timezone.utc), 5),
    (datetime(1990, 1, 1, tzinfo=timezone.utc), 6),
    (datetime(1991, 1, 1, tzinfo=timezone.utc), 7),
    (datetime(1992, 7, 1, tzinfo=timezone.utc), 8),
    (datetime(1993, 7, 1, tzinfo=timezone.utc), 9),
    (datetime(1994, 7, 1, tzinfo=timezone.utc), 10),
    (datetime(1996, 1, 1, tzinfo=timezone.utc), 11),
    (datetime(1997, 7, 1, tzinfo=timezone.utc), 12),
    (datetime(1999, 1, 1, tzinfo=timezone.utc), 13),
    (datetime(2006, 1, 1, tzinfo=timezone.utc), 14),
    (datetime(2009, 1, 1, tzinfo=timezone.utc), 15),
    (datetime(2012, 7, 1, tzinfo=timezone.utc), 16),
    (datetime(2015, 7, 1, tzinfo=timezone.utc), 17),
    (datetime(2017, 1, 1, tzinfo=timezone.utc), 18),
]

_EXPLICIT_TZ_RE = re.compile(r"(Z|[+-]\d{2}:\d{2})$", re.IGNORECASE)
_FRACTION_DIGITS_RE = re.compile(r"\.(\d+)")


class TimestampContractError(ValueError):
    """Raised when a timestamp is naive, lacks required precision, or is unreliable."""


def leap_seconds_for_utc(utc_dt: datetime) -> int:
    """Return GPS-minus-UTC leap-second offset in force at utc_dt."""
    if utc_dt.tzinfo is None or utc_dt.tzinfo.utcoffset(utc_dt) is None:
        raise TimestampContractError("utc_dt must be timezone-aware")
    dt_utc = utc_dt.astimezone(timezone.utc)
    offset = 0
    for effective_dt, sec in _LEAP_SECOND_STEPS:
        if dt_utc >= effective_dt:
            offset = sec
        else:
            break
    return offset


def parse_aware_timestamp(
    value: datetime | str,
    *,
    require_explicit_ms: bool = False,
) -> tuple[datetime, int]:
    """
    Parse an explicitly timezone-aware datetime or ISO-8601 string into UTC.
    Rejects naive datetimes and strings without explicit Z or +-HH:MM offset.
    Returns (utc_dt, fractional_digits_count).
    """
    if isinstance(value, datetime):
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise TimestampContractError("Naive datetime is rejected; explicit timezone required")
        utc_dt = value.astimezone(timezone.utc)
        frac_digits = 3 if (utc_dt.microsecond // 1000) else 0
        return utc_dt, frac_digits

    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise TimestampContractError("Timestamp string cannot be empty")
        if not _EXPLICIT_TZ_RE.search(raw):
            raise TimestampContractError(
                f"Naive timestamp string {value!r} rejected; explicit Z or offset required"
            )
        match = _FRACTION_DIGITS_RE.search(raw)
        frac_digits = len(match.group(1)) if match else 0
        normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
            raise TimestampContractError("Parsed timestamp is naive")
        utc_dt = dt.astimezone(timezone.utc)
        if require_explicit_ms and (frac_digits < 3 or utc_dt.microsecond // 1000 == 0 and frac_digits == 0):
            raise TimestampContractError(
                f"Timestamp {value!r} lacks explicit millisecond precision; refusing to fabricate"
            )
        return utc_dt, frac_digits

    raise TypeError(f"Unsupported timestamp value: {type(value).__name__}")


def to_p12_utc(value: datetime | str, *, require_ms: bool = True) -> str:
    """Format an explicitly timezone-aware timestamp as P12 UTC: YYYY-MM-DDTHH:MM:SS.mmmZ."""
    utc_dt, _ = parse_aware_timestamp(value, require_explicit_ms=require_ms)
    ms = utc_dt.microsecond // 1000
    return f"{utc_dt.strftime('%Y-%m-%dT%H:%M:%S')}.{ms:03d}Z"


def validate_strict_drone_id(drone_id: Any) -> int:
    """P16 contract: strict int in 1..255 (rejects bool, str, float, None)."""
    if isinstance(drone_id, bool) or not isinstance(drone_id, int):
        raise ValueError(f"drone_id must be a strict int, got {type(drone_id).__name__} ({drone_id!r})")
    if not (1 <= drone_id <= 255):
        raise ValueError(f"drone_id must be in 1..255, got {drone_id}")
    return drone_id


def resolve_gps_week_rollover(
    week: int,
    *,
    reference_utc: datetime | None = None,
) -> tuple[int, int]:
    """
    Resolve wrapped 10-bit GPS week numbers (0..1023) using 1024-week rollovers
    relative to reference_utc (defaults to current UTC).
    Returns (resolved_week, rollovers_added).
    """
    if isinstance(week, bool) or not isinstance(week, int) or week < 0:
        raise ValueError(f"Invalid GPS week: {week!r}")
    if week >= GPS_ROLLOVER_WEEKS:
        return week, 0

    ref = reference_utc.astimezone(timezone.utc) if reference_utc else datetime.now(timezone.utc)
    elapsed_weeks = max(0, int((ref - GPS_EPOCH).total_seconds() // (7 * 86400)))
    cycle = elapsed_weeks // GPS_ROLLOVER_WEEKS
    candidate = cycle * GPS_ROLLOVER_WEEKS + week
    if candidate > elapsed_weeks + (GPS_ROLLOVER_WEEKS // 2) and cycle > 0:
        candidate -= GPS_ROLLOVER_WEEKS
    rollovers_added = (candidate - week) // GPS_ROLLOVER_WEEKS
    return candidate, rollovers_added


@dataclass(frozen=True)
class GpsFixConversionResult:
    utc_dt: datetime
    p12_utc: str
    provenance: dict[str, Any]


def gps_week_ms_to_utc_info(
    week: int,
    time_ms: float,
    *,
    time_us: int | None = None,
    reference_utc: datetime | None = None,
) -> GpsFixConversionResult:
    """
    Convert GPS week + millisecond TOW into UTC & P12 UTC using 1024-week rollover
    resolution and date-accurate GPS-UTC leap seconds.
    """
    if isinstance(week, bool) or not isinstance(week, int) or week < 0:
        raise ValueError(f"Invalid GPS week: {week!r}")
    ms_val = float(time_ms)
    if not math.isfinite(ms_val) or ms_val < 0 or ms_val >= GPS_WEEK_MS:
        raise ValueError(f"Invalid GPS time_ms={time_ms!r}; expected [0, {GPS_WEEK_MS})")

    resolved_week, rollovers_added = resolve_gps_week_rollover(week, reference_utc=reference_utc)
    gps_raw_dt = GPS_EPOCH + timedelta(weeks=resolved_week, milliseconds=ms_val)
    leap_sec = leap_seconds_for_utc(gps_raw_dt)
    utc_dt = gps_raw_dt - timedelta(seconds=leap_sec)
    leap_sec_rechecked = leap_seconds_for_utc(utc_dt)
    if leap_sec_rechecked != leap_sec:
        utc_dt = gps_raw_dt - timedelta(seconds=leap_sec_rechecked)
        leap_sec = leap_sec_rechecked

    if utc_dt < GPS_EPOCH:
        raise TimestampContractError("Converted GPS timestamp precedes GPS epoch")

    p12 = to_p12_utc(utc_dt, require_ms=True)
    return GpsFixConversionResult(
        utc_dt=utc_dt,
        p12_utc=p12,
        provenance={
            "raw_gwk": week,
            "resolved_gwk": resolved_week,
            "rollovers_added": rollovers_added,
            "raw_gms": ms_val,
            "time_us": time_us,
            "leap_seconds_applied": leap_sec,
            "precision_mode": "gps_gms_ms",
        },
    )


def interpolate_time_us_from_anchor(
    *,
    anchor_gps_utc: datetime,
    anchor_time_us: int,
    target_time_us: int,
    base_provenance: dict[str, Any] | None = None,
    prev_time_us: int | None = None,
    max_abs_delta_us: int | None = None,
) -> tuple[datetime, str, dict[str, Any]]:
    """
    Interpolate UTC and P12 UTC for a record with target_time_us from a validated
    GPS anchor (anchor_gps_utc, anchor_time_us). Rejects pre-epoch timestamps,
    non-monotonic TimeUS drops across reboots/resets, and out-of-window deltas.
    """
    if anchor_gps_utc.tzinfo is None or anchor_gps_utc.tzinfo.utcoffset(anchor_gps_utc) is None:
        raise TimestampContractError("anchor_gps_utc must be timezone-aware")
    if isinstance(anchor_time_us, bool) or isinstance(target_time_us, bool):
        raise ValueError("time_us values must be integers, not booleans")
    if prev_time_us is not None:
        if isinstance(prev_time_us, bool):
            raise ValueError("prev_time_us must be an integer, not a boolean")
        if int(target_time_us) < int(prev_time_us):
            raise TimestampContractError(
                "TimeUS moved backward relative to previous record; possible reboot or reset"
            )
    if max_abs_delta_us is not None:
        if isinstance(max_abs_delta_us, bool) or int(max_abs_delta_us) < 0:
            raise ValueError("max_abs_delta_us must be a non-negative integer")

    delta_us = int(target_time_us) - int(anchor_time_us)
    if max_abs_delta_us is not None and abs(delta_us) > int(max_abs_delta_us):
        raise TimestampContractError("TimeUS interpolation offset exceeds allowed boundary window")

    interp_dt = anchor_gps_utc.astimezone(timezone.utc) + timedelta(microseconds=delta_us)
    if interp_dt < GPS_EPOCH:
        raise TimestampContractError("Interpolated timestamp precedes GPS epoch")

    prov = dict(base_provenance or {})
    prov.update({
        "anchor_time_us": int(anchor_time_us),
        "target_time_us": int(target_time_us),
        "delta_us": delta_us,
        "precision_mode": "time_us_interpolated",
    })
    return interp_dt, to_p12_utc(interp_dt, require_ms=True), prov


def normalize_position_record(
    record: dict[str, Any],
    *,
    allowed_sources: set[str] | frozenset[str] | None = None,
    default_source: str | None = None,
) -> dict[str, Any]:
    """
    Normalize a position record to Brain's contract:
    - type: 'position'
    - source: confirmed source string (from record or default_source; validated against allowed_sources if given)
    - drone_id: strict int in 1..255
    - time_utc: P12 UTC string (YYYY-MM-DDTHH:MM:SS.mmmZ)
    - lat, lon: finite floats (never includes alt_m)
    """
    drone_id = validate_strict_drone_id(record.get("drone_id"))
    raw_ts = record.get("time_utc")
    if not isinstance(raw_ts, (datetime, str)):
        raise TimestampContractError("Position record requires timezone-aware time_utc")
    time_utc = to_p12_utc(raw_ts, require_ms=True)

    lat = record.get("lat")
    lon = record.get("lon")
    if lat is None or lon is None or isinstance(lat, bool) or isinstance(lon, bool):
        raise ValueError("Position record requires numeric lat and lon")
    lat_f = float(lat)
    lon_f = float(lon)
    if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
        raise ValueError("Position record lat and lon must be finite")

    source = record.get("source") if record.get("source") is not None else default_source
    if not isinstance(source, str) or not source:
        raise ValueError("Position record requires a confirmed non-empty source string")
    if allowed_sources is not None and source not in allowed_sources:
        raise ValueError(f"Source {source!r} is not in allowed sources {sorted(allowed_sources)}")

    return {
        "type": "position",
        "source": source,
        "drone_id": drone_id,
        "time_utc": time_utc,
        "lat": lat_f,
        "lon": lon_f,
    }


def build_readonly_telemetry_snapshot(
    *,
    drone_id: Any,
    health: str,
    last_heartbeat_utc: datetime | str | None,
    last_gps_utc: datetime | str | None,
    battery_percent: float | int | None = None,
    lat: float | None = None,
    lon: float | None = None,
    alt_m: float | None = None,
    armed: bool | None = None,
) -> dict[str, Any]:
    """Build a read-only telemetry snapshot with separate heartbeat/GPS UTC timestamps and null preservation."""
    valid_id = validate_strict_drone_id(drone_id)
    if health not in ("fine", "suspect", "lost"):
        raise ValueError(f"Invalid health status: {health!r}")
    if armed is not None and type(armed) is not bool:
        raise ValueError("armed must be bool or null")

    hb_p12 = to_p12_utc(last_heartbeat_utc, require_ms=True) if last_heartbeat_utc is not None else None
    gps_p12 = to_p12_utc(last_gps_utc, require_ms=True) if last_gps_utc is not None else None

    return {
        "drone_id": valid_id,
        "health": health,
        "last_heartbeat_utc": hb_p12,
        "last_gps_utc": gps_p12,
        "battery_percent": None if battery_percent is None else float(battery_percent),
        "lat": None if lat is None else float(lat),
        "lon": None if lon is None else float(lon),
        "alt_m": None if alt_m is None else float(alt_m),
        "armed": armed,
    }


def format_closed_flight_window_record(
    *,
    drone_id: Any,
    source: str,
    started_utc: datetime | str,
    ended_utc: datetime | str,
    include_trip: bool = False,
    trip: int | None = None,
) -> dict[str, Any]:
    """
    Closed flight-window record with Brain field names: drone_id, started_utc, ended_utc, source.
    Omits trip by default; only includes trip if include_trip=True and trip is int or None.
    """
    valid_id = validate_strict_drone_id(drone_id)
    if not isinstance(source, str) or not source:
        raise ValueError("Closed flight window requires a non-empty source string")

    start_p12 = to_p12_utc(started_utc, require_ms=True)
    end_p12 = to_p12_utc(ended_utc, require_ms=True)

    record: dict[str, Any] = {
        "drone_id": valid_id,
        "started_utc": start_p12,
        "ended_utc": end_p12,
        "source": source,
    }
    if include_trip:
        if trip is not None and (isinstance(trip, bool) or not isinstance(trip, int)):
            raise ValueError("trip must be an int or None when included")
        record["trip"] = trip
    return record


def closed_flight_window_to_jsonl(record: dict[str, Any]) -> str:
    return json.dumps(record, separators=(",", ":"))


@dataclass
class RelayAndEvidenceBatch:
    relay_telemetry: list[dict[str, Any]]
    stage6d_evidence: list[dict[str, Any]]


def route_relay_and_stage6d_evidence(
    *,
    telemetry_items: list[dict[str, Any]],
    raw_evidence_items: list[dict[str, Any]],
    in_dead_zone_fn: Callable[[float | None, float | None], bool],
    allowed_sources: set[str] | frozenset[str] | None = None,
) -> RelayAndEvidenceBatch:
    """Filter relay telemetry by dead-zone polygons while preserving all raw Stage 6d evidence."""
    filtered_relay = [
        item for item in telemetry_items
        if not in_dead_zone_fn(item.get("lat"), item.get("lon"))
    ]

    preserved_evidence: list[dict[str, Any]] = []
    for ev in raw_evidence_items:
        ev_type = ev.get("type")
        if ev_type == "position":
            preserved_evidence.append(
                normalize_position_record(ev, allowed_sources=allowed_sources)
            )
        elif ev_type == "waypoint_reached":
            ev_copy = dict(ev)
            ev_copy["drone_id"] = validate_strict_drone_id(ev_copy.get("drone_id"))
            ev_copy["time_utc"] = to_p12_utc(ev_copy["time_utc"], require_ms=True)
            preserved_evidence.append(ev_copy)
        else:
            preserved_evidence.append(dict(ev))

    return RelayAndEvidenceBatch(
        relay_telemetry=filtered_relay,
        stage6d_evidence=preserved_evidence,
    )
