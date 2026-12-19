"""Flight-window intake and reading (F8c Stage 6b).

A flight window is one closed period during which a drone flew, as reported
by Person A. This module stores windows and reads them back. Nothing else.

Decisions applied:
  P2   closed windows only; source is "live" or "flight_log" (confirmed by A,
       2026-12-14, Stage 6 planning). Not yet recorded in Rev6.
  P17(a) question 1: a window does NOT carry a mission identifier; the Brain
       associates windows with missions separately (A, 2026-12-14). So this
       module never names a mission.
  P12  every time is "YYYY-MM-DDTHH:MM:SS.mmmZ" (ledger.check_utc_time).
  Rev6 mission_windows table: ended_utc >= started_utc. The database CHECK
       for this is deferred (DC-5 Part B, deferred 2026-12-14), so the rule is
       enforced here, in Python. Equal times are accepted ("greater than or
       equal").

drone_id: P16 (1 to 255) is approved but NOT implemented, so this module
applies the accepted rule in force: a whole number of 0 or more (contracts,
F8b), matching the database CHECK. `_window_drone` is the single place a P16
package would change.

What this module does NOT do (open, or later Stage 6 steps):
  * It writes no events and links nothing: window-to-mission linking (6c)
    and evidence association (6d) depend on P17(a), P17(b) and P18.
  * It applies no rule about overlapping or repeated windows, unknown drones,
    late flight logs or clock tolerance. Those are open P17(a)/P18 questions.
    Each import stores one new row.

Every write is one transaction that ends with a read-back of the new row.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from app.brain.contracts import _drone_id
from app.brain.errors import BrainError, ContractError
from app.brain.ledger import _require_job, _require_writable, _whole_number, check_utc_time
from app.brain.storage_errors import StorageError
from app.brain.store import StoreHandle, transaction

LABEL = "window request"

# P2, confirmed by A on 2026-12-14. Never extend without A's agreement.
WINDOW_SOURCES: tuple[str, ...] = ("live", "flight_log")

_COLUMNS = ("window_id", "job_id", "drone_id", "started_utc", "ended_utc", "source", "received_utc")


class WindowNotFoundError(BrainError, LookupError):
    """The job has no window with this window_id."""


@dataclass(frozen=True)
class StoredWindow:
    """One mission_windows row, exactly as stored."""

    window_id: int
    job_id: int
    drone_id: int
    started_utc: str
    ended_utc: str
    source: str
    received_utc: str


# --- Public functions -------------------------------------------------------------------------------


def import_window(handle: StoreHandle, *, job_id: object, drone_id: object, started_utc: object,
                  ended_utc: object, source: object, now_utc: object) -> StoredWindow:
    """Store one closed flight window. `now_utc` is recorded as received_utc.

    Everything is checked before anything is written; a refusal stores nothing.
    Raises ContractError, JobNotFoundError, DatabaseReadOnlyError or a StorageError.
    """
    _require_writable(handle, "import a window")
    job = _whole_number(job_id, "job_id", LABEL)
    drone = _window_drone(drone_id)
    started = check_utc_time(started_utc, record=LABEL, field="started_utc")
    ended = check_utc_time(ended_utc, record=LABEL, field="ended_utc")
    if _instant(ended) < _instant(started):
        raise ContractError(
            LABEL, "ended_utc",
            f"is {ended}, before started_utc {started}; a closed window must end at or after its start.",
        )
    window_source = _source(source)
    received = check_utc_time(now_utc, record=LABEL, field="now_utc")

    with transaction(handle.connection) as connection:
        _require_job(connection, job)
        window_id = connection.execute(
            "INSERT INTO mission_windows (job_id, drone_id, started_utc, ended_utc, source, received_utc) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (job, drone, started, ended, window_source, received),
        ).lastrowid
        expected = StoredWindow(window_id, job, drone, started, ended, window_source, received)
        stored = _read(connection, job, window_id)
        if stored != expected:
            raise StorageError(
                f"Window {window_id} failed its read-back check and was not stored: found {stored}, expected {expected}."
            )
    return stored


def get_window(handle: StoreHandle, *, job_id: object, window_id: object) -> StoredWindow:
    """Read one window. Works on a read-only handle."""
    job = _whole_number(job_id, "job_id", LABEL)
    target = _whole_number(window_id, "window_id", LABEL)
    stored = _read(handle.connection, job, target)
    if stored is None:
        _require_job(handle.connection, job)
        raise WindowNotFoundError(f"Job {job} has no window {target}.")
    return stored


def get_windows(handle: StoreHandle, *, job_id: object, drone_id: object = None) -> tuple[StoredWindow, ...]:
    """The job's windows in the order they were stored, optionally one drone's. Works on a read-only handle."""
    job = _whole_number(job_id, "job_id", LABEL)
    connection = handle.connection
    _require_job(connection, job)
    sql = f"SELECT {', '.join(_COLUMNS)} FROM mission_windows WHERE job_id = ?"
    args: tuple = (job,)
    if drone_id is not None:
        args = (job, _window_drone(drone_id))
        sql += " AND drone_id = ?"
    return tuple(StoredWindow(*row) for row in connection.execute(sql + " ORDER BY window_id", args).fetchall())


# --- Helpers -------------------------------------------------------------------------------------------------


def _window_drone(value: object) -> int:
    """Required; otherwise the accepted contracts rule (whole number, 0 or more). P16 changes only this."""
    if value is None:
        raise ContractError(LABEL, "drone_id", "is required; a window always belongs to one drone.")
    return _drone_id(value, LABEL)


def _source(value: object) -> str:
    if not isinstance(value, str) or value not in WINDOW_SOURCES:
        raise ContractError(
            LABEL, "source",
            f"must be one of {', '.join(WINDOW_SOURCES)} (P2), got {type(value).__name__} {value!r}.",
        )
    return value


def _instant(value: str) -> datetime:
    """A P12 time already checked by check_utc_time, as a datetime for comparison."""
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")


def _read(connection, job: int, window_id: int) -> Optional[StoredWindow]:
    row = connection.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM mission_windows WHERE job_id = ? AND window_id = ?", (job, window_id)
    ).fetchone()
    return None if row is None else StoredWindow(*row)
