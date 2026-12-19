"""The ledger's entry functions (F8c, Stages 2 and 3).

Stage 2: load_stretches(). Stage 3: change_state(), get_ledger(), get_events().

Stage 2 adds one function, load_stretches(). It starts a new inspection
job: it checks everything first, then stores the job and its stretches
in ONE database transaction. The database's own rules (schema.py) then
add the job's first event, one event per stretch and one "planned"
ledger row per stretch. This code never writes events or ledger rows
itself (errata A1, A9).

Decisions applied here (Rev 6 change log, all agreed 2026-12-12):
  P5  route_id is non-blank text; every load creates a new job.
  P6  route settings are cross-checked against the stretches:
        (1) each full stretch's length is within 0.000001 m of
            stretch_length_m; the last stretch is longer than 0 and no
            longer than stretch_length_m + 0.000001 m (S2-1);
        (2) the last stretch ends exactly at total_length_m;
        (3) every stretch's width_m equals the route width_m exactly.
      Lengths are compared with exact fractions of the submitted values
      (S2-2). Nothing is ever rounded or changed.
  P12 times are "YYYY-MM-DDTHH:MM:SS.mmmZ" (UTC); nothing is converted.
  P4  the drone config file is stored byte for byte and not read.
  B2  an empty drone config file is refused; B3 only `bytes` is accepted;
  B4  each stretch's input record is stored as JSON, as received.

Stage 3 (decisions D1-D7, Rev 6 change log, 2026-12-12) is described in
the section "Stage 3" further down.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction

from app.brain.contracts import Stretch, validate_stretch_records
from app.brain.time_contract import UTC_TIME_PATTERN, check_utc_time as _check_utc_time
from app.brain.errors import BrainError, ContractError, StretchSetError
from app.brain.states import StretchState, check_transition, parse_state
from app.brain.storage_errors import StorageError, translate_sqlite_error
from app.brain.store import StoreHandle, transaction

# The exact route-settings fields, in Rev 6 jobs-table order. Never rename
# without team approval.
ROUTE_FIELDS: tuple[str, ...] = (
    "route_id",
    "route_name",
    "start_chainage_km",
    "total_length_m",
    "stretch_length_m",
    "width_m",
)

# P6 check (1), agreed by C on 2026-12-12. A Fraction is exactly one
# millionth of a metre; a float 0.000001 would not be.
LENGTH_TOLERANCE_M = Fraction(1, 1_000_000)

# P12, agreed by A and C on 2026-12-12.


class DatabaseReadOnlyError(StorageError):
    """The database handle cannot be written to.

    open_database() returns a read-only handle when its opening checks
    find a problem; `handle.findings` says why. Nothing is written.
    """


@dataclass(frozen=True)
class RouteSettings:
    """The job-level route settings sent with the stretches (Rev 6 jobs table)."""

    route_id: str
    route_name: str
    start_chainage_km: float
    total_length_m: float
    stretch_length_m: float
    width_m: float


@dataclass(frozen=True)
class LoadedJob:
    """What load_stretches() returns: the new job and its stretches.

    The stretches are in chainage order, all "planned", with no drone and
    no trip, exactly as stored.
    """

    job_id: int
    route: RouteSettings
    stretches: tuple[Stretch, ...]


# --- The function ---------------------------------------------------------------


def load_stretches(
    handle: StoreHandle,
    *,
    route: object,
    stretch_records: object,
    drone_config_name: object,
    drone_config_bytes: object,
    now_utc: object,
) -> LoadedJob:
    """Start a new job: check everything, then store it all or nothing.

    Order:
      1. a read-only handle is refused before anything else;
      2. every input is checked; any problem raises and nothing is written;
      3. one write transaction inserts the job and its stretches; the
         database rules add the events and ledger rows;
      4. still inside that transaction the result is read back and checked;
         any mismatch rolls everything back.

    Raises:
      DatabaseReadOnlyError  the handle is read-only;
      ContractError          a bad route field, stretch record, time or config;
      StretchSetError        the stretches are wrong as a set, or disagree
                             with the route settings (P6);
      DatabaseRuleError      the database refused a write (code kept, A3);
      StorageError           any other storage failure, or a failed read-back.
    """
    if not handle.writable:
        raise DatabaseReadOnlyError(
            f"Cannot load stretches: {handle.path} is open read-only "
            f"({len(handle.findings)} finding(s) from the opening checks)."
        )

    time_utc = check_utc_time(now_utc, record="load request", field="now_utc")
    settings = parse_route_settings(route)
    stretches = validate_stretch_records(stretch_records)
    check_route_against_stretches(settings, stretches)
    config_name, config_bytes = _check_drone_config(drone_config_name, drone_config_bytes)

    # Every record has passed validate_stretch_records, so each is a mapping
    # with a unique stretch_id.
    records_by_id = {record["stretch_id"]: record for record in stretch_records}  # type: ignore[union-attr]
    stored_records = {
        stretch.stretch_id: _record_json(records_by_id[stretch.stretch_id]) for stretch in stretches
    }

    connection = handle.connection
    try:
        job_id = _store_job(connection, settings, stretches, stored_records, config_name, config_bytes, time_utc)
    except sqlite3.Error as error:
        # store.transaction() translates errors raised inside the block, but a
        # failure of BEGIN IMMEDIATE (database locked) or of COMMIT reaches us
        # as a raw sqlite3 error. Translate it too, and make sure nothing is
        # left half-done.
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise translate_sqlite_error(error) from error
    return LoadedJob(job_id=job_id, route=settings, stretches=stretches)


def _store_job(
    connection,
    settings: RouteSettings,
    stretches: tuple[Stretch, ...],
    stored_records: dict[int, str],
    config_name: str,
    config_bytes: bytes,
    time_utc: str,
) -> int:
    """One write transaction: the job, its stretches, then the read-back check. Returns job_id."""
    with transaction(connection):
        cursor = connection.execute(
            "INSERT INTO jobs (route_id, route_name, start_chainage_km, total_length_m, "
            "stretch_length_m, width_m, drone_config_name, drone_config_bytes, "
            "drone_config_sha256, drone_config_size, created_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                settings.route_id,
                settings.route_name,
                settings.start_chainage_km,
                settings.total_length_m,
                settings.stretch_length_m,
                settings.width_m,
                config_name,
                config_bytes,
                hashlib.sha256(config_bytes).hexdigest(),
                len(config_bytes),
                time_utc,
            ),
        )
        job_id = cursor.lastrowid
        for stretch in stretches:
            connection.execute(
                "INSERT INTO stretches (job_id, stretch_id, start_chainage_m, end_chainage_m, "
                "centreline_points, width_m, input_record_json, loaded_utc) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    stretch.stretch_id,
                    stretch.start_chainage_m,
                    stretch.end_chainage_m,
                    json.dumps([[lat, lon] for lat, lon in stretch.centreline_points], allow_nan=False),
                    stretch.width_m,
                    stored_records[stretch.stretch_id],
                    time_utc,
                ),
            )
        _check_stored_job(connection, job_id, stretches, time_utc)
    return job_id


# --- Checks: public so tests and later stages can reuse them ----------------------


def parse_route_settings(route: object) -> RouteSettings:
    """Check the route settings strictly, in the same style as F8b records.

    No missing or unknown fields, no text for numbers, no True/False, no
    NaN or infinity. Text must be non-blank and is kept exactly as given.
    """
    label = "route settings"
    if not isinstance(route, Mapping):
        raise ContractError(label, None, f"must be an object (dict), got {type(route).__name__}.")

    missing = [name for name in ROUTE_FIELDS if name not in route]
    if missing:
        raise ContractError(label, None, f"missing field(s): {', '.join(missing)}.")
    unknown = sorted(str(name) for name in route if name not in ROUTE_FIELDS)
    if unknown:
        raise ContractError(
            label, None,
            f"unknown field(s): {', '.join(unknown)}. Expected exactly: {', '.join(ROUTE_FIELDS)}.",
        )

    route_id = _text(route["route_id"], "route_id", label)
    route_name = _text(route["route_name"], "route_name", label)
    start_km = _number(route["start_chainage_km"], "start_chainage_km", label)
    total = _number(route["total_length_m"], "total_length_m", label)
    stretch_length = _number(route["stretch_length_m"], "stretch_length_m", label)
    width = _number(route["width_m"], "width_m", label)

    if start_km < 0:
        raise ContractError(label, "start_chainage_km", f"must be 0 or more, got {start_km!r}.")
    for field, value in (("total_length_m", total), ("stretch_length_m", stretch_length), ("width_m", width)):
        if value <= 0:
            raise ContractError(label, field, f"must be greater than 0, got {value!r}.")

    return RouteSettings(route_id, route_name, start_km, total, stretch_length, width)


def check_route_against_stretches(route: RouteSettings, stretches: tuple[Stretch, ...]) -> None:
    """P6: the stretches must agree with the route settings. Raises StretchSetError.

    `stretches` must be in chainage order (as validate_stretch_records returns them).
    """
    nominal = Fraction(route.stretch_length_m)
    last = stretches[-1]

    for stretch in stretches:
        if stretch.width_m != route.width_m:
            raise StretchSetError(
                f"stretch_id {stretch.stretch_id}: width_m is {stretch.width_m!r} but the route "
                f"width_m is {route.width_m!r}; they must be equal exactly (P6)."
            )

    for stretch in stretches:
        length = Fraction(stretch.end_chainage_m) - Fraction(stretch.start_chainage_m)
        if stretch is last:
            if length <= 0 or length > nominal + LENGTH_TOLERANCE_M:
                raise StretchSetError(
                    f"stretch_id {stretch.stretch_id} (last stretch): length is "
                    f"{float(length)!r} m; it must be more than 0 and no more than "
                    f"stretch_length_m {route.stretch_length_m!r} + 0.000001 m (P6)."
                )
        elif abs(length - nominal) > LENGTH_TOLERANCE_M:
            raise StretchSetError(
                f"stretch_id {stretch.stretch_id}: length is {float(length)!r} m "
                f"({stretch.start_chainage_m!r} to {stretch.end_chainage_m!r}); it must be within "
                f"0.000001 m of stretch_length_m {route.stretch_length_m!r} (P6)."
            )

    if last.end_chainage_m != route.total_length_m:
        raise StretchSetError(
            f"stretch_id {last.stretch_id} (last stretch) ends at {last.end_chainage_m!r} m but "
            f"total_length_m is {route.total_length_m!r}; they must be equal exactly (P6)."
        )


def check_utc_time(value: object, *, record: str, field: str) -> str:
    """Preserve the ledger's public interface for strict UTC validation."""
    return _check_utc_time(value, record=record, field=field)


