"""Replay, reconciliation and the two replay views (F8c stage 4).

Sources: rev 4 correction 8 (what replay reports), rev 5 fixes 1, 4, 5 and 6
(sequence findings, LINK_INCONSISTENT, the two views, read-only proof), Rev6
changes 4 and 5 (one read transaction; seq is the only order) and the Stage 4
decisions R1-R16 approved by B on 2026-12-13.

Three things are kept apart for every stretch:

  * recorded history (R): what the stretch's events say, as written. Every
    event for the stretch advances it, corrupt or not. Used to check the next
    event and to reconcile with the stored ledger.
  * trusted reconstruction (T): the state shown as supported. Only a clean
    event changes it, and only while the stretch has no local corruption and
    the event lies within the job's trusted_through_seq.
  * stored ledger (L): the ledger_state row. Never used to rebuild anything;
    only compared with R (LEDGER_MISMATCH).

Replay never writes. Every public function opens its own read-only connection
(mode=ro, query_only) and reads everything it needs inside one read
transaction; the computing is then done in plain Python.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping, Optional

from app.brain import schema, store
from app.brain.contracts import Stretch, parse_stretch_record
from app.brain.errors import BrainError, ContractError
from app.brain.ledger import UTC_TIME_PATTERN, JobNotFoundError, _whole_number, check_utc_time
from app.brain.states import StretchState, is_allowed
from app.brain.storage_errors import DatabaseRefusedError, StorageError, translate_sqlite_error

# R16: kind names come from the schema, so no Brain module spells the three
# trigger-generated kinds itself (Stage 1a guard).
JOB_CREATED, STRETCH_LOADED, STATE_CHANGE, MISSION_APPROVED = schema.STAGE_1B_EVENT_KINDS
WINDOW_KINDS = ("window_linked", "window_relinked_by_operator", "window_unlinked_by_operator")
AUTOMATIC_LINK = "evidence_linked"

CORRUPTION = "corruption"
WARNING = "warning"
# R3: the 13 replay codes. SCHEMA_ALTERED is an opening finding (R12), not one of these.
CORRUPTION_CODES = (
    "MISSING_LOAD", "DUPLICATE_LOAD", "DUPLICATE_CHANGE", "STATE_MISMATCH", "ILLEGAL_TRANSITION",
    "DRONE_TRIP_RULE", "BAD_INPUT_RECORD", "ORPHAN_STRETCH", "LEDGER_MISMATCH", "SEQUENCE_GAP",
    "FIRST_EVENT", "LINK_INCONSISTENT",
)
WARNING_CODES = ("TIME_ORDER",)
JOB_LEVEL_CODES = ("SEQUENCE_GAP", "FIRST_EVENT")
OPENING_CODE = "REPLAY_CORRUPTION"


# --- Errors (R1) --------------------------------------------------------------------------


class SeqOutOfRangeError(BrainError):
    """replay_to_seq was asked for an event number the job does not have (R9)."""


class ReplayOpenError(DatabaseRefusedError):
    """The read-only replay connection could not be opened. There is no fallback to write access."""


# --- Results ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReplayFinding:
    """One finding. job_id is always set; seq and stretch_id are None where no event or stretch applies (R4)."""

    code: str
    severity: str
    job_id: int
    seq: Optional[int]
    stretch_id: Optional[int]
    message: str


@dataclass(frozen=True)
class ReplayedStretch:
    """One stretch as replay sees it (R5, R6).

    `stretch` carries the trusted state (None if the stretch has no trusted
    load). The recorded_* fields are where the history as written ends.
    """

    stretch_id: int
    stretch: Optional[Stretch]
    trusted_last_seq: Optional[int]
    local_corruption_from_seq: Optional[int]
    recorded_state: Optional[StretchState]
    recorded_drone_id: Optional[int]
    recorded_trip: Optional[int]
    recorded_last_seq: Optional[int]
    state_trustworthy: bool


@dataclass(frozen=True)
class ReplayReport:
    """The rebuilt ledger and the findings for one job, up to one event."""

    job_id: int
    up_to_seq: int
    ledger: tuple[ReplayedStretch, ...]
    findings: tuple[ReplayFinding, ...]
    history_complete: bool
    trusted_through_seq: int
    label: str

    @property
    def job_findings(self) -> tuple[ReplayFinding, ...]:
        return tuple(f for f in self.findings if f.code in JOB_LEVEL_CODES)

    @property
    def has_corruption(self) -> bool:
        return any(f.severity == CORRUPTION for f in self.findings)


@dataclass(frozen=True)
class TimeView:
    """view_as_of_time: a labelled prefix of the authoritative order (rev 5 fix 5)."""

    as_of_utc: str
    stopped_at_seq: int
    earlier_timestamp_seqs: tuple[int, ...]
    warnings: tuple[ReplayFinding, ...]
    report: ReplayReport
    label: str


@dataclass(frozen=True)
class CheckedDatabase:
    """The result of open_checked_database (R13).

    replay_reports describe the checked snapshot only. changed_since_check is
    True if a commit by another connection became visible between the start
    of that snapshot and the start of the marker check; it says nothing about
    commits after the marker check.
    """

    handle: store.StoreHandle
    replay_reports: tuple[ReplayReport, ...]
    checked_marker: Mapping[int, int]
    changed_since_check: bool
    jobs_changed_since_check: tuple[int, ...]

    @property
    def writable(self) -> bool:
        return self.handle.writable


# --- Public functions -------------------------------------------------------------------------


def replay_to_seq(path: str | Path, *, job_id: object, seq: object, busy_timeout_ms: int) -> ReplayReport:
    """The authoritative history of a job, events 1 to seq (rev 5 fix 5). No reconciliation."""
    job = _whole_number(job_id, "job_id", "replay request")
    target = _seq_value(seq)
    data = _snapshot_one_job(path, job, busy_timeout_ms)
    last = _last_seq(data)
    if target > last:
        raise SeqOutOfRangeError(f"Job {job} has events up to {last}; event {target} does not exist.")
    return _replay(job, data, target)


def reconcile_job(path: str | Path, *, job_id: object, busy_timeout_ms: int) -> ReplayReport:
    """Full replay of a job plus reconciliation with the stored ledger (R8)."""
    job = _whole_number(job_id, "job_id", "replay request")
    data = _snapshot_one_job(path, job, busy_timeout_ms)
    return _reconcile(job, data)


def view_as_of_time(path: str | Path, *, job_id: object, as_of_utc: object, busy_timeout_ms: int) -> TimeView:
    """The longest prefix of the seq order whose recorded times are all <= as_of_utc (rev 5 fix 5).

    Event times are when the Brain recorded something, never evidence times.
    An event whose time cannot be read stops the view and is reported (R10).
    """
    job = _whole_number(job_id, "job_id", "time view request")
    limit_text = check_utc_time(as_of_utc, record="time view request", field="as_of_utc")
    limit = _parse_time(limit_text)
    data = _snapshot_one_job(path, job, busy_timeout_ms)

    stopped_at = 0
    stop_index = len(data.events)
    warnings: list[ReplayFinding] = []
    for index, event in enumerate(data.events):
        when = _parse_time(event.time_utc)
        if when is None:
            warnings.append(_finding("TIME_ORDER", job, event.seq, event.stretch_id,
                                     f"Event {event.seq}'s time {event.time_utc!r} cannot be read; "
                                     "the view stops before it."))
            stop_index = index
            break
        if when > limit:
            stop_index = index
            break
        stopped_at = event.seq

    earlier = []
    for event in data.events[stop_index:]:
        when = _parse_time(event.time_utc)
        if event.seq > stopped_at and when is not None and when <= limit:
            earlier.append(event.seq)
    if earlier:
        warnings.append(_finding("TIME_ORDER", job, earlier[0], None,
                                 f"{len(earlier)} later event(s) have times at or before {limit_text}: "
                                 f"seq {', '.join(map(str, earlier))}."))

    label = f"As of {limit_text} (by recorded clock)"
    if earlier:
        label += f"; {len(earlier)} later events have earlier timestamps"
    return TimeView(limit_text, stopped_at, tuple(earlier), tuple(warnings), _replay(job, data, stopped_at), label)


def open_checked_database(path: str | Path, *, busy_timeout_ms: int) -> CheckedDatabase:
    """Open the database and reconcile every job from one snapshot (R13).

    Any corruption finding in any job gives a new read-only handle. A
    writable handle is returned only if the decision was taken while the
    write lock was held and the lock was then released by ROLLBACK.
    """
    opened = store.open_database(path, busy_timeout_ms=busy_timeout_ms)
    if opened.writable:
        return _open_from_writer(opened, busy_timeout_ms)
    return _open_from_read_only(opened, busy_timeout_ms)


# --- Opening (R13) ------------------------------------------------------------------------------


def _open_from_writer(opened: store.StoreHandle, busy_timeout_ms: int) -> CheckedDatabase:
    writer = opened.connection
    try:
        writer.execute("BEGIN IMMEDIATE")  # the write lock; nothing is ever written
    except sqlite3.Error as error:
        opened.close()
        raise translate_sqlite_error(error) from error

    replay_connection = None
    try:
        replay_connection = _open_replay_connection(opened.path, busy_timeout_ms)
        snapshot = _read_snapshot(replay_connection, opened.path, None)
        reports = tuple(_reconcile(job, data) for job, data in snapshot.jobs.items())
    except BaseException:
        if replay_connection is not None:
            replay_connection.close()
        opened.close()  # closing undoes the open transaction and releases the lock
        raise

    corrupt = [report for report in reports if report.has_corruption]
    if not corrupt:
        replay_connection.close()
        try:
            writer.execute("ROLLBACK")
        except sqlite3.Error as error:
            opened.close()
            raise translate_sqlite_error(error) from error
        return CheckedDatabase(opened, reports, snapshot.marker, False, ())

    replacement = None
    try:
        try:
            writer.execute("ROLLBACK")
        except sqlite3.Error as error:
            raise translate_sqlite_error(error) from error
        finally:
            opened.close()
        replacement = _open_replacement_connection(opened.path, busy_timeout_ms)
        changed, jobs_changed = _marker_check(replay_connection, snapshot)
    except BaseException:
        if replacement is not None:
            replacement.close()
        raise
    finally:
        replay_connection.close()
    handle = store.StoreHandle(opened.path, replacement, writable=False,
                               findings=opened.findings + _opening_findings(corrupt))
    return CheckedDatabase(handle, reports, snapshot.marker, changed, jobs_changed)


def _open_from_read_only(opened: store.StoreHandle, busy_timeout_ms: int) -> CheckedDatabase:
    """The opening checks already made the database read-only. Its connection is moved, never used here."""
    replay_connection = None
    try:
        if opened.connection.in_transaction:
            raise StorageError("The read-only connection unexpectedly has an open transaction.")
        replay_connection = _open_replay_connection(opened.path, busy_timeout_ms)
        snapshot = _read_snapshot(replay_connection, opened.path, None)
        reports = tuple(_reconcile(job, data) for job, data in snapshot.jobs.items())
        corrupt = [report for report in reports if report.has_corruption]
        handle = store.StoreHandle(opened.path, opened.connection, writable=False,
                                   findings=opened.findings + _opening_findings(corrupt))
        changed, jobs_changed = _marker_check(replay_connection, snapshot)
    except BaseException:
        opened.close()
        raise
    finally:
        if replay_connection is not None:
            replay_connection.close()
    return CheckedDatabase(handle, reports, snapshot.marker, changed, jobs_changed)


def _opening_findings(corrupt: list[ReplayReport]) -> tuple[store.Finding, ...]:
    result = []
    for report in corrupt:
        codes = sorted({f.code for f in report.findings if f.severity == CORRUPTION})
        count = sum(1 for f in report.findings if f.severity == CORRUPTION)
        result.append(store.Finding(
            OPENING_CODE, f"Job {report.job_id}: {count} corruption finding(s) in replay ({', '.join(codes)})."
        ))
    return tuple(result)


def _marker_check(connection: sqlite3.Connection, snapshot: "_Snapshot") -> tuple[bool, tuple[int, ...]]:
    """A new read transaction on the replay connection: data_version first, then job ids and last seqs."""
    connection.execute("BEGIN")
    try:
        version = connection.execute("PRAGMA data_version").fetchone()[0]
        rows = connection.execute(
            "SELECT j.job_id, (SELECT max(e.seq) FROM events e WHERE e.job_id = j.job_id) FROM jobs j"
        ).fetchall()
        connection.execute("COMMIT")
    except sqlite3.Error as error:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise translate_sqlite_error(error) from error
    current = {job: (last or 0) for job, last in rows}
    jobs_changed = tuple(sorted(
        job for job in current.keys() | snapshot.marker.keys() if current.get(job) != snapshot.marker.get(job)
    ))
    return version != snapshot.data_version, jobs_changed


# --- Reading one snapshot ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Event:
    seq: int
    time_utc: str
    kind: str
    stretch_id: Optional[int]
    drone_id: Optional[int]
    from_state: Optional[str]
    to_state: Optional[str]
    trip: Optional[int]
    mission_id: Optional[int]
    window_id: Optional[int]
    link_outcome: Optional[str]
    data_json: Optional[str]


@dataclass(frozen=True)
class _JobData:
    events: tuple[_Event, ...]  # in seq order
    stretch_rows: Mapping[int, tuple]  # stretch_id -> (start, end, centreline_points, width, input_record_json)
    ledger_rows: Mapping[int, tuple]  # stretch_id -> (state, drone_id, trip, last_seq)


@dataclass(frozen=True)
class _Snapshot:
    data_version: int
    jobs: Mapping[int, _JobData]

    @property
    def marker(self) -> dict[int, int]:
        return {job: _last_seq(data) for job, data in self.jobs.items()}


def _open_replay_connection(path: str | Path, busy_timeout_ms: int) -> sqlite3.Connection:
    """Replay's own read-only connection (rev 5 fix 6). Replaceable in tests."""
    return _read_only_connection(path, busy_timeout_ms)


