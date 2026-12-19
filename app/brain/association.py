"""Automatic window-to-mission linking, and the unlinked-window list (F8c Stage 6c).

Scope: windows and missions only. Evidence association (6d), operator actions
(6e, 6f) and anything else are not here.

Rule "interval_v1" (P17(a), agreed by A; P18 tolerance agreed by A and C,
2026-12-14; not yet recorded in Rev6):
  * A mission's approved interval runs from its approval time to the next
    approval for the same drone in the same job, open-ended if there is none.
  * A window matches mission M when
        window start >= M's approval - tolerance, and
        window end   <= next approval + tolerance (or M has no next approval).
    Bounds are inclusive.
  * Exactly one match: the window is linked (one window_linked event).
    No match or several: it is left unlinked and flagged; nothing is stored.
  * Only missions approved at or before the window's received_utc are
    considered (B, 2026-12-14). So a later approval never links an existing
    window, and repeating an attempt gives the same answer.
  * A window is linked automatically once at most; after any window event the
    accepted database rule E6 refuses another automatic link. A window an
    operator has unlinked is never linked again automatically.

TOLERANCE_MS = 5000 is agreed by A and C but PROVISIONAL until C's final
confirmation. It is recorded in every automatic link (data_json), so each link
shows the rule and tolerance it used.

Flags are computed when read (`unlinked_windows`); nothing is stored for them.
Reasons, as agreed with C:
  no_matching_mission    no mission matches, and the nearest miss is over 60 s
  ambiguous              more than one mission matches
  possible_clock_offset  no match, but a mission is missed by more than the
                         tolerance and at most 60 s (FLAG_BOUND_MS); this
                         wording never changes whether a window is linked
  unlinked_by_operator   the window's latest window event is an operator unlink
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from app.brain.ledger import _require_job, _require_writable, _whole_number, check_utc_time
from app.brain.storage_errors import StorageError
from app.brain.store import StoreHandle, transaction
from app.brain.windows import StoredWindow, WindowNotFoundError

LABEL = "window link request"
RULE = "interval_v1"
TOLERANCE_MS = 5000      # agreed by A and C, 2026-12-14; provisional until C's final confirmation
FLAG_BOUND_MS = 60000    # wording of a flag only; never affects linking

NO_MATCHING_MISSION = "no_matching_mission"
AMBIGUOUS = "ambiguous"
POSSIBLE_CLOCK_OFFSET = "possible_clock_offset"
UNLINKED_BY_OPERATOR = "unlinked_by_operator"
REASONS = (NO_MATCHING_MISSION, AMBIGUOUS, POSSIBLE_CLOCK_OFFSET, UNLINKED_BY_OPERATOR)

WINDOW_LINKED = "window_linked"
WINDOW_RELINKED = "window_relinked_by_operator"
WINDOW_UNLINKED = "window_unlinked_by_operator"
_WINDOW_EVENT_KINDS = (WINDOW_LINKED, WINDOW_RELINKED, WINDOW_UNLINKED)
LINK_REASON = "automatic window link (interval_v1)"

_WINDOW_COLUMNS = "window_id, job_id, drone_id, started_utc, ended_utc, source, received_utc"


@dataclass(frozen=True)
class LinkResult:
    """The outcome of one link attempt.

    linked: the window's current mission, or None.
    reason: why it is unlinked (one of REASONS), or None when linked.
    event_seq: the seq of the window_linked event written by THIS call, or None
    (nothing written: already decided earlier, or left unlinked).
    """

    window_id: int
    linked: Optional[int]
    reason: Optional[str]
    event_seq: Optional[int]


@dataclass(frozen=True)
class UnlinkedWindow:
    window_id: int
    drone_id: int
    reason: str


class _Mission:
    __slots__ = ("mission_id", "approved")

    def __init__(self, mission_id: int, approved: datetime):
        self.mission_id = mission_id
        self.approved = approved


# --- Public functions -------------------------------------------------------------------------------


def link_window(handle: StoreHandle, *, job_id: object, window_id: object, now_utc: object) -> LinkResult:
    """Attempt the automatic link for one stored window, once.

    If the window already has a window event, nothing is written and its current
    state is returned. Otherwise the rule is applied; on a unique match one
    window_linked event (time now_utc) is written and read back.
    Raises ContractError, JobNotFoundError, WindowNotFoundError, DatabaseReadOnlyError
    or a StorageError.
    """
    _require_writable(handle, "link a window")
    job = _whole_number(job_id, "job_id", LABEL)
    target = _whole_number(window_id, "window_id", LABEL)
    now = check_utc_time(now_utc, record=LABEL, field="now_utc")

    with transaction(handle.connection) as connection:
        window = _window(connection, job, target)
        decided = _decided_state(connection, job, target)
        if decided is not None:
            return LinkResult(target, decided[0], decided[1], None)
        mission, reason = _classify(window, _missions(connection, job, window.drone_id, window.received_utc))
        if mission is None:
            return LinkResult(target, None, reason, None)
        seq = connection.execute(
            "SELECT coalesce(max(seq), 0) + 1 FROM events WHERE job_id = ?", (job,)
        ).fetchone()[0]
        data = json.dumps({"rule": RULE, "tolerance_ms": TOLERANCE_MS}, separators=(",", ":"))
        connection.execute(
            "INSERT INTO events (job_id, seq, time_utc, kind, drone_id, mission_id, window_id, reason, data_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job, seq, now, WINDOW_LINKED, window.drone_id, mission, target, LINK_REASON, data),
        )
        written = connection.execute(
            "SELECT kind, drone_id, mission_id, window_id, time_utc, reason, data_json FROM events "
            "WHERE job_id = ? AND seq = ?", (job, seq)
        ).fetchone()
        if written != (WINDOW_LINKED, window.drone_id, mission, target, now, LINK_REASON, data):
            raise StorageError(f"The link of window {target} failed its read-back check and was not stored.")
    return LinkResult(target, mission, None, seq)


def unlinked_windows(handle: StoreHandle, *, job_id: object) -> tuple[UnlinkedWindow, ...]:
    """The job's flagged windows with one reason each, in window order. Computed, never stored.

    A window with no window event that the rule WOULD link is not flagged here:
    it is awaiting `link_window` (see `windows_awaiting_link`). Works on a read-only handle.
    """
    job = _whole_number(job_id, "job_id", LABEL)
    connection = handle.connection
    _require_job(connection, job)
    flagged = []
    for window in _windows(connection, job):
        decided = _decided_state(connection, job, window.window_id)
        if decided is not None:
            reason = decided[1]
        else:
            reason = _classify(window, _missions(connection, job, window.drone_id, window.received_utc))[1]
        if reason is not None:
            flagged.append(UnlinkedWindow(window.window_id, window.drone_id, reason))
    return tuple(flagged)


def windows_awaiting_link(handle: StoreHandle, *, job_id: object) -> tuple[int, ...]:
    """Windows with no window event that the rule would link: `link_window` has not run for them yet.

    Normally empty, because callers run link_window right after import_window; after an
    interruption between the two, these are the windows to attempt again. Works on a read-only handle.
    """
    job = _whole_number(job_id, "job_id", LABEL)
    connection = handle.connection
    _require_job(connection, job)
    waiting = []
    for window in _windows(connection, job):
        if _decided_state(connection, job, window.window_id) is None:
            mission, _ = _classify(window, _missions(connection, job, window.drone_id, window.received_utc))
            if mission is not None:
                waiting.append(window.window_id)
    return tuple(waiting)


# --- The rule ----------------------------------------------------------------------------------------------------


def _classify(window: StoredWindow, missions: list[_Mission]) -> tuple[Optional[int], Optional[str]]:
    """(mission_id, None) on a unique match; otherwise (None, reason). Pure: depends only on its inputs."""
    tolerance = timedelta(milliseconds=TOLERANCE_MS)
    start, end = _instant(window.started_utc), _instant(window.ended_utc)
    matches = []
    nearest_miss: Optional[timedelta] = None
    for index, mission in enumerate(missions):
        following = missions[index + 1].approved if index + 1 < len(missions) else None
        early = mission.approved - start                       # > 0: the window starts before approval
        late = (end - following) if following is not None else timedelta(0)  # > 0: ends after the next approval
        miss = max(early, late, timedelta(0))
        if miss <= tolerance:
            matches.append(mission.mission_id)
        elif nearest_miss is None or miss < nearest_miss:
            nearest_miss = miss
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        return None, AMBIGUOUS
    if nearest_miss is not None and nearest_miss <= timedelta(milliseconds=FLAG_BOUND_MS):
        return None, POSSIBLE_CLOCK_OFFSET
    return None, NO_MATCHING_MISSION


# --- Reading ---------------------------------------------------------------------------------------------------------


def _instant(value: str) -> datetime:
    """A stored P12 time as a datetime (stored values were checked on the way in)."""
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")


def _window(connection, job: int, window_id: int) -> StoredWindow:
    row = connection.execute(
        f"SELECT {_WINDOW_COLUMNS} FROM mission_windows WHERE job_id = ? AND window_id = ?", (job, window_id)
    ).fetchone()
    if row is None:
        _require_job(connection, job)
        raise WindowNotFoundError(f"Job {job} has no window {window_id}.")
    return StoredWindow(*row)


def _windows(connection, job: int) -> list[StoredWindow]:
    return [StoredWindow(*row) for row in connection.execute(
        f"SELECT {_WINDOW_COLUMNS} FROM mission_windows WHERE job_id = ? ORDER BY window_id", (job,)
    ).fetchall()]


def _missions(connection, job: int, drone: int, received_utc: str) -> list[_Mission]:
    """The drone's missions in this job approved at or before received_utc, in trip order."""
    received = _instant(received_utc)
    rows = connection.execute(
        "SELECT mission_id, approved_utc FROM missions WHERE job_id = ? AND drone_id = ? ORDER BY trip",
        (job, drone),
    ).fetchall()
    return [_Mission(mission_id, _instant(approved)) for mission_id, approved in rows
            if _instant(approved) <= received]


def _decided_state(connection, job: int, window_id: int) -> Optional[tuple[Optional[int], Optional[str]]]:
    """None if the window has no window event; else (current mission, reason) from its latest window event."""
    row = connection.execute(
        "SELECT kind, mission_id FROM events WHERE job_id = ? AND window_id = ? AND kind IN (?, ?, ?) "
        "ORDER BY seq DESC LIMIT 1",
        (job, window_id, *_WINDOW_EVENT_KINDS),
    ).fetchone()
    if row is None:
        return None
    kind, mission = row
    if kind == WINDOW_UNLINKED:
        return None, UNLINKED_BY_OPERATOR
    return mission, None