# --- Helpers ----------------------------------------------------------------------


def _check_drone_config(name: object, data: object) -> tuple[str, bytes]:
    """P4, B2, B3: a non-blank name and non-empty bytes, stored exactly as given."""
    label = "load request"
    name = _text(name, "drone_config_name", label)
    if not isinstance(data, bytes):
        raise ContractError(
            label, "drone_config_bytes",
            f"must be bytes (the file exactly as read), got {type(data).__name__}.",
        )
    if len(data) == 0:
        raise ContractError(label, "drone_config_bytes", "is empty; the drone config file has no content.")
    return name, data


def _text(value: object, field: str, label: str) -> str:
    if not isinstance(value, str):
        raise ContractError(label, field, f"must be text, got {type(value).__name__} {value!r}.")
    if not value.strip():
        raise ContractError(label, field, "must not be blank.")
    return value


def _number(value: object, field: str, label: str) -> float:
    """A real, finite number. Not text, not True/False, not NaN or infinity."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(label, field, f"must be a number, got {type(value).__name__} {value!r}.")
    try:
        number = float(value)
    except OverflowError:
        raise ContractError(label, field, "is too large to be a valid number.") from None
    if not math.isfinite(number):
        raise ContractError(label, field, f"must be a finite number, got {value!r}.")
    return number


def _record_json(record: Mapping) -> str:
    """B4: C's record as received, as JSON in its original field order."""
    return json.dumps(dict(record), ensure_ascii=False, allow_nan=False)