def _open_replacement_connection(path: str | Path, busy_timeout_ms: int) -> sqlite3.Connection:
    """The read-only connection handed back after corruption. Replaceable in tests."""
    return _read_only_connection(path, busy_timeout_ms)


def _read_only_connection(path: str | Path, busy_timeout_ms: int) -> sqlite3.Connection:
    path = Path(path)
    if not path.is_file():
        raise ReplayOpenError(f"Cannot replay {path}: the database file does not exist.")
    try:
        return store.connect(path, busy_timeout_ms=busy_timeout_ms, read_only=True)
    except sqlite3.Error as error:
        raise _open_error(path, error) from error


# SQLite's names for "this connection cannot open or initialise the database read-only".
# Recorded on Linux with a non-writable folder: SQLITE_READONLY_DIRECTORY at the first read.
_OPEN_FAILURES = ("SQLITE_READONLY_DIRECTORY", "SQLITE_READONLY_CANTINIT")


def _open_error(path: Path, error: sqlite3.Error) -> StorageError:
    name = getattr(error, "sqlite_errorname", "") or ""
    if name.startswith("SQLITE_CANTOPEN") or name in _OPEN_FAILURES or "unable to open" in str(error).lower():
        return ReplayOpenError(
            f"Cannot open {path} read-only ({error}). A WAL database needs its -wal and -shm files, "
            "or a writable data folder to create them: AstraGrid requires a writable data folder."
        )
    return translate_sqlite_error(error)


