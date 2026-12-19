"""Mission approval and reading (F8c Stage 6a).

A mission is one approved trip of one drone in one job. Approving it stores
one `missions` row; the accepted database rules then number the trip (M1),
add the job's mission_approved event in the same statement (M4) and check
that event (E5). This module never writes events itself.

Decisions applied (B, 2026-12-14, with A's confirmations of the same day;
not yet recorded in Rev6):
  request_json, version 1: built by the Brain from checked values, in this
    key order and compact form:
      {"drone_id": <int>, "waypoints": [{"lat": .., "lon": .., "alt_m": ..}, ...], "speed_ms": ..}
    - drone_id: the mission's drone (always equal to the missions column);
    - waypoints: 1 to 50 (MAX_WAYPOINTS), kept in the order given; each has
      lat (-90 to 90) and lon (-180 to 180), both required, and an optional
      alt_m; no other key;
    - speed_ms: optional; if given, greater than 0;
    - no mission_id (windows do not echo a mission: P17(a) question 1 = no);
    - every number finite; True and False are not numbers.
    The units and limits of alt_m, and limits of speed_ms other than > 0, are
    not yet agreed, so no further rule is applied.
  B2: the drone must be listed in the drone configuration STORED WITH THE JOB
    (never the file on disk). Approval is refused if the stored configuration
    is not strict UTF-8 JSON (a byte-order mark, NaN, Infinity or a non-finite
    number, or a duplicate key in any object), its top level is not an object,
    it has no "drones" list, an entry is not an object or lacks a whole-number
    drone_id, a drone_id repeats, or the requested drone is not listed.
    Stage 2 stores the configuration unread (P4), so this check is made here.
  P12: approved_utc is the caller's now_utc, "YYYY-MM-DDTHH:MM:SS.mmmZ".

drone_id: P16 (1 to 255) is approved but NOT implemented. This module applies
the accepted rule in force (a whole number of 0 or more, contracts F8b),
matching the database CHECK, through `_mission_drone`, the single place a P16
package would change. A has confirmed its configuration holds only 1 to 255.

Not in this module: sending the request to A, window or evidence linking, and
any change of stretch state (change_state in ledger.py uses approved missions).

Every write is one transaction that ends with a read-back of the new row and
of its approval event.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Optional

from app.brain import schema
from app.brain.contracts import _drone_id
from app.brain.errors import BrainError, ContractError
from app.brain.evidence_contract import MAX_SQLITE_INTEGER
from app.brain.ledger import MissionNotFoundError, _require_job, _require_writable, _whole_number, check_utc_time
from app.brain.storage_errors import StorageError
from app.brain.store import StoreHandle, transaction

LABEL = "mission request"
MAX_WAYPOINTS = 50  # agreed by A and approved by B, 2026-12-14
WAYPOINT_KEYS: tuple[str, ...] = ("lat", "lon", "alt_m")

# The generated event kind, taken from the schema (never written as text here).
_, _, _, MISSION_APPROVED = schema.STAGE_1B_EVENT_KINDS

_COLUMNS = ("mission_id", "job_id", "drone_id", "trip", "approved_utc", "request_json")
_BOM = b"\xef\xbb\xbf"


class DroneConfigError(BrainError):
    """The job's stored drone configuration cannot be used to approve a mission (B2). Nothing was stored."""


class DroneNotConfiguredError(BrainError):
    """The requested drone is not listed in the job's stored drone configuration (B2). Nothing was stored."""


@dataclass(frozen=True)
class StoredMission:
    """One missions row, exactly as stored."""

    mission_id: int
    job_id: int
    drone_id: int
    trip: int
    approved_utc: str
    request_json: str


# --- Public functions -------------------------------------------------------------------------------


