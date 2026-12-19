"""Shared contract records received by the Brain (feature F8b).

Source: AstraGrid Team Handbook, section 9, "Stretch record (C to B)":
    stretch_id, start_chainage_m, end_chainage_m,
    centreline_points (list of latitude and longitude),
    width_m, state, drone_id, trip

Units (Handbook s.9): metres, latitude/longitude in decimal degrees.
Chainage is metres from the route start (Handbook s.11, Person C rules).

Team decisions confirmed by A, B and C on 2026-12-08:
  - centreline_points are [latitude, longitude] pairs;
  - the first stretch starts at exactly 0 m; consecutive stretches meet
    exactly (no tolerance for now);
  - stretch_id is a whole number from 1; drone_id is the MAVLink system
    ID (whole number) or null; trip is a whole number from 1 (per drone
    per job) or null before mission approval;
  - width_m is the full corridor width, centred on the centreline;
  - these eight fields are the complete C-to-B stretch input. The
    starting kilometre marker is job-level data, not a stretch field.
These eight fields are the INPUT contract only; the ledger's own stored
record (F8c) will hold more, such as evidence and history.

This module only CHECKS and CONVERTS records. It never stores them and
never changes a stretch's state; storing is the ledger's job (F8c).
Only the stretch record exists here so far. Drone updates, evidence
records, events and mission requests are added in the steps that use them.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Optional

from app.brain.errors import ContractError, StretchSetError, UnknownStateError
from app.brain.states import StretchState, parse_state
from app.brain.time_contract import check_utc_time

# The exact field names, in handbook order. Never rename without team approval.
STRETCH_RECORD_FIELDS: tuple[str, ...] = (
    "stretch_id",
    "start_chainage_m",
    "end_chainage_m",
    "centreline_points",
    "width_m",
    "state",
    "drone_id",
    "trip",
)

# Valid ranges for decimal degrees. These are facts about the Earth,
# not tunable settings, so they are constants rather than settings.
LATITUDE_RANGE = (-90.0, 90.0)
LONGITUDE_RANGE = (-180.0, 180.0)

DRONE_UPDATE_FIELDS: tuple[str, ...] = (
    "drone_id", "health", "battery_percent", "lat", "lon", "alt_m", "time_utc",
)
DRONE_HEALTH_VALUES = frozenset({"fine", "suspect", "lost"})


@dataclass(frozen=True)
class Stretch:
    """One stretch of the route, exactly as in the handbook contract.

    frozen=True means a Stretch cannot be edited after it is created.
    When the ledger (F8c) changes a state, it creates a new Stretch and
    logs the change; nobody can quietly edit one in place.

    Create Stretch objects through parse_stretch_record(), which checks
    every field. Building one directly skips those checks.
    """

    stretch_id: int
    start_chainage_m: float
    end_chainage_m: float
    centreline_points: tuple[tuple[float, float], ...]  # ((lat, lon), ...)
    width_m: float  # full corridor width, centred on the line (width_m / 2 each side)
    state: StretchState
    drone_id: Optional[int]  # MAVLink system ID, or None before assignment
    trip: Optional[int]  # 1, 2, 3 ... per drone per job, or None before approval

    @property
    def length_m(self) -> float:
        """Length of the stretch along the route, in metres."""
        return self.end_chainage_m - self.start_chainage_m

    def to_record(self) -> dict[str, Any]:
        """Return the stretch as a plain dict in the contract shape.

        This is the form handed to Person C (for example by get_ledger)
        and saved as JSON: lists instead of tuples, the state as text.
        """
        return {
            "stretch_id": self.stretch_id,
            "start_chainage_m": self.start_chainage_m,
            "end_chainage_m": self.end_chainage_m,
            "centreline_points": [[lat, lon] for lat, lon in self.centreline_points],
            "width_m": self.width_m,
            "state": self.state.value,
            "drone_id": self.drone_id,
            "trip": self.trip,
        }


@dataclass(frozen=True)
class DroneUpdate:
    """One validated drone status update. This record is not persisted here."""

    drone_id: int
    health: str
    battery_percent: float
    lat: float
    lon: float
    alt_m: float
    time_utc: str


def parse_drone_update(record: object) -> DroneUpdate:
    """Validate one complete drone update without storing or applying it."""
    label = "drone update"

    if not isinstance(record, Mapping):
        raise ContractError(
            label, None, f"must be an object (dict), got {type(record).__name__}."
        )

    missing = [name for name in DRONE_UPDATE_FIELDS if name not in record]
    if missing:
        raise ContractError(label, None, f"missing field(s): {', '.join(missing)}.")

    unknown = sorted(str(name) for name in record if name not in DRONE_UPDATE_FIELDS)
    if unknown:
        raise ContractError(
            label, None,
            f"unknown field(s): {', '.join(unknown)}. "
            f"Expected exactly: {', '.join(DRONE_UPDATE_FIELDS)}.",
        )

    drone_id = _whole_number(record["drone_id"], "drone_id", label, minimum=0)

    health = record["health"]
    if not isinstance(health, str) or health not in DRONE_HEALTH_VALUES:
        raise ContractError(
            label, "health",
            f"must be one of {', '.join(sorted(DRONE_HEALTH_VALUES))}, got {health!r}.",
        )

    battery = _number(record["battery_percent"], "battery_percent", label)
    if not 0 <= battery <= 100:
        raise ContractError(
            label, "battery_percent", f"must be between 0 and 100, got {battery}."
        )

    lat = _number(record["lat"], "lat", label)
    if not LATITUDE_RANGE[0] <= lat <= LATITUDE_RANGE[1]:
        raise ContractError(label, "lat", f"must be between -90 and 90, got {lat}.")

    lon = _number(record["lon"], "lon", label)
    if not LONGITUDE_RANGE[0] <= lon <= LONGITUDE_RANGE[1]:
        raise ContractError(label, "lon", f"must be between -180 and 180, got {lon}.")

    alt_m = _number(record["alt_m"], "alt_m", label)
    time_utc = check_utc_time(record["time_utc"], record=label, field="time_utc")

    return DroneUpdate(
        drone_id=drone_id,
        health=health,
        battery_percent=battery,
        lat=lat,
        lon=lon,
        alt_m=alt_m,
        time_utc=time_utc,
    )


# --- One record ---------------------------------------------------------------


def parse_stretch_record(record: object, index: Optional[int] = None) -> Stretch:
    """Check one stretch record and turn it into a Stretch.

    `index` is the record's position in the list it came from; it is used
    only to make error messages point at the right record.

    Raises ContractError naming the record and field for any problem.
    Nothing is repaired: "500" is not accepted for 500, and a misspelt
    field name is an error rather than being ignored.
    """
    label = _record_label(record, index)

    if not isinstance(record, Mapping):
        raise ContractError(
            label, None, f"must be an object (dict), got {type(record).__name__}."
        )

    missing = [name for name in STRETCH_RECORD_FIELDS if name not in record]
    if missing:
        raise ContractError(label, None, f"missing field(s): {', '.join(missing)}.")

    unknown = sorted(str(name) for name in record if name not in STRETCH_RECORD_FIELDS)
    if unknown:
        raise ContractError(
            label,
            None,
            f"unknown field(s): {', '.join(unknown)}. "
            f"Expected exactly: {', '.join(STRETCH_RECORD_FIELDS)}.",
        )

    stretch_id = _whole_number(record["stretch_id"], "stretch_id", label, minimum=1)
    start = _number(record["start_chainage_m"], "start_chainage_m", label)
    end = _number(record["end_chainage_m"], "end_chainage_m", label)
    points = _centreline_points(record["centreline_points"], label)
    width = _number(record["width_m"], "width_m", label)
    state = _state(record["state"], label)
    drone_id = _drone_id(record["drone_id"], label)
    trip = _optional_whole_number(record["trip"], "trip", label, minimum=1)

    if start < 0:
        raise ContractError(
            label,
            "start_chainage_m",
            f"must be 0 or more (metres from the route start), got {start}.",
        )
    if end <= start:
        raise ContractError(
            label,
            "end_chainage_m",
            f"must be greater than start_chainage_m ({start}), got {end}.",
        )
    if width <= 0:
        raise ContractError(label, "width_m", f"must be greater than 0, got {width}.")

    return Stretch(
        stretch_id=stretch_id,
        start_chainage_m=start,
        end_chainage_m=end,
        centreline_points=points,
        width_m=width,
        state=state,
        drone_id=drone_id,
        trip=trip,
    )


# --- The whole set sent by Person C at the start of a job -----------------------


def validate_stretch_records(records: object) -> tuple[Stretch, ...]:
    """Check the full list of stretch records for a new inspection job.

    This is the checking half of load_stretches. The storing half (saving
    the stretches in the ledger and writing an event for each) comes with
    the ledger in F8c.

    Checks, in order:
      1. records is a non-empty list or tuple (JSON arrays arrive as lists;
         Brain code and tests may pass tuples);
      2. every record is valid on its own (parse_stretch_record);
      3. every stretch is new: state "planned", no drone_id, no trip;
      4. no two stretches share a stretch_id;
      5. the stretches cover the route from chainage 0 with no gap and
         no overlap.

    Returns the stretches sorted by start chainage.
    Raises ContractError (one bad record) or StretchSetError (bad set).
    """
    if not isinstance(records, (list, tuple)):
        raise StretchSetError(
            f"Stretch records must be a list or tuple, got {type(records).__name__}."
        )
    if len(records) == 0:
        raise StretchSetError("Stretch records list is empty; a job needs at least one stretch.")

    stretches = [parse_stretch_record(record, index) for index, record in enumerate(records)]

    for index, stretch in enumerate(stretches):
        _check_new_stretch(stretch, index)

    _check_unique_ids(stretches)

    ordered = sorted(stretches, key=lambda s: s.start_chainage_m)
    _check_continuous(ordered)
    return tuple(ordered)


# --- Helpers: one small check each ------------------------------------------------


def _record_label(record: object, index: Optional[int]) -> str:
    """Build "stretch record #3 (stretch_id 4)" for error messages."""
    label = "stretch record" if index is None else f"stretch record #{index}"
    if isinstance(record, Mapping) and "stretch_id" in record:
        label += f" (stretch_id {record['stretch_id']!r})"
    return label


def _number(value: object, field: str, label: str) -> float:
    """A real number (int or float). Not text, not True/False, not NaN or infinity."""
    # bool is checked first because Python treats True as the number 1.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(
            label, field, f"must be a number, got {type(value).__name__} {value!r}."
        )
    # Convert first: a whole number too big for a float (e.g. a 400-digit
    # number from json.loads) raises OverflowError, which must become a
    # ContractError like every other bad input.
    try:
        number = float(value)
    except OverflowError:
        raise ContractError(label, field, "is too large to be a valid number.") from None
    if not math.isfinite(number):
        raise ContractError(label, field, f"must be a finite number, got {value!r}.")
    return number


def _whole_number(value: object, field: str, label: str, minimum: int) -> int:
    """A whole number of at least `minimum`. 3.0 and "3" are rejected as the wrong type."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError(
            label, field, f"must be a whole number, got {type(value).__name__} {value!r}."
        )
    if value < minimum:
        raise ContractError(label, field, f"must be {minimum} or more, got {value}.")
    return value