def _snapshot_one_job(path: str | Path, job: int, busy_timeout_ms: int) -> _JobData:
    connection = _open_replay_connection(path, busy_timeout_ms)
    try:
        snapshot = _read_snapshot(connection, Path(path), job)
    finally:
        connection.close()
    if job not in snapshot.jobs:
        raise JobNotFoundError(f"No job {job} exists.")
    return snapshot.jobs[job]


def _read_snapshot(connection: sqlite3.Connection, path: Path, job: Optional[int]) -> _Snapshot:
    """One read transaction. PRAGMA data_version is its first statement, before any table read (R13)."""
    where, args = ("WHERE job_id = ?", (job,)) if job is not None else ("", ())
    connection.execute("BEGIN")
    try:
        data_version = connection.execute("PRAGMA data_version").fetchone()[0]
        store._check_identity(connection, Path(path))
        job_ids = [row[0] for row in connection.execute(f"SELECT job_id FROM jobs {where} ORDER BY job_id", args)]
        events: dict[int, list[_Event]] = {j: [] for j in job_ids}
        for row in connection.execute(
            "SELECT job_id, seq, time_utc, kind, stretch_id, drone_id, from_state, to_state, trip, "
            f"mission_id, window_id, link_outcome, data_json FROM events {where} ORDER BY job_id, seq", args
        ):
            if row[0] in events:
                events[row[0]].append(_Event(*row[1:]))
        stretch_rows: dict[int, dict[int, tuple]] = {j: {} for j in job_ids}
        for row in connection.execute(
            "SELECT job_id, stretch_id, start_chainage_m, end_chainage_m, centreline_points, width_m, "
            f"input_record_json FROM stretches {where}", args
        ):
            if row[0] in stretch_rows:
                stretch_rows[row[0]][row[1]] = row[2:]
        ledger_rows: dict[int, dict[int, tuple]] = {j: {} for j in job_ids}
        for row in connection.execute(
            f"SELECT job_id, stretch_id, state, drone_id, trip, last_seq FROM ledger_state {where}", args
        ):
            if row[0] in ledger_rows:
                ledger_rows[row[0]][row[1]] = row[2:]
        connection.execute("COMMIT")
    except sqlite3.Error as error:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise _open_error(path, error) from error
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    jobs = {j: _JobData(tuple(events[j]), stretch_rows[j], ledger_rows[j]) for j in job_ids}
    return _Snapshot(data_version, jobs)