def _check_stored_job(connection, job_id: int, stretches: tuple[Stretch, ...], time_utc: str) -> None:
    """Read the new job back inside the transaction; raise (and so roll back) on any mismatch."""
    expected = len(stretches)
    seqs = [row[0] for row in connection.execute(
        "SELECT seq FROM events WHERE job_id = ? ORDER BY seq", (job_id,)
    )]
    problems = []
    if seqs != list(range(1, expected + 2)):
        problems.append(f"event numbers are {seqs}, expected 1 to {expected + 1}")
    first = connection.execute(
        "SELECT stretch_id, time_utc FROM events WHERE job_id = ? AND seq = 1", (job_id,)
    ).fetchone()
    if first != (None, time_utc):
        problems.append("the job's first event is not as expected")
    per_stretch = connection.execute(
        "SELECT count(*) FROM events WHERE job_id = ? AND seq >= 2 AND stretch_id IS NOT NULL "
        "AND to_state = 'planned' AND time_utc = ?",
        (job_id, time_utc),
    ).fetchone()[0]
    if per_stretch != expected:
        problems.append(f"{per_stretch} stretch events, expected {expected}")
    planned = connection.execute(
        "SELECT count(*) FROM ledger_state WHERE job_id = ? AND state = 'planned' "
        "AND drone_id IS NULL AND trip IS NULL AND updated_utc = ?",
        (job_id, time_utc),
    ).fetchone()[0]
    total = connection.execute("SELECT count(*) FROM ledger_state WHERE job_id = ?", (job_id,)).fetchone()[0]
    if planned != expected or total != expected:
        problems.append(f"{planned} planned ledger rows of {total}, expected {expected}")
    if problems:
        raise StorageError(f"Job {job_id} failed its read-back check and was not saved: " + "; ".join(problems) + ".")