def approve_mission(handle: StoreHandle, *, job_id: object, drone_id: object, waypoints: object,
                    speed_ms: object = None, now_utc: object) -> StoredMission:
    """Approve one mission: one new trip for the drone in this job, with its request.

    All input checks run before the database is touched; the stored-configuration
    check (B2) and the insert run in one transaction. A refusal stores nothing.
    Raises ContractError, JobNotFoundError, DroneConfigError, DroneNotConfiguredError,
    DatabaseReadOnlyError or a StorageError.
    """
    _require_writable(handle, "approve a mission")
    job = _whole_number(job_id, "job_id", LABEL)
    drone = _mission_drone(drone_id)
    points = _waypoints(waypoints)
    speed = _speed(speed_ms)
    approved = check_utc_time(now_utc, record=LABEL, field="now_utc")
    request_json = _request_json(drone, points, speed)

    with transaction(handle.connection) as connection:
        config = connection.execute("SELECT drone_config_bytes FROM jobs WHERE job_id = ?", (job,)).fetchone()
        if config is None:
            _require_job(connection, job)
        configured = configured_drones(config[0])
        if drone not in configured:
            raise DroneNotConfiguredError(
                f"Drone {drone} is not listed in job {job}'s stored drone configuration "
                f"(listed: {', '.join(str(d) for d in sorted(configured)) or 'none'})."
            )
        trip = connection.execute(
            "SELECT coalesce(max(trip), 0) + 1 FROM missions WHERE job_id = ? AND drone_id = ?", (job, drone)
        ).fetchone()[0]
        mission_id = connection.execute(
            "INSERT INTO missions (job_id, drone_id, trip, approved_utc, request_json) VALUES (?, ?, ?, ?, ?)",
            (job, drone, trip, approved, request_json),
        ).lastrowid
        expected = StoredMission(mission_id, job, drone, trip, approved, request_json)
        stored = _read(connection, job, mission_id)
        if stored != expected:
            raise StorageError(
                f"Mission {mission_id} failed its read-back check and was not stored: found {stored}, expected {expected}."
            )
        approvals = connection.execute(
            "SELECT drone_id, trip, time_utc FROM events WHERE job_id = ? AND mission_id = ? AND kind = ?",
            (job, mission_id, MISSION_APPROVED),
        ).fetchall()
        if approvals != [(drone, trip, approved)]:
            raise StorageError(
                f"Mission {mission_id} does not have exactly one matching approval event; nothing was stored."
            )
    return stored


def get_mission(handle: StoreHandle, *, job_id: object, mission_id: object) -> StoredMission:
    """Read one mission. Works on a read-only handle."""
    job = _whole_number(job_id, "job_id", LABEL)
    target = _whole_number(mission_id, "mission_id", LABEL)
    stored = _read(handle.connection, job, target)
    if stored is None:
        _require_job(handle.connection, job)
        raise MissionNotFoundError(f"Job {job} has no mission {target}.")
    approval = handle.connection.execute(
        "SELECT drone_id, trip, time_utc FROM events WHERE job_id = ? AND mission_id = ? "
        "AND kind = ? ORDER BY seq",
        (job, target, MISSION_APPROVED),
    ).fetchall()
    if approval != [(stored.drone_id, stored.trip, stored.approved_utc)]:
        raise StorageError(f"Mission {target} has no exact matching Brain approval event.")
    return stored


def get_missions(handle: StoreHandle, *, job_id: object, drone_id: object = None) -> tuple[StoredMission, ...]:
    """The job's missions in approval order, optionally one drone's. Works on a read-only handle."""
    job = _whole_number(job_id, "job_id", LABEL)
    connection = handle.connection
    _require_job(connection, job)
    sql = f"SELECT {', '.join(_COLUMNS)} FROM missions WHERE job_id = ?"
    args: tuple = (job,)
    if drone_id is not None:
        args = (job, _mission_drone(drone_id))
        sql += " AND drone_id = ?"
    return tuple(StoredMission(*row) for row in connection.execute(sql + " ORDER BY mission_id", args).fetchall())