# --- Replay (pure Python) ------------------------------------------------------------------------------


class _Track:
    """One stretch during replay: recorded history (r_*) and trusted reconstruction (t_*)."""

    def __init__(self, stretch_id: int) -> None:
        self.stretch_id = stretch_id
        self.loaded = False  # a stretch_loaded has been recorded
        self.previous: Optional[tuple] = None  # (from, to, drone, trip) of the previous recorded event
        self.r_state: Optional[str] = None
        self.r_drone: Optional[int] = None
        self.r_trip: Optional[int] = None
        self.r_last_seq: Optional[int] = None
        self.geometry: Optional[Stretch] = None  # set only by a trusted load
        self.t_state: Optional[str] = None
        self.t_drone: Optional[int] = None
        self.t_trip: Optional[int] = None
        self.t_last_seq: Optional[int] = None
        self.corrupt_from: Optional[int] = None  # set once, never cleared

    def record(self, event: _Event) -> None:
        """Every event for the stretch advances the recorded history, whatever its findings (R5)."""
        self.r_state, self.r_drone, self.r_trip = event.to_state, event.drone_id, event.trip
        self.r_last_seq = event.seq
        self.previous = (event.from_state, event.to_state, event.drone_id, event.trip)


def _replay(job: int, data: _JobData, up_to_seq: int) -> ReplayReport:
    events = [event for event in data.events if event.seq <= up_to_seq]
    findings: list[ReplayFinding] = []

    # Sequence (rev 5 fix 1; R6). An empty job is missing its required first event.
    present = {event.seq for event in events}
    missing = sorted(set(range(1, up_to_seq + 1)) - present)
    empty_job = not data.events
    if missing:
        findings.append(_finding("SEQUENCE_GAP", job, None, None,
                                 f"Event number(s) {_ranges(missing)} are missing."))
    first_missing = 1 if empty_job else (missing[0] if missing else None)
    history_complete = first_missing is None
    trusted_through = up_to_seq if history_complete else first_missing - 1

    # FIRST_EVENT (R6 cases a-d). A finding at a stretch event is local corruption of that stretch.
    event_findings: dict[int, list[ReplayFinding]] = {}
    if empty_job:
        findings.append(_finding("FIRST_EVENT", job, None, None, "The job has no events; its first event is missing."))
    elif up_to_seq >= 1:
        first = events[0] if events and events[0].seq == 1 else None
        if first is None:
            findings.append(_finding("FIRST_EVENT", job, None, None, "There is no event 1."))
        elif first.kind != JOB_CREATED:
            event_findings.setdefault(1, []).append(_finding(
                "FIRST_EVENT", job, 1, first.stretch_id, f"Event 1 is {first.kind}, not {JOB_CREATED}."))
        for event in events:
            if event.kind == JOB_CREATED and event.seq != 1:
                event_findings.setdefault(event.seq, []).append(_finding(
                    "FIRST_EVENT", job, event.seq, None, f"{JOB_CREATED} appears at event {event.seq}, not 1."))

    tracks: dict[int, _Track] = {}
    approvals: dict[int, tuple[int, Optional[int], Optional[int]]] = {}  # mission_id -> (seq, drone, trip)
    window_mission: dict[int, Optional[int]] = {}
    previous_time: Optional[datetime] = None

    for event in events:
        local = list(event_findings.get(event.seq, []))
        when = _parse_time(event.time_utc)
        if when is None:
            findings.append(_finding("TIME_ORDER", job, event.seq, event.stretch_id,
                                     f"Event {event.seq}'s time {event.time_utc!r} cannot be read."))
        elif previous_time is not None and when < previous_time:
            findings.append(_finding("TIME_ORDER", job, event.seq, event.stretch_id,
                                     f"Event {event.seq} is recorded earlier than the event before it."))
        if when is not None:
            previous_time = when

        if event.kind == STRETCH_LOADED:
            track = tracks.setdefault(event.stretch_id, _Track(event.stretch_id))
            local += _check_load(job, event, track, data)
            _apply(track, event, local, trusted_through, loaded=True, data=data)
        elif event.kind == STATE_CHANGE:
            track = tracks.setdefault(event.stretch_id, _Track(event.stretch_id))
            local += _check_change(job, event, track, approvals)
            _apply(track, event, local, trusted_through, loaded=False, data=data)
        elif event.kind == MISSION_APPROVED:
            approvals.setdefault(event.mission_id, (event.seq, event.drone_id, event.trip))
        elif event.kind in WINDOW_KINDS:
            window_mission[event.window_id] = event.mission_id
        elif event.kind == AUTOMATIC_LINK and event.link_outcome == "matched":
            linked = window_mission.get(event.window_id, None)
            if event.window_id not in window_mission or linked != event.mission_id:
                local.append(_finding(
                    "LINK_INCONSISTENT", job, event.seq, None,
                    f"Event {event.seq} links evidence to mission {event.mission_id} through window "
                    f"{event.window_id}, but at that point the window was linked to "
                    f"{'no mission' if linked is None else f'mission {linked}'}."))
        findings += local

    ledger = _ledger(tracks, history_complete)
    return ReplayReport(job, up_to_seq, ledger, _ordered(findings), history_complete, trusted_through,
                        _label(up_to_seq, missing, empty_job, trusted_through))