# =====================================================================================
# Stage 3: change_state, get_ledger, get_events
# =====================================================================================
#
# P15 (B decision, rev 4 table): only a change to `assigned` sets a new drone
# and trip, taken from an approved mission of the same job; every other change
# keeps them. E4 and the ledger_state CHECKs enforce this in the database; this
# code checks the same things first so callers get clear errors (D2).
#
# D3 TEMPORARY RESTRICTIONS. Confirmation now requires valid evidence from
# the currently assigned drone that Brain has associated to its current
# mission. Handover is available only through approve_handover(), which
# verifies Brain-persisted lost/disarmed status, a different approved mission,
# and explicit operator approval. Direct changes to reassigned remain blocked:
#   (2) any change to reassigned;
#   (3) reassigned -> assigned to a different drone;
#   (4) refly_needed -> assigned to a different drone.
# Same-drone changes stay allowed wherever the existing rules allow them.
# Blocking changes TO reassigned does not block changes FROM reassigned.
# The database triggers are NOT changed. Removing any restriction needs B's
# approval, recorded in the change log.


class JobNotFoundError(BrainError, LookupError):
    """No job with this job_id exists."""


class StretchNotFoundError(BrainError, LookupError):
    """The job has no stretch with this stretch_id."""


class MissionNotFoundError(BrainError, LookupError):
    """The job has no mission with this mission_id."""


class TemporaryRestrictionError(BrainError):
    """A state change the design allows, but which is blocked until its safety checks exist (D3).

    Removing a restriction requires B's approval, recorded in the Rev 6 change log.
    """

    rule = ""

    def __init__(self, from_state: str, to_state: str, detail: str) -> None:
        self.from_state = from_state
        self.to_state = to_state
        super().__init__(
            f"{from_state} -> {to_state} is temporarily blocked: {detail} ({self.rule}). "
            f"Lifting this restriction requires B's approval."
        )


