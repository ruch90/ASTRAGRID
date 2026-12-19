from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from pymavlink import DFReader

from app.drone.integration_contract import (
    TimestampContractError,
    gps_week_ms_to_utc_info,
    interpolate_time_us_from_anchor,
    normalize_position_record,
)


def gps_week_ms_to_utc(
    week: int,
    time_ms: float,
    *,
    time_us: int | None = None,
    reference_utc: datetime | None = None,
) -> str:
    """Convert GPS week + ms TOW to P12 UTC with rollover & leap-second handling."""
    return gps_week_ms_to_utc_info(
        week,
        time_ms,
        time_us=time_us,
        reference_utc=reference_utc,
    ).p12_utc


def gps_row_to_record(
    drone_id: int,
    log_name: str,
    status: int | None,
    week: int,
    time_ms: float,
    lat: float | None,
    lon: float | None,
    alt_m: float | None = None,
    *,
    source: str,
    allowed_sources: set[str] | frozenset[str] | None = None,
    time_us: int | None = None,
    reference_utc: datetime | None = None,
    include_provenance: bool = False,
) -> dict[str, Any] | None:
    """
    Convert one valid GPS fix into a Brain-compatible position record (no alt_m),
    or return None if fix/coordinates are invalid or timestamp is unreliable.
    """
    if status is not None and int(status) < 3:
        return None
    if lat is None or lon is None or (float(lat) == 0.0 and float(lon) == 0.0):
        return None

    try:
        conv = gps_week_ms_to_utc_info(
            week,
            time_ms,
            time_us=time_us,
            reference_utc=reference_utc,
        )
        record = normalize_position_record(
            {
                "type": "position",
                "source": source,
                "drone_id": drone_id,
                "time_utc": conv.p12_utc,
                "lat": round(float(lat), 7),
                "lon": round(float(lon), 7),
            },
            allowed_sources=allowed_sources,
        )
    except (TimestampContractError, ValueError):
        return None

    if include_provenance:
        record["provenance"] = {
            **conv.provenance,
            "file": str(log_name),
            "raw_alt_m_excluded": round(float(alt_m), 2) if alt_m is not None else None,
        }
    return record


def extract_flight_log_positions(
    path: str | Path,
    drone_id: int,
    *,
    source: str,
    allowed_sources: set[str] | frozenset[str] | None = None,
    reference_utc: datetime | None = None,
    include_provenance: bool = False,
) -> list[dict[str, Any]]:
    """
    Read GPS messages from a binary DataFlash log (.BIN), anchor on the first valid GPS
    fix with TimeUS (if present), and support TimeUS-interpolated records before/after
    the anchor within the log while skipping invalid or unreliable timestamps.
    """
    log_path = Path(path)
    reader = DFReader.DFReader_binary(str(log_path))
    raw_gps_rows: list[dict[str, Any]] = []

    while True:
        msg = reader.recv_match(type=["GPS"])
        if msg is None:
            break
        raw_gps_rows.append({
            "status": getattr(msg, "Status", None),
            "week": getattr(msg, "GWk", 0),
            "time_ms": getattr(msg, "GMS", 0),
            "lat": getattr(msg, "Lat", None),
            "lon": getattr(msg, "Lng", None),
            "alt_m": getattr(msg, "Alt", None),
            "time_us": getattr(msg, "TimeUS", None),
        })

    anchor_utc: datetime | None = None
    anchor_time_us: int | None = None
    anchor_prov: dict[str, Any] | None = None

    for row in raw_gps_rows:
        st = row["status"]
        lat, lon = row["lat"], row["lon"]
        if st is not None and int(st) < 3:
            continue
        if lat is None or lon is None or (float(lat) == 0.0 and float(lon) == 0.0):
            continue
        try:
            conv = gps_week_ms_to_utc_info(
                row["week"],
                row["time_ms"],
                time_us=row["time_us"],
                reference_utc=reference_utc,
            )
            anchor_utc = conv.utc_dt
            anchor_time_us = int(row["time_us"]) if row["time_us"] is not None else None
            anchor_prov = conv.provenance
            break
        except (TimestampContractError, ValueError):
            continue

    records: list[dict[str, Any]] = []
    prev_time_us: int | None = None
    monotonic_before_anchor = True
    max_interp_delta_us = 300_000_000
    max_clock_drift_us = 2_000_000

    for row in raw_gps_rows:
        st = row["status"]
        lat, lon = row["lat"], row["lon"]
        if st is not None and int(st) < 3:
            continue
        if lat is None or lon is None or (float(lat) == 0.0 and float(lon) == 0.0):
            continue

        curr_time_us: int | None = int(row["time_us"]) if row["time_us"] is not None else None
        if curr_time_us is not None and prev_time_us is not None and curr_time_us < prev_time_us:
            # Detected TimeUS drop/reset (reboot or new flight segment): invalidate old anchor.
            anchor_utc = None
            anchor_time_us = None
            anchor_prov = None
            if records:
                monotonic_before_anchor = False
        if curr_time_us is not None:
            prev_time_us = curr_time_us

        time_utc_str: str | None = None
        row_prov: dict[str, Any] = {}

        try:
            conv = gps_week_ms_to_utc_info(
                row["week"],
                row["time_ms"],
                time_us=row["time_us"],
                reference_utc=reference_utc,
            )
            if anchor_utc is None:
                anchor_utc = conv.utc_dt
                anchor_time_us = curr_time_us
                anchor_prov = conv.provenance
            elif anchor_time_us is not None and curr_time_us is not None:
                us_delta = curr_time_us - anchor_time_us
                utc_delta_us = int((conv.utc_dt - anchor_utc).total_seconds() * 1_000_000)
                if abs(us_delta - utc_delta_us) > max_clock_drift_us:
                    anchor_utc = conv.utc_dt
                    anchor_time_us = curr_time_us
                    anchor_prov = conv.provenance

            time_utc_str = conv.p12_utc
            row_prov = dict(conv.provenance)
        except (TimestampContractError, ValueError):
            if anchor_utc is not None and anchor_time_us is not None and curr_time_us is not None:
                if curr_time_us < anchor_time_us and not monotonic_before_anchor:
                    continue
                try:
                    _, interp_p12, interp_prov = interpolate_time_us_from_anchor(
                        anchor_gps_utc=anchor_utc,
                        anchor_time_us=anchor_time_us,
                        target_time_us=curr_time_us,
                        base_provenance=anchor_prov,
                        max_abs_delta_us=max_interp_delta_us,
                    )
                    time_utc_str = interp_p12
                    row_prov = interp_prov
                except (TimestampContractError, ValueError):
                    continue
            else:
                continue

        try:
            norm = normalize_position_record(
                {
                    "type": "position",
                    "source": source,
                    "drone_id": drone_id,
                    "time_utc": time_utc_str,
                    "lat": round(float(lat), 7),
                    "lon": round(float(lon), 7),
                },
                allowed_sources=allowed_sources,
            )
        except (TimestampContractError, ValueError):
            continue

        if include_provenance:
            norm["provenance"] = {
                **row_prov,
                "file": log_path.name,
            }
        records.append(norm)

    return records