def _check_load(job: int, event: _Event, track: _Track, data: _JobData) -> list[ReplayFinding]:
    found = []
    if track.loaded:
        found.append(_finding("DUPLICATE_LOAD", job, event.seq, event.stretch_id,
                              f"Stretch {event.stretch_id} is loaded again at event {event.seq}."))
    problem = _load_record_problem(event, data)
    if problem:
        found.append(_finding("BAD_INPUT_RECORD", job, event.seq, event.stretch_id, problem))
    return found


def _load_record_problem(event: _Event, data: _JobData) -> Optional[str]:
    """R7: per-record F8b checks, then an exact match with the stretches row."""
    try:
        record = json.loads(event.data_json)
        stretch = parse_stretch_record(record)
    except (TypeError, ValueError) as error:  # JSONDecodeError and ContractError are ValueErrors
        return f"The loaded record fails validation: {error}"
    if stretch.state is not StretchState.PLANNED or stretch.drone_id is not None or stretch.trip is not None:
        return "The loaded record is not a new stretch (state planned, no drone, no trip)."
    if stretch.stretch_id != event.stretch_id:
        return f"The loaded record is for stretch {stretch.stretch_id}, not {event.stretch_id}."
    row = data.stretch_rows.get(event.stretch_id)
    if row is None:
        return "No stretches row exists for the loaded stretch."
    start, end, points_json, width, input_record_json = row
    if input_record_json != event.data_json:
        return "The loaded record differs from the stretches row's input_record_json."
    try:
        points = tuple(tuple(point) for point in json.loads(points_json))
    except (TypeError, ValueError):
        points = None
    if (start, end, width, points) != (stretch.start_chainage_m, stretch.end_chainage_m, stretch.width_m,
                                       stretch.centreline_points):
        return "The stretches row's typed columns differ from the loaded record."
    return None