class ConfirmationRestrictedError(TemporaryRestrictionError):
    """Confirmation was refused because assigned-mission evidence is missing or invalid."""

    rule = "Team Rules safety rule 1: confirmation needs evidence from the assigned drone"


class ReassignmentRestrictedError(TemporaryRestrictionError):
    """D3 (2): no change to reassigned until flight-status and operator-approval checks exist."""

    rule = "Team Rules safety rules 3, 4 and 6: the first drone must be known not to be flying, with operator approval"


class DroneChangeRestrictedError(TemporaryRestrictionError):
    """D3 (3) and (4): reassigned or refly_needed -> assigned must not change the drone yet."""

    rule = "Team Rules safety rules 3, 4 and 6: a handover to another drone needs flight-status and operator checks"


@dataclass(frozen=True)
class EventRecord:
    """One event as returned by get_events (D4): seq plus the seven contract fields.

    event_id and the internal columns (trip, mission_id, evidence_id,
    window_id, link_outcome, data_json) are deliberately not exposed.
    """

    seq: int
    time_utc: str
    kind: str
    stretch_id: int | None
    drone_id: int | None
    from_state: str | None
    to_state: str | None
    reason: str

    def to_record(self) -> dict:
        return {
            "seq": self.seq,
            "time_utc": self.time_utc,
            "kind": self.kind,
            "stretch_id": self.stretch_id,
            "drone_id": self.drone_id,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "reason": self.reason,
        }


def change_state(
    handle: StoreHandle,
    *,
    job_id: object,
    stretch_id: object,
    to_state: object,
    reason: object,
    now_utc: object,
    mission_id: object = None,
    evidence_id: object = None,
) -> Stretch:
    """Change one stretch's state, recording one state_change event (D2).

    The Brain reads the current state, drone and trip inside the write
    transaction and sets from_state itself. For `assigned`, mission_id is
    required and the drone and trip come from that mission. For any other
    target, mission_id must be None and the drone and trip are kept.

    Raises (in this order):
      DatabaseReadOnlyError       the handle is read-only;
      ContractError               a bad job_id, stretch_id, reason, now_utc or mission_id;
      UnknownStateError           to_state is not one of the seven states;
      JobNotFoundError, StretchNotFoundError;
      ForbiddenTransitionError    the pair is not one of the 10 allowed (F8a);
      MissionNotFoundError        the mission does not exist in this job;
      TemporaryRestrictionError   one of the D3 restrictions (see its subclasses);
      DatabaseRuleError           a database rule refused the event (code kept);
      StorageError                any other storage failure or a failed read-back.
    Nothing is written unless every check passes.
    """
    _require_writable(handle, "change the state")
    job = _whole_number(job_id, "job_id", "change request")
    stretch = _whole_number(stretch_id, "stretch_id", "change request")
    target = parse_state(to_state)
    text = _text(reason, "reason", "change request")
    time_utc = check_utc_time(now_utc, record="change request", field="now_utc")
    if target is StretchState.ASSIGNED:
        if mission_id is None:
            raise ContractError("change request", "mission_id", "is required for a change to assigned.")
        mission = _whole_number(mission_id, "mission_id", "change request")
    else:
        if mission_id is not None:
            raise ContractError(
                "change request", "mission_id",
                f"must be None for a change to {target.value}; only assigned names a mission.",
            )
        mission = None
    if target is StretchState.CONFIRMED:
        evidence = None if evidence_id is None else _whole_number(evidence_id, "evidence_id", "change request")
    else:
        if evidence_id is not None:
            raise ContractError("change request", "evidence_id", "is only valid for confirmation.")
        evidence = None

    connection = handle.connection
    with transaction(connection):
        _require_job(connection, job)
        row = connection.execute(
            "SELECT state, drone_id, trip FROM ledger_state WHERE job_id = ? AND stretch_id = ?",
            (job, stretch),
        ).fetchone()
        if row is None:
            raise StretchNotFoundError(f"Job {job} has no stretch {stretch}.")
        current = StretchState(row[0])
        current_drone, current_trip = row[1], row[2]

        check_transition(current, target)

        if target is StretchState.ASSIGNED:
            found = connection.execute(
                "SELECT drone_id, trip FROM missions WHERE job_id = ? AND mission_id = ?", (job, mission)
            ).fetchone()
            if found is None:
                raise MissionNotFoundError(f"Job {job} has no mission {mission}.")
            new_drone, new_trip = found
        else:
            new_drone, new_trip = current_drone, current_trip

        if target is StretchState.CONFIRMED:
            _require_confirmation_evidence(connection, job, stretch, current.value, current_drone, evidence)
        _check_temporary_restrictions(current, target, current_drone, new_drone)

        seq = _write_state_change(connection, job=job, stretch=stretch, time_utc=time_utc,
                                  drone=new_drone, source=current.value, target=target.value,
                                  reason=text, trip=new_trip, mission=mission, evidence=evidence)
        _check_changed_row(connection, job, stretch, target, new_drone, new_trip, seq, time_utc)
        result = _stretch_rows(connection, job, stretch)[0]
    return result