def configured_drones(config_bytes: object) -> frozenset[int]:
    """B2: the drone IDs listed in a stored drone configuration, checked strictly.

    Raises DroneConfigError if the configuration cannot be used.
    """
    if not isinstance(config_bytes, bytes):
        raise DroneConfigError("The stored drone configuration is not bytes.")
    if config_bytes.startswith(_BOM):
        raise DroneConfigError("The stored drone configuration starts with a byte-order mark; plain UTF-8 is required.")
    try:
        text = config_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DroneConfigError(f"The stored drone configuration is not valid UTF-8 ({error.reason}).") from None
    try:
        document = json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_no_constant,
                              parse_float=_finite_float)
    except json.JSONDecodeError as error:
        raise DroneConfigError(f"The stored drone configuration is not valid JSON ({error.msg}).") from None
    if not isinstance(document, dict):
        raise DroneConfigError("The stored drone configuration's top level is not a JSON object.")
    drones = document.get("drones")
    if not isinstance(drones, list):
        raise DroneConfigError('The stored drone configuration has no "drones" list.')
    found: list[int] = []
    for position, entry in enumerate(drones, start=1):
        if not isinstance(entry, dict) or "drone_id" not in entry:
            raise DroneConfigError(f'Entry {position} of "drones" is not an object with a drone_id.')
        value = entry["drone_id"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise DroneConfigError(f'Entry {position} of "drones" has drone_id {value!r}; a whole number of 0 or more is required.')
        found.append(value)
    repeated = sorted({d for d in found if found.count(d) > 1})
    if repeated:
        raise DroneConfigError(f"The stored drone configuration repeats drone_id {', '.join(map(str, repeated))}.")
    return frozenset(found)


# --- Input checks ----------------------------------------------------------------------------------------------


def _mission_drone(value: object) -> int:
    """Required; otherwise the accepted contracts rule (whole number, 0 or more). P16 changes only this."""
    if value is None:
        raise ContractError(LABEL, "drone_id", "is required; a mission always belongs to one drone.")
    drone = _drone_id(value, LABEL)
    if drone > MAX_SQLITE_INTEGER:  # storage limit, not a range rule (as in evidence_contract)
        raise ContractError(LABEL, "drone_id", f"must be at most {MAX_SQLITE_INTEGER} (SQLite integer), got {drone}.")
    return drone


def _number(value: object, field: str) -> int | float:
    """A finite JSON number. True/False and text are refused."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(LABEL, field, f"must be a number, got {type(value).__name__} {value!r}.")
    if isinstance(value, float) and not math.isfinite(value):
        raise ContractError(LABEL, field, f"must be a finite number, got {value!r}.")
    return value


def _waypoints(value: object) -> list[dict[str, int | float]]:
    if not isinstance(value, (list, tuple)):
        raise ContractError(LABEL, "waypoints", f"must be a list of waypoints, got {type(value).__name__}.")
    if not 1 <= len(value) <= MAX_WAYPOINTS:
        raise ContractError(LABEL, "waypoints", f"must hold 1 to {MAX_WAYPOINTS} waypoints, got {len(value)}.")
    checked = []
    for position, point in enumerate(value, start=1):
        field = f"waypoints[{position}]"
        if not isinstance(point, Mapping):
            raise ContractError(LABEL, field, f"must be an object with lat and lon, got {type(point).__name__}.")
        unknown = sorted(str(k) for k in point if k not in WAYPOINT_KEYS)
        if unknown:
            raise ContractError(LABEL, field, f"has unknown field(s) {', '.join(unknown)}; allowed: lat, lon, alt_m.")
        for required in ("lat", "lon"):
            if required not in point:
                raise ContractError(LABEL, f"{field}.{required}", "is required.")
        lat = _number(point["lat"], f"{field}.lat")
        lon = _number(point["lon"], f"{field}.lon")
        if not -90 <= lat <= 90:
            raise ContractError(LABEL, f"{field}.lat", f"must be between -90 and 90, got {lat!r}.")
        if not -180 <= lon <= 180:
            raise ContractError(LABEL, f"{field}.lon", f"must be between -180 and 180, got {lon!r}.")
        entry: dict[str, int | float] = {"lat": lat, "lon": lon}
        if "alt_m" in point:
            entry["alt_m"] = _number(point["alt_m"], f"{field}.alt_m")
        checked.append(entry)
    return checked


def _speed(value: object) -> Optional[int | float]:
    if value is None:
        return None
    speed = _number(value, "speed_ms")
    if speed <= 0:
        raise ContractError(LABEL, "speed_ms", f"must be greater than 0, got {speed!r}.")
    return speed


def _request_json(drone: int, points: list[dict[str, int | float]], speed: Optional[int | float]) -> str:
    """request_json version 1: fixed key order, compact, no NaN or Infinity."""
    request: dict[str, object] = {"drone_id": drone, "waypoints": points}
    if speed is not None:
        request["speed_ms"] = speed
    return json.dumps(request, separators=(",", ":"), allow_nan=False, ensure_ascii=False)


# --- Strict JSON hooks for the stored configuration ----------------------------------------------------------


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [k for k, _ in pairs]
    repeated = sorted({k for k in keys if keys.count(k) > 1})
    if repeated:
        raise DroneConfigError(f"The stored drone configuration repeats the key(s) {', '.join(repeated)} in one object.")
    return dict(pairs)


def _no_constant(name: str) -> None:
    raise DroneConfigError(f"The stored drone configuration contains {name}; only finite numbers are allowed.")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise DroneConfigError(f"The stored drone configuration contains the non-finite number {text}.")
    return value


# --- Reading -------------------------------------------------------------------------------------------------------


def _read(connection, job: int, mission_id: int) -> Optional[StoredMission]:
    row = connection.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM missions WHERE job_id = ? AND mission_id = ?", (job, mission_id)
    ).fetchone()
    return None if row is None else StoredMission(*row)