def _check_change(job: int, event: _Event, track: _Track, approvals: Mapping) -> list[ReplayFinding]:
    """All checks against the recorded history R, never the trusted state (R5)."""
    found = []
    seq, stretch_id = event.seq, event.stretch_id
    if not track.loaded:
        # No recorded load, so no recorded state to compare with: STATE_MISMATCH and
        # drone/trip continuity do not apply. Event-local checks still run.
        found.append(_finding("MISSING_LOAD", job, seq, stretch_id,
                              f"Stretch {stretch_id} changes state at event {seq} but was never loaded before it."))
    else:
        duplicate = track.previous == (event.from_state, event.to_state, event.drone_id, event.trip)
        if duplicate:  # replaces STATE_MISMATCH, which a repeated change always also breaks
            found.append(_finding("DUPLICATE_CHANGE", job, seq, stretch_id,
                                  f"Event {seq} repeats stretch {stretch_id}'s previous change."))
        elif event.from_state != track.r_state:
            found.append(_finding("STATE_MISMATCH", job, seq, stretch_id,
                                  f"Event {seq} starts from {event.from_state}, but the history had reached "
                                  f"{track.r_state}."))
    if not is_allowed(event.from_state, event.to_state):
        found.append(_finding("ILLEGAL_TRANSITION", job, seq, stretch_id,
                              f"{event.from_state} -> {event.to_state} is not an allowed change."))
    problems = []
    if event.to_state == StretchState.ASSIGNED.value:
        approval = approvals.get(event.mission_id)
        if approval is None:
            problems.append(f"mission {event.mission_id} has no earlier approval")
        elif approval[1:] != (event.drone_id, event.trip):
            problems.append(f"mission {event.mission_id} was approved for drone {approval[1]} trip {approval[2]}")
        if (track.loaded and event.from_state == StretchState.REASSIGNED.value
                and event.drone_id == track.r_drone):
            problems.append("reassigned -> assigned must change the drone")
    elif track.loaded and (event.drone_id, event.trip) != (track.r_drone, track.r_trip):
        problems.append(f"drone/trip changed from {track.r_drone}/{track.r_trip} without an assignment")
    if problems:
        found.append(_finding("DRONE_TRIP_RULE", job, seq, stretch_id, f"Event {seq}: " + "; ".join(problems) + "."))
    return found