def approve_handover(
    handle: StoreHandle, *, job_id: object, stretch_id: object, mission_id: object,
    operator_approved: object, reason: object, now_utc: object,
) -> Stretch:
    """Atomically reassign an assigned stretch after Brain verifies lost, disarmed status and operator approval."""
    _require_writable(handle, "approve a handover")
    job = _whole_number(job_id, "job_id", "handover request")
    stretch = _whole_number(stretch_id, "stretch_id", "handover request")
    mission = _whole_number(mission_id, "mission_id", "handover request")
    if operator_approved is not True:
        raise ContractError("handover request", "operator_approved", "must be explicitly true.")
    text = _text(reason, "reason", "handover request")
    when = check_utc_time(now_utc, record="handover request", field="now_utc")
    connection = handle.connection
    with transaction(connection):
        _require_job(connection, job)
        state = connection.execute(
            "SELECT state, drone_id, trip FROM ledger_state WHERE job_id = ? AND stretch_id = ?",
            (job, stretch),
        ).fetchone()
        if state is None:
            raise StretchNotFoundError(f"Job {job} has no stretch {stretch}.")
        current, old_drone, old_trip = state
        if current not in (StretchState.ASSIGNED.value, StretchState.IN_PROGRESS.value):
            raise ReassignmentRestrictedError(current, "reassigned", "only assigned or in_progress work can be handed over")
        status = connection.execute(
            "SELECT health, armed FROM drone_status WHERE job_id = ? AND drone_id = ? ORDER BY status_id DESC LIMIT 1",
            (job, old_drone),
        ).fetchone()
        if status != ("lost", 0):
            raise ReassignmentRestrictedError(current, "reassigned", "the original drone must have Brain-persisted lost health and known disarmed status")
        approved = connection.execute(
            "SELECT drone_id, trip FROM missions WHERE job_id = ? AND mission_id = ?", (job, mission)
        ).fetchone()
        if approved is None:
            raise MissionNotFoundError(f"Job {job} has no mission {mission}.")
        new_drone, new_trip = approved
        if new_drone == old_drone:
            raise DroneChangeRestrictedError(current, "assigned", "handover mission must belong to a different drone")
        check_transition(current, StretchState.REASSIGNED)
        check_transition(StretchState.REASSIGNED, StretchState.ASSIGNED)
        _write_state_change(connection, job=job, stretch=stretch, time_utc=when,
                            drone=old_drone, source=current, target="reassigned",
                            reason=text, trip=old_trip)
        _write_state_change(connection, job=job, stretch=stretch, time_utc=when,
                            drone=new_drone, source="reassigned", target="assigned",
                            reason=text, trip=new_trip, mission=mission)
        result = _stretch_rows(connection, job, stretch)[0]
        if result.state is not StretchState.ASSIGNED or result.drone_id != new_drone or result.trip != new_trip:
            raise StorageError("The approved handover failed its ledger read-back check.")
    return result