def _optional_whole_number(
    value: object, field: str, label: str, minimum: int
) -> Optional[int]:
    """Either None (JSON null) or a whole number of at least `minimum`."""
    if value is None:
        return None
    return _whole_number(value, field, label, minimum)


def _drone_id(value: object, label: str) -> Optional[int]:
    """None, or the drone's MAVLink system ID as a whole number of 0 or more.

    Text such as "drone-2" is rejected: the readable drone name belongs in
    A's drone list (F3), not in contracts. No upper limit is applied, as
    the team has not set one (open point).
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError(
            label,
            "drone_id",
            f"must be null or a whole number (MAVLink system ID), "
            f"got {type(value).__name__} {value!r}.",
        )
    if value < 0:
        raise ContractError(label, "drone_id", f"must be 0 or more, got {value}.")
    return value


def _state(value: object, label: str) -> StretchState:
    """One of the seven ledger states, spelled exactly."""
    try:
        return parse_state(value)
    except UnknownStateError as error:
        raise ContractError(label, "state", str(error)) from error


def _centreline_points(value: object, label: str) -> tuple[tuple[float, float], ...]:
    """A list or tuple of at least two [latitude, longitude] pairs in decimal degrees.

    Each pair must itself be a list or tuple of exactly two numbers. Other
    sequence types (range, bytearray, ...) are rejected, so nothing but real
    coordinate data can become a point.
    """
    field = "centreline_points"
    if not isinstance(value, (list, tuple)):
        raise ContractError(
            label,
            field,
            f"must be a list or tuple of [latitude, longitude] pairs, got {type(value).__name__}.",
        )
    if len(value) < 2:
        raise ContractError(
            label, field, f"must have at least 2 points to form a line, got {len(value)}."
        )

    points = []
    for position, point in enumerate(value):
        where = f"{field}[{position}]"
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ContractError(
                label, where, f"must be a [latitude, longitude] pair, got {point!r}."
            )
        lat = _number(point[0], f"{where} latitude", label)
        lon = _number(point[1], f"{where} longitude", label)
        if not LATITUDE_RANGE[0] <= lat <= LATITUDE_RANGE[1]:
            raise ContractError(
                label, where, f"latitude must be between -90 and 90, got {lat}."
            )
        if not LONGITUDE_RANGE[0] <= lon <= LONGITUDE_RANGE[1]:
            raise ContractError(
                label, where, f"longitude must be between -180 and 180, got {lon}."
            )
        points.append((lat, lon))
    return tuple(points)


def _check_new_stretch(stretch: Stretch, index: int) -> None:
    """A stretch arriving from route cutting (F2) has not been planned or flown yet."""
    label = f"stretch record #{index} (stretch_id {stretch.stretch_id})"
    if stretch.state is not StretchState.PLANNED:
        raise ContractError(
            label,
            "state",
            f"must be 'planned' when a job's stretches are loaded, got "
            f"{stretch.state.value!r}. Later states are reached only through the ledger.",
        )
    if stretch.drone_id is not None:
        raise ContractError(
            label, "drone_id", f"must be null for a new stretch, got {stretch.drone_id!r}."
        )
    if stretch.trip is not None:
        raise ContractError(
            label, "trip", f"must be null for a new stretch, got {stretch.trip!r}."
        )


def _check_unique_ids(stretches: list[Stretch]) -> None:
    seen: set[int] = set()
    duplicates: set[int] = set()
    for stretch in stretches:
        if stretch.stretch_id in seen:
            duplicates.add(stretch.stretch_id)
        seen.add(stretch.stretch_id)
    if duplicates:
        listed = ", ".join(str(d) for d in sorted(duplicates))
        raise StretchSetError(f"Duplicate stretch_id(s): {listed}. Each stretch needs its own number.")


def _check_continuous(ordered: list[Stretch]) -> None:
    """The route must start at chainage 0 and be covered with no gap or overlap.

    Comparison is exact. A tolerance would be a tunable number, which
    belongs in settings (F15) and needs team agreement (open point).
    """
    first = ordered[0]
    if first.start_chainage_m != 0:
        raise StretchSetError(
            f"The first stretch (stretch_id {first.stretch_id}) starts at chainage "
            f"{first.start_chainage_m} m; chainage is measured from the route start, "
            f"so it must start at 0 m."
        )
    for previous, current in zip(ordered, ordered[1:]):
        if current.start_chainage_m > previous.end_chainage_m:
            raise StretchSetError(
                f"Gap in the route: stretch_id {previous.stretch_id} ends at "
                f"{previous.end_chainage_m} m but stretch_id {current.stretch_id} starts at "
                f"{current.start_chainage_m} m."
            )
        if current.start_chainage_m < previous.end_chainage_m:
            raise StretchSetError(
                f"Overlap in the route: stretch_id {previous.stretch_id} ends at "
                f"{previous.end_chainage_m} m but stretch_id {current.stretch_id} starts at "
                f"{current.start_chainage_m} m."
            )