"""Read-only validation and adaptation of the offline A telemetry/evidence JSONL fixtures.

Feed source timestamps are used only to order samples. They are not promoted to
heartbeat/GPS freshness; those values are populated only when the source supplies
the corresponding P12 fields. Evidence remains simulated metadata, separate from
Brain events and associations.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.drone.integration_contract import build_readonly_telemetry_snapshot

from .schemas import DroneStatus, SimulatedEvidenceMetadata
from .time_utils import validate_utc_millis


class OfflineFeedError(ValueError):
    """A fixture record is malformed or outside the Person A feed contract."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _read_jsonl(path: Path) -> list[tuple[int, dict[str, Any]]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise OfflineFeedError(f"Cannot read {path.name}: {exc}") from exc
    records = []
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line, object_pairs_hook=_unique_object)
        except (json.JSONDecodeError, ValueError) as exc:
            raise OfflineFeedError(f"{path.name}:{line_number}: invalid JSON ({exc}).") from exc
        if not isinstance(record, dict):
            raise OfflineFeedError(f"{path.name}:{line_number}: each JSONL entry must be an object.")
        records.append((line_number, record))
    return records


def _source_instant(value: object, *, path: Path, line_number: int) -> tuple[str, datetime]:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise OfflineFeedError(f"{path.name}:{line_number}: time_utc must be an explicit UTC timestamp ending in Z.")
    try:
        instant = datetime.fromisoformat(value[:-1] + "+00:00").astimezone(timezone.utc)
    except ValueError as exc:
        raise OfflineFeedError(f"{path.name}:{line_number}: time_utc is not a valid UTC timestamp.") from exc
    # Keep the source spelling raw. This instant is for ordering only and is not
    # returned as a heartbeat or position timestamp.
    return value, instant


def _number(record: dict[str, Any], field: str, *, low: float | None = None,
            high: float | None = None) -> float | None:
    value = record.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{field} must be a finite number or null")
    number = float(value)
    if low is not None and number < low or high is not None and number > high:
        raise ValueError(f"{field} must be between {low} and {high}")
    return number