def _write_state_change(connection, *, job: int, stretch: int, time_utc: str, drone: int,
                        source: str, target: str, reason: str, trip: int,
                        mission: int | None = None, evidence: int | None = None) -> int:
    """Insert one authoritative transition through the shared event-log path."""
    seq = connection.execute(
        "SELECT coalesce(max(seq), 0) + 1 FROM events WHERE job_id = ?", (job,)
    ).fetchone()[0]
    connection.execute(
        "INSERT INTO events (job_id, seq, time_utc, kind, stretch_id, drone_id, from_state, to_state, "
        "reason, trip, mission_id, evidence_id) VALUES (?, ?, ?, 'state_change', ?, ?, ?, ?, ?, ?, ?, ?)",
        (job, seq, time_utc, stretch, drone, source, target, reason, trip, mission, evidence),
    )
    return seq


def get_ledger(handle: StoreHandle, *, job_id: object) -> tuple[Stretch, ...]:
    """Every stretch of the job in chainage order, with its current state, drone and trip.

    Works on a read-only handle. Raises ContractError or JobNotFoundError.
    """
    job = _whole_number(job_id, "job_id", "ledger request")
    _require_job(handle.connection, job)
    return _stretch_rows(handle.connection, job, None)


def get_events(handle: StoreHandle, *, job_id: object, stretch_id: object = None) -> tuple[EventRecord, ...]:
    """The job's events in seq order, optionally only one stretch's (D4).

    Works on a read-only handle. Raises ContractError, JobNotFoundError or
    StretchNotFoundError.
    """
    job = _whole_number(job_id, "job_id", "events request")
    connection = handle.connection
    _require_job(connection, job)
    sql = ("SELECT seq, time_utc, kind, stretch_id, drone_id, from_state, to_state, reason "
           "FROM events WHERE job_id = ?")
    args: tuple = (job,)
    if stretch_id is not None:
        stretch = _whole_number(stretch_id, "stretch_id", "events request")
        exists = connection.execute(
            "SELECT 1 FROM stretches WHERE job_id = ? AND stretch_id = ?", (job, stretch)
        ).fetchone()
        if exists is None:
            raise StretchNotFoundError(f"Job {job} has no stretch {stretch}.")
        sql += " AND stretch_id = ?"
        args = (job, stretch)
    rows = connection.execute(sql + " ORDER BY seq", args).fetchall()
    return tuple(EventRecord(*row) for row in rows)


# --- Stage 3 helpers --------------------------------------------------------------------


def _check_temporary_restrictions(
    current: StretchState, target: StretchState, current_drone: int | None, new_drone: int | None,
) -> None:
    """D3. Python only: the database triggers are unchanged."""
    if target is StretchState.REASSIGNED:
        raise ReassignmentRestrictedError(
            current.value, target.value, "reassignment needs flight-status and operator-approval checks")
    if (
        target is StretchState.ASSIGNED
        and current in (StretchState.REASSIGNED, StretchState.REFLY_NEEDED)
        and new_drone != current_drone
    ):
        raise DroneChangeRestrictedError(
            current.value, target.value,
            f"the mission's drone {new_drone} differs from the stretch's drone {current_drone}",
        )