def _apply(track: _Track, event: _Event, local: list[ReplayFinding], trusted_through: int, *,
           loaded: bool, data: _JobData) -> None:
    """Update T only with a clean event, before any local corruption, within the trust bound."""
    corrupt_here = any(f.severity == CORRUPTION for f in local)
    if corrupt_here and track.corrupt_from is None:
        track.corrupt_from = event.seq
    if not corrupt_here and track.corrupt_from is None and event.seq <= trusted_through:
        if loaded:
            track.geometry = parse_stretch_record(json.loads(event.data_json))
            track.t_state, track.t_drone, track.t_trip = event.to_state, None, None
            track.t_last_seq = event.seq
        elif track.t_state is not None:
            track.t_state, track.t_drone, track.t_trip = event.to_state, event.drone_id, event.trip
            track.t_last_seq = event.seq
    if loaded:
        track.loaded = True
    track.record(event)


def _ledger(tracks: Mapping[int, _Track], history_complete: bool) -> tuple[ReplayedStretch, ...]:
    result = []
    for track in tracks.values():
        stretch = None
        if track.geometry is not None and track.t_state is not None:
            stretch = dataclasses.replace(track.geometry, state=StretchState(track.t_state),
                                          drone_id=track.t_drone, trip=track.t_trip)
        result.append(ReplayedStretch(
            stretch_id=track.stretch_id,
            stretch=stretch,
            trusted_last_seq=track.t_last_seq if stretch is not None else None,
            local_corruption_from_seq=track.corrupt_from,
            recorded_state=StretchState(track.r_state) if track.r_state is not None else None,
            recorded_drone_id=track.r_drone,
            recorded_trip=track.r_trip,
            recorded_last_seq=track.r_last_seq,
            state_trustworthy=stretch is not None and track.corrupt_from is None and history_complete,
        ))
    return _in_chainage_order(result)