def read_offline_feed(feed_dir: Path) -> tuple[list[DroneStatus], list[SimulatedEvidenceMetadata]]:
    """Validate the checked-in fixtures and return the latest status per drone plus metadata rows."""
    root = Path(feed_dir)
    telemetry_path = root / "drone_updates.jsonl"
    evidence_path = root / "evidence_records.jsonl"
    telemetry = _read_jsonl(telemetry_path)
    evidence = _read_jsonl(evidence_path)
    if not telemetry:
        raise OfflineFeedError("drone_updates.jsonl contains no telemetry records.")

    required_telemetry = {"drone_id", "health", "battery_percent", "lat", "lon", "alt_m", "time_utc"}
    optional_telemetry = {"last_heartbeat_utc", "last_gps_utc"}
    newest: dict[int, tuple[datetime, int, DroneStatus]] = {}
    for line_number, record in telemetry:
        missing = required_telemetry - record.keys()
        unknown = record.keys() - required_telemetry - optional_telemetry
        if missing or unknown:
            detail = []
            if missing:
                detail.append("missing " + ", ".join(sorted(missing)))
            if unknown:
                detail.append("unknown " + ", ".join(sorted(unknown)))
            raise OfflineFeedError(f"drone_updates.jsonl:{line_number}: {'; '.join(detail)}.")
        drone_id = record["drone_id"]
        if type(drone_id) is not int or not 1 <= drone_id <= 255:
            raise OfflineFeedError(f"drone_updates.jsonl:{line_number}: drone_id must be an integer from 1 through 255.")
        if record["health"] not in ("fine", "suspect", "lost"):
            raise OfflineFeedError(f"drone_updates.jsonl:{line_number}: health must be fine, suspect or lost.")
        raw_time, instant = _source_instant(record["time_utc"], path=telemetry_path, line_number=line_number)
        try:
            heartbeat = validate_utc_millis(record.get("last_heartbeat_utc"))
            gps_time = validate_utc_millis(record.get("last_gps_utc"))
            battery = _number(record, "battery_percent", low=0, high=100)
            latitude = _number(record, "lat", low=-90, high=90)
            longitude = _number(record, "lon", low=-180, high=180)
            altitude = _number(record, "alt_m")
            # Reuse A's confirmed telemetry DTO builder. Feed `time_utc` is not
            # supplied as either freshness timestamp because it has no such meaning.
            telemetry_contract = build_readonly_telemetry_snapshot(
                drone_id=drone_id,
                health=record["health"],
                last_heartbeat_utc=heartbeat,
                last_gps_utc=gps_time,
                battery_percent=battery,
                lat=latitude,
                lon=longitude,
                alt_m=altitude,
            )
            status = DroneStatus(
                drone_id=telemetry_contract["drone_id"],
                name=f"Drone {drone_id}",
                comm_health=telemetry_contract["health"],
                battery_percent=telemetry_contract["battery_percent"],
                latitude=telemetry_contract["lat"],
                longitude=telemetry_contract["lon"],
                altitude_m=telemetry_contract["alt_m"],
                last_heartbeat_utc=telemetry_contract["last_heartbeat_utc"],
                position_timestamp_utc=telemetry_contract["last_gps_utc"],
            )
        except (ValueError, ValidationError) as exc:
            raise OfflineFeedError(f"drone_updates.jsonl:{line_number}: invalid telemetry ({exc}).") from exc
        previous = newest.get(drone_id)
        if previous is None or (instant, line_number) > (previous[0], previous[1]):
            newest[drone_id] = (instant, line_number, status)

    expected_sources = {"footage": {"video_file"}, "position": {"flight_log"},
                        "waypoint_reached": {"live"}}
    required_evidence = {"type", "drone_id", "time_utc", "source"}
    allowed_evidence = required_evidence | {"lat", "lon", "waypoint", "file", "duration_s"}
    evidence_rows: list[SimulatedEvidenceMetadata] = []
    for line_number, record in evidence:
        missing = required_evidence - record.keys()
        unknown = record.keys() - allowed_evidence
        if missing or unknown:
            detail = []
            if missing:
                detail.append("missing " + ", ".join(sorted(missing)))
            if unknown:
                detail.append("unknown " + ", ".join(sorted(unknown)))
            raise OfflineFeedError(f"evidence_records.jsonl:{line_number}: {'; '.join(detail)}.")
        kind = record["type"]
        drone_id = record["drone_id"]
        if type(drone_id) is not int or not 1 <= drone_id <= 255:
            raise OfflineFeedError(f"evidence_records.jsonl:{line_number}: drone_id must be an integer from 1 through 255.")
        if kind not in expected_sources or record["source"] not in expected_sources[kind]:
            raise OfflineFeedError(f"evidence_records.jsonl:{line_number}: unsupported type/source pair.")
        raw_time, _ = _source_instant(record["time_utc"], path=evidence_path, line_number=line_number)
        lat = _number(record, "lat", low=-90, high=90)
        lon = _number(record, "lon", low=-180, high=180)
        if (lat is None) != (lon is None):
            raise OfflineFeedError(f"evidence_records.jsonl:{line_number}: latitude and longitude must both be present or null.")
        waypoint = record.get("waypoint")
        if waypoint is not None and (type(waypoint) is not int or waypoint < 0):
            raise OfflineFeedError(f"evidence_records.jsonl:{line_number}: waypoint must be a non-negative integer or null.")
        duration = _number(record, "duration_s", low=0)
        try:
            evidence_rows.append(SimulatedEvidenceMetadata(
                record_id=f"offline-evidence-{line_number:04d}",
                evidence_type=kind,
                drone_id=drone_id,
                source_timestamp_raw=raw_time,
                source=record["source"],
                latitude=lat,
                longitude=lon,
                waypoint=waypoint,
                file=record.get("file"),
                duration_s=duration,
                is_simulated=True,
            ))
        except ValidationError as exc:
            raise OfflineFeedError(f"evidence_records.jsonl:{line_number}: invalid evidence metadata ({exc}).") from exc

    return ([item[2] for _, item in sorted(newest.items())], evidence_rows)