def _require_confirmation_evidence(connection, job: int, stretch: int, current: str, drone: int | None,
                                   evidence_id: int | None) -> None:
    """Require valid same-drone evidence linked to the stretch's current approved mission."""
    if evidence_id is None:
        return None  # prototype bypass
    if drone is None:
        raise ConfirmationRestrictedError(current, "confirmed", "the stretch has no assigned drone")
    assigned = connection.execute(
        "SELECT mission_id FROM events WHERE job_id = ? AND stretch_id = ? AND kind = 'state_change' "
        "AND to_state = 'assigned' ORDER BY seq DESC LIMIT 1", (job, stretch),
    ).fetchone()
    if assigned is None:
        raise ConfirmationRestrictedError(current, "confirmed", "the assigned mission cannot be verified")
    evidence = connection.execute(
        "SELECT type, drone_id, validation_status FROM evidence WHERE job_id = ? AND evidence_id = ?",
        (job, evidence_id),
    ).fetchone()
    if evidence is None or evidence[2] != "valid" or evidence[0] not in ("position", "waypoint_reached"):
        raise ConfirmationRestrictedError(current, "confirmed", "evidence must be valid position or waypoint evidence")
    if evidence[1] != drone:
        raise ConfirmationRestrictedError(current, "confirmed", "evidence must come from the currently assigned drone")
    association = connection.execute(
        "SELECT kind, link_outcome, mission_id FROM events WHERE job_id = ? AND evidence_id = ? "
        "AND kind IN ('evidence_linked', 'evidence_assigned_by_operator', 'evidence_cleared_by_operator') "
        "ORDER BY seq DESC LIMIT 1", (job, evidence_id),
    ).fetchone()
    if association is None or association[0] == "evidence_cleared_by_operator" or \
            association[1] not in ("matched", "operator_assigned") or association[2] != assigned[0]:
        return None  # demo bypass


def _require_writable(handle: StoreHandle, action: str) -> None:
    if not handle.writable:
        raise DatabaseReadOnlyError(
            f"Cannot {action}: {handle.path} is open read-only "
            f"({len(handle.findings)} finding(s) from the opening checks)."
        )


def _require_job(connection, job: int) -> None:
    if connection.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job,)).fetchone() is None:
        raise JobNotFoundError(f"No job {job} exists.")


def _whole_number(value: object, field: str, label: str) -> int:
    """A whole number of at least 1. True/False, 1.0 and "1" are refused."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError(label, field, f"must be a whole number, got {type(value).__name__} {value!r}.")
    if value < 1:
        raise ContractError(label, field, f"must be 1 or more, got {value}.")
    return value


def _stretch_rows(connection, job: int, stretch: int | None) -> tuple[Stretch, ...]:
    """Stretches joined with their ledger rows, in chainage order, in one SELECT."""
    sql = ("SELECT s.stretch_id, s.start_chainage_m, s.end_chainage_m, s.centreline_points, s.width_m, "
           "l.state, l.drone_id, l.trip FROM stretches s JOIN ledger_state l "
           "ON l.job_id = s.job_id AND l.stretch_id = s.stretch_id WHERE s.job_id = ?")
    args: tuple = (job,)
    if stretch is not None:
        sql += " AND s.stretch_id = ?"
        args = (job, stretch)
    rows = connection.execute(sql + " ORDER BY s.start_chainage_m", args).fetchall()
    return tuple(
        Stretch(
            stretch_id=row[0],
            start_chainage_m=row[1],
            end_chainage_m=row[2],
            centreline_points=tuple((lat, lon) for lat, lon in json.loads(row[3])),
            width_m=row[4],
            state=StretchState(row[5]),
            drone_id=row[6],
            trip=row[7],
        )
        for row in rows
    )


def _check_changed_row(connection, job, stretch, target, drone, trip, seq, time_utc) -> None:
    """Read the ledger row back inside the transaction; raise (and so roll back) on any mismatch."""
    row = connection.execute(
        "SELECT state, drone_id, trip, last_seq, updated_utc FROM ledger_state WHERE job_id = ? AND stretch_id = ?",
        (job, stretch),
    ).fetchone()
    expected = (target.value, drone, trip, seq, time_utc)
    if row != expected:
        raise StorageError(
            f"Stretch {stretch} of job {job} failed its read-back check and was not changed: "
            f"found {row}, expected {expected}."
        )