def _in_chainage_order(stretches: list[ReplayedStretch]) -> tuple[ReplayedStretch, ...]:
    """Trusted stretches in chainage order (as get_ledger), then the rest by stretch_id."""
    def key(item: ReplayedStretch) -> tuple:
        if item.stretch is None:
            return (1, 0.0, item.stretch_id)
        return (0, item.stretch.start_chainage_m, item.stretch_id)
    return tuple(sorted(stretches, key=key))


def _reconcile(job: int, data: _JobData) -> ReplayReport:
    """Full replay plus ORPHAN_STRETCH and LEDGER_MISMATCH (R8). L is compared with R, never T."""
    report = _replay(job, data, _last_seq(data))
    extra: list[ReplayFinding] = []
    loaded = {event.stretch_id for event in data.events if event.kind == STRETCH_LOADED}
    by_id = {item.stretch_id: item for item in report.ledger}
    orphans = []
    for stretch_id in sorted(data.stretch_rows):
        if stretch_id not in loaded:
            extra.append(_finding("ORPHAN_STRETCH", job, None, stretch_id,
                                  f"Stretch {stretch_id} has a stretches row but no {STRETCH_LOADED} event."))
            if stretch_id not in by_id:
                orphans.append(ReplayedStretch(stretch_id, None, None, None, None, None, None, None, False))
    for stretch_id in sorted(by_id.keys() | data.ledger_rows.keys()):
        item = by_id.get(stretch_id)
        stored = data.ledger_rows.get(stretch_id)
        recorded = None
        if item is not None and item.recorded_last_seq is not None:
            recorded = (item.recorded_state.value if item.recorded_state else None, item.recorded_drone_id,
                        item.recorded_trip, item.recorded_last_seq)
        if recorded == stored:
            continue
        if stored is None:
            message = f"Stretch {stretch_id} has history but no ledger_state row."
        elif recorded is None:
            message = f"Stretch {stretch_id} has a ledger_state row but no history."
        else:
            message = (f"Stretch {stretch_id}: ledger_state holds {_row_text(stored)}; "
                       f"the history ends at {_row_text(recorded)}.")
        extra.append(_finding("LEDGER_MISMATCH", job, None, stretch_id, message))
    if not extra:
        return report
    ledger = _in_chainage_order(list(report.ledger) + orphans)
    return dataclasses.replace(report, ledger=ledger, findings=_ordered(list(report.findings) + extra))


# --- Small helpers ----------------------------------------------------------------------------------------


def _finding(code: str, job: int, seq: Optional[int], stretch_id: Optional[int], message: str) -> ReplayFinding:
    return ReplayFinding(code, WARNING if code in WARNING_CODES else CORRUPTION, job, seq, stretch_id, message)


def _ordered(findings: list[ReplayFinding]) -> tuple[ReplayFinding, ...]:
    """In seq order; findings without an event last. Stable within one seq."""
    return tuple(sorted(findings, key=lambda f: (f.seq is None, f.seq or 0)))


def _last_seq(data: _JobData) -> int:
    return data.events[-1].seq if data.events else 0


def _seq_value(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError("replay request", "seq", f"must be a whole number, got {type(value).__name__} {value!r}.")
    if value < 0:
        raise SeqOutOfRangeError(f"Event number {value} is not valid; the first event is 1 (0 means no events).")
    return value


def _parse_time(text: object) -> Optional[datetime]:
    """P12 time as a UTC instant, or None if it cannot be read (R10)."""
    if not isinstance(text, str) or not UTC_TIME_PATTERN.match(text):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return None


def _ranges(numbers: list[int]) -> str:
    return ", ".join(str(n) for n in numbers[:20]) + (" …" if len(numbers) > 20 else "")


def _row_text(row: tuple) -> str:
    state, drone, trip, last_seq = row
    return f"{state} (drone {drone}, trip {trip}, event {last_seq})"


def _label(up_to_seq: int, missing: list[int], empty_job: bool, trusted_through: int) -> str:
    label = f"As recorded, up to event {up_to_seq}"
    if empty_job:
        return label + "; history incomplete: the job's first event is missing"
    if missing:
        label += (f"; history incomplete: event(s) {_ranges(missing)} missing; "
                  f"states are supported only up to event {trusted_through}")
    return label
