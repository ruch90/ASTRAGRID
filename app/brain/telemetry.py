"""Brain-owned ingestion and readback for A's latest telemetry snapshots.

Snapshots are append-only per job/drone. They are not ledger events and never
change stretch state. Missing sensor values and freshness timestamps stay null.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from app.brain.errors import ContractError
from app.brain.ledger import _require_job, _require_writable, _whole_number, check_utc_time
from app.brain.store import StoreHandle, transaction

LABEL = "drone telemetry"
FIELDS = frozenset({
    "drone_id", "health", "armed", "battery_percent", "lat", "lon", "alt_m",
    "last_heartbeat_utc", "last_gps_utc",
})
HEALTH = frozenset({"fine", "suspect", "lost"})


@dataclass(frozen=True)
class DroneStatus:
    status_id: int
    job_id: int
    drone_id: int
    health: Optional[str]
    armed: Optional[bool]
    battery_percent: Optional[float]
    lat: Optional[float]
    lon: Optional[float]
    alt_m: Optional[float]
    last_heartbeat_utc: Optional[str]
    last_gps_utc: Optional[str]
    received_utc: str


def _optional_number(value: object, field: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(LABEL, field, "must be a finite number or null.")
    number = float(value)
    if not math.isfinite(number):
        raise ContractError(LABEL, field, "must be a finite number or null.")
    return number


def validate_snapshot(record: object) -> dict:
    if not isinstance(record, dict):
        raise ContractError(LABEL, None, "must be an object.")
    missing, unknown = FIELDS - record.keys(), record.keys() - FIELDS
    if missing or unknown:
        detail = []
        if missing:
            detail.append("missing: " + ", ".join(sorted(missing)))
        if unknown:
            detail.append("unknown: " + ", ".join(sorted(unknown)))
        raise ContractError(LABEL, None, "; ".join(detail))

    drone_id = record["drone_id"]
    if isinstance(drone_id, bool) or not isinstance(drone_id, int) or not 1 <= drone_id <= 255:
        raise ContractError(LABEL, "drone_id", "must be an integer from 1 through 255.")
    health = record["health"]
    if health is not None and (not isinstance(health, str) or health not in HEALTH):
        raise ContractError(LABEL, "health", "must be fine, suspect, lost, or null.")
    armed = record["armed"]
    if armed is not None and type(armed) is not bool:
        raise ContractError(LABEL, "armed", "must be true, false, or null.")
    battery = _optional_number(record["battery_percent"], "battery_percent")
    if battery is not None and not 0 <= battery <= 100:
        raise ContractError(LABEL, "battery_percent", "must be from 0 to 100 or null.")
    lat = _optional_number(record["lat"], "lat")
    lon = _optional_number(record["lon"], "lon")
    alt = _optional_number(record["alt_m"], "alt_m")
    if (lat is None) != (lon is None):
        raise ContractError(LABEL, "lat/lon", "must both be present or both be null.")
    if lat is not None and not -90 <= lat <= 90:
        raise ContractError(LABEL, "lat", "must be between -90 and 90.")
    if lon is not None and not -180 <= lon <= 180:
        raise ContractError(LABEL, "lon", "must be between -180 and 180.")
    times = {}
    for key in ("last_heartbeat_utc", "last_gps_utc"):
        value = record[key]
        times[key] = None if value is None else check_utc_time(value, record=LABEL, field=key)
    return {
        "drone_id": drone_id, "health": health, "armed": armed, "battery_percent": battery,
        "lat": lat, "lon": lon, "alt_m": alt,
        "last_heartbeat_utc": times["last_heartbeat_utc"],
        "last_gps_utc": times["last_gps_utc"],
    }


def persist_drone_snapshot(
    handle: StoreHandle, *, job_id: object, record: object, received_utc: object,
) -> DroneStatus:
    """Append a checked snapshot through Brain's storage boundary; repeated samples are idempotent."""
    _require_writable(handle, "persist drone telemetry")
    job = _whole_number(job_id, "job_id", LABEL)
    values = validate_snapshot(record)
    received = check_utc_time(received_utc, record=LABEL, field="received_utc")
    with transaction(handle.connection) as connection:
        _require_job(connection, job)
        latest = connection.execute(
            "SELECT status_id, health, armed, battery_percent, latitude, longitude, altitude_m, "
            "last_heartbeat_utc, last_gps_utc, received_utc FROM drone_status "
            "WHERE job_id = ? AND drone_id = ? ORDER BY status_id DESC LIMIT 1",
            (job, values["drone_id"]),
        ).fetchone()
        comparable = (values["health"], int(values["armed"]) if values["armed"] is not None else None,
                      values["battery_percent"], values["lat"], values["lon"], values["alt_m"],
                      values["last_heartbeat_utc"], values["last_gps_utc"])
        if latest is not None and tuple(latest[1:9]) == comparable:
            restored = (comparable[0], bool(comparable[1]) if comparable[1] is not None else None,
                        *comparable[2:])
            return DroneStatus(latest[0], job, values["drone_id"], *restored, latest[9])
        status_id = connection.execute(
            "INSERT INTO drone_status (job_id, drone_id, health, armed, battery_percent, latitude, longitude, "
            "altitude_m, last_heartbeat_utc, last_gps_utc, received_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING status_id",
            (job, values["drone_id"], values["health"], comparable[1], values["battery_percent"],
             values["lat"], values["lon"], values["alt_m"], values["last_heartbeat_utc"],
             values["last_gps_utc"], received),
        ).fetchone()[0]
        return DroneStatus(status_id, job, values["drone_id"], values["health"], values["armed"], values["battery_percent"],
                           values["lat"], values["lon"], values["alt_m"], values["last_heartbeat_utc"],
                           values["last_gps_utc"], received)


def get_drone_statuses(handle: StoreHandle, *, job_id: object) -> tuple[DroneStatus, ...]:
    """Read the latest stored snapshot per drone for one job."""
    job = _whole_number(job_id, "job_id", LABEL)
    _require_job(handle.connection, job)
    rows = handle.connection.execute(
        "SELECT d.status_id, d.job_id, d.drone_id, d.health, d.armed, d.battery_percent, d.latitude, d.longitude, "
        "d.altitude_m, d.last_heartbeat_utc, d.last_gps_utc, d.received_utc FROM drone_status d "
        "JOIN (SELECT drone_id, max(status_id) AS status_id FROM drone_status WHERE job_id = ? GROUP BY drone_id) latest "
        "ON latest.status_id = d.status_id ORDER BY d.drone_id", (job,),
    ).fetchall()
    return tuple(DroneStatus(*row[:4], bool(row[4]) if row[4] is not None else None, *row[5:]) for row in rows)
