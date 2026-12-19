"""Automatic evidence association (F8c Stage 6d): Rev 5 fix 3, recorded as evidence_linked events.

The rule (Rev 5 fix 3, authoritative; B, 2026-12-14), applied in order to one
piece of evidence of drone D at time t:
  1. If any covering window of drone D has no mission link (its current
     mission is empty: never linked, or unlinked by an operator):
     unassigned, "window w not linked to a mission".
  2. Otherwise collect the distinct missions named by all covering windows,
     from both sources together.
  3. Exactly one mission: matched, citing a flight-log window if one exists,
     otherwise a live window (the lowest window_id of that source, so the
     choice is deterministic). Source precedence only chooses the cited
     window; it never decides between missions.
  4. None: unassigned, "no window covers this time".
  5. Two or more: unassigned, with a reason naming each mission and the
     source that named it (the Rev 5 table wording, then the missions).

A covering window is a window of the same job and drone with
    started_utc - tolerance <= t <= ended_utc + tolerance   (inclusive).
EVIDENCE_TOLERANCE_MS = 5000 is PROVISIONAL (B, 2026-12-14; P18 is open).
A window's mission is its current mission: the mission of its latest window
event by seq (empty after an operator unlink), as the database rules E6-E9 and
replay use. No evidence-to-mission link is stored anywhere else.

Recording (Option A, B, 2026-12-14; Rev 5 fixes 2 and 4):
  * One evidence_linked event (matched or unassigned) is written whenever the
    result changes, including the first evaluation. The result is the outcome,
    mission and cited window; a reason-only change writes nothing.
  * The current association is the evidence's latest link event by seq.
  * Evidence with an operator decision (latest link event is an operator
    assignment or clearing) is never touched; the database rule E9 refuses it
    too. No operator action is implemented here.
  * The current computed result is always available on read.

Eligible evidence (B, 2026-12-14): valid rows of type waypoint_reached or
position. Footage is not associated while P10(c) is in force. Duplicate and
rejected rows are never linked (E9 also refuses them). Correction rows are
valid rows and are eligible.

Late evidence or late windows: callers run associate_evidence after an import
or a window link; evidence_awaiting_association lists every eligible row whose
recorded result differs from the computed one, for retries.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from app.brain.evidence_store import VALID, EvidenceNotFoundError
from app.brain.ledger import _require_job, _require_writable, _whole_number, check_utc_time
from app.brain.storage_errors import StorageError
from app.brain.store import StoreHandle, transaction

LABEL = "evidence association request"
RULE = "rev5_fix3"
EVIDENCE_TOLERANCE_MS = 5000  # B, 2026-12-14: PROVISIONAL (P18 open)
ELIGIBLE_TYPES: tuple[str, ...] = ("waypoint_reached", "position")  # footage excluded under P10(c)

MATCHED, UNASSIGNED = "matched", "unassigned"
EVIDENCE_LINKED = "evidence_linked"
OPERATOR_ASSIGNED_KIND = "evidence_assigned_by_operator"
OPERATOR_CLEARED_KIND = "evidence_cleared_by_operator"
_LINK_KINDS = (EVIDENCE_LINKED, OPERATOR_ASSIGNED_KIND, OPERATOR_CLEARED_KIND)
_WINDOW_KINDS = ("window_linked", "window_relinked_by_operator", "window_unlinked_by_operator")
FLIGHT_LOG, LIVE = "flight_log", "live"

# Statuses returned by associate_evidence.
WRITTEN, UNCHANGED, OPERATOR_DECIDED, NOT_ELIGIBLE = "written", "unchanged", "operator_decided", "not_eligible"


@dataclass(frozen=True)
class Outcome:
    """The rule's result for one piece of evidence."""

    outcome: str                 # matched or unassigned
    mission_id: Optional[int]
    window_id: Optional[int]
    reason: str
    covering: tuple[tuple[int, str, Optional[int]], ...]  # (window_id, source, current mission), by window_id

    @property
    def result(self) -> tuple[str, Optional[int], Optional[int]]:
        return self.outcome, self.mission_id, self.window_id


@dataclass(frozen=True)
class Recorded:
    """The evidence's latest link event."""

    seq: int
    kind: str
    outcome: str
    mission_id: Optional[int]
    window_id: Optional[int]
    reason: str


@dataclass(frozen=True)
class AssociationResult:
    evidence_id: int
    status: str                       # written, unchanged, operator_decided or not_eligible
    computed: Optional[Outcome]       # None when not eligible or operator-decided
    recorded: Optional[Recorded]      # the latest link event after this call (None if there is none)
    note: Optional[str] = None        # why nothing was evaluated


@dataclass(frozen=True)
class _Evidence:
    evidence_id: int
    type: str
    drone_id: Optional[int]
    time_utc: Optional[str]
    status: str


# --- Public functions -----------------------------------------------------------------------------------------


def associate_evidence(handle: StoreHandle, *, job_id: object, evidence_id: object, now_utc: object) -> AssociationResult:
    """Evaluate Rev 5 fix 3 for one piece of evidence; write an evidence_linked event only if the result changed.

    Raises ContractError, JobNotFoundError, EvidenceNotFoundError, DatabaseReadOnlyError or a StorageError.
    """
    _require_writable(handle, "associate evidence")
    job = _whole_number(job_id, "job_id", LABEL)
    target = _whole_number(evidence_id, "evidence_id", LABEL)
    now = check_utc_time(now_utc, record=LABEL, field="now_utc")

    with transaction(handle.connection) as connection:
        evidence = _evidence(connection, job, target)
        recorded = _recorded(connection, job, target)
        note = _ineligible(evidence)
        if note is not None:
            return AssociationResult(target, NOT_ELIGIBLE, None, recorded, note)
        if recorded is not None and recorded.kind != EVIDENCE_LINKED:
            return AssociationResult(target, OPERATOR_DECIDED, None, recorded,
                                     "the evidence has an operator decision; automatic association stops")
        computed = _compute(connection, job, evidence)
        if recorded is not None and (recorded.outcome, recorded.mission_id, recorded.window_id) == computed.result:
            return AssociationResult(target, UNCHANGED, computed, recorded)
        seq = connection.execute(
            "SELECT coalesce(max(seq), 0) + 1 FROM events WHERE job_id = ?", (job,)
        ).fetchone()[0]
        data = _data_json(computed)
        connection.execute(
            "INSERT INTO events (job_id, seq, time_utc, kind, drone_id, evidence_id, mission_id, window_id, "
            "link_outcome, reason, data_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job, seq, now, EVIDENCE_LINKED, evidence.drone_id, target, computed.mission_id, computed.window_id,
             computed.outcome, computed.reason, data),
        )
        written = _recorded(connection, job, target)
        expected = Recorded(seq, EVIDENCE_LINKED, computed.outcome, computed.mission_id, computed.window_id,
                            computed.reason)
        stored_data = connection.execute(
            "SELECT data_json, time_utc, drone_id FROM events WHERE job_id = ? AND seq = ?", (job, seq)
        ).fetchone()
        if written != expected or stored_data != (data, now, evidence.drone_id):
            raise StorageError(f"The association of evidence {target} failed its read-back check and was not stored.")
    return AssociationResult(target, WRITTEN, computed, written)


def computed_association(handle: StoreHandle, *, job_id: object, evidence_id: object) -> Optional[Outcome]:
    """The rule's result now, without writing. None if the evidence is not eligible. Works read-only."""
    job = _whole_number(job_id, "job_id", LABEL)
    target = _whole_number(evidence_id, "evidence_id", LABEL)
    evidence = _evidence(handle.connection, job, target)
    if _ineligible(evidence) is not None:
        return None
    return _compute(handle.connection, job, evidence)


def recorded_association(handle: StoreHandle, *, job_id: object, evidence_id: object) -> Optional[Recorded]:
    """The evidence's current association: its latest link event, or None. Works read-only."""
    job = _whole_number(job_id, "job_id", LABEL)
    target = _whole_number(evidence_id, "evidence_id", LABEL)
    _evidence(handle.connection, job, target)
    return _recorded(handle.connection, job, target)


def evidence_awaiting_association(handle: StoreHandle, *, job_id: object) -> tuple[int, ...]:
    """Eligible evidence without an operator decision whose recorded result differs from the computed one
    (including evidence never evaluated). Run associate_evidence on each to catch up. Works read-only."""
    job = _whole_number(job_id, "job_id", LABEL)
    connection = handle.connection
    _require_job(connection, job)
    waiting = []
    for row in connection.execute(
        "SELECT evidence_id, type, drone_id, time_utc, validation_status FROM evidence WHERE job_id = ? "
        "ORDER BY evidence_id", (job,)
    ).fetchall():
        evidence = _Evidence(*row)
        if _ineligible(evidence) is not None:
            continue
        recorded = _recorded(connection, job, evidence.evidence_id)
        if recorded is not None and recorded.kind != EVIDENCE_LINKED:
            continue
        computed = _compute(connection, job, evidence)
        if recorded is None or (recorded.outcome, recorded.mission_id, recorded.window_id) != computed.result:
            waiting.append(evidence.evidence_id)
    return tuple(waiting)


# --- The rule -----------------------------------------------------------------------------------------------------------


def _compute(connection, job: int, evidence: _Evidence) -> Outcome:
    covering = _covering(connection, job, evidence)
    unlinked = [w for w, _, mission in covering if mission is None]
    if unlinked:                                                         # step 1
        return Outcome(UNASSIGNED, None, None, f"window {unlinked[0]} not linked to a mission", covering)
    flight = {mission for _, source, mission in covering if source == FLIGHT_LOG}
    live = {mission for _, source, mission in covering if source == LIVE}
    combined = flight | live                                             # step 2
    if not combined:                                                     # step 4
        return Outcome(UNASSIGNED, None, None, "no window covers this time", covering)
    if len(combined) == 1:                                               # step 3
        (mission,) = combined
        cited_source = FLIGHT_LOG if flight else LIVE
        cited = min(w for w, source, _ in covering if source == cited_source)
        if not flight:
            reason = "via live window; re-checked when a log window arrives"
        elif live:
            reason = "via flight-log window; live agrees"
        else:
            reason = "via flight-log window"
        return Outcome(MATCHED, mission, cited, f"{reason} (window {cited})", covering)
    return Outcome(UNASSIGNED, None, None, _ambiguity_reason(flight, live), covering)  # step 5


def _ambiguity_reason(flight: set[int], live: set[int]) -> str:
    """The Rev 5 fix 3 table wording for two or more missions, then each mission and its source."""
    if not flight:
        text = "live windows name several missions"
    elif not live:
        text = "flight-log windows name several missions"
    elif len(flight) == 1:
        (m,) = flight
        if len(live) == 1:
            (n,) = live
            text = f"flight log names {m}, live names {n}"
        elif m in live:
            text = "live also names another mission"
        else:
            text = "flight log and live name different missions"
    elif len(live) == 1 and live <= flight:
        text = "flight log names several missions"
    else:
        text = "both sources name several missions"
    return (f"{text}: flight log names {_missions(flight)}; live names {_missions(live)}")


def _missions(missions: set[int]) -> str:
    if not missions:
        return "no mission"
    ordered = sorted(missions)
    return ("mission " if len(ordered) == 1 else "missions ") + ", ".join(map(str, ordered))


def _covering(connection, job: int, evidence: _Evidence) -> tuple[tuple[int, str, Optional[int]], ...]:
    tolerance = timedelta(milliseconds=EVIDENCE_TOLERANCE_MS)
    moment = _instant(evidence.time_utc)
    found = []
    for window_id, source, started, ended in connection.execute(
        "SELECT window_id, source, started_utc, ended_utc FROM mission_windows WHERE job_id = ? AND drone_id = ? "
        "ORDER BY window_id", (job, evidence.drone_id)
    ).fetchall():
        if _instant(started) - tolerance <= moment <= _instant(ended) + tolerance:
            found.append((window_id, source, _window_mission(connection, job, window_id)))
    return tuple(found)


def _window_mission(connection, job: int, window_id: int) -> Optional[int]:
    """The window's current mission: the mission of its latest window event (None if none, or after an unlink)."""
    row = connection.execute(
        "SELECT mission_id FROM events WHERE job_id = ? AND window_id = ? AND kind IN (?, ?, ?) "
        "ORDER BY seq DESC LIMIT 1", (job, window_id, *_WINDOW_KINDS)
    ).fetchone()
    return None if row is None else row[0]


def _data_json(outcome: Outcome) -> str:
    return json.dumps({
        "rule": RULE,
        "tolerance_ms": EVIDENCE_TOLERANCE_MS,
        "covering_windows": [{"window_id": w, "source": s, "mission_id": m} for w, s, m in outcome.covering],
    }, separators=(",", ":"))


# --- Reading ------------------------------------------------------------------------------------------------------------------


def _instant(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")


def _evidence(connection, job: int, evidence_id: int) -> _Evidence:
    row = connection.execute(
        "SELECT evidence_id, type, drone_id, time_utc, validation_status FROM evidence "
        "WHERE job_id = ? AND evidence_id = ?", (job, evidence_id)
    ).fetchone()
    if row is None:
        _require_job(connection, job)
        raise EvidenceNotFoundError(f"Job {job} has no evidence {evidence_id}.")
    return _Evidence(*row)


def _ineligible(evidence: _Evidence) -> Optional[str]:
    if evidence.status != VALID:
        return f"only valid evidence is associated; this row is {evidence.status}"
    if evidence.type not in ELIGIBLE_TYPES:
        return f"{evidence.type} evidence is not associated (P10(c) for footage)"
    if evidence.drone_id is None or evidence.time_utc is None:
        return "the evidence has no drone_id or time_utc; nothing is guessed"
    return None


def _recorded(connection, job: int, evidence_id: int) -> Optional[Recorded]:
    row = connection.execute(
        "SELECT seq, kind, link_outcome, mission_id, window_id, reason FROM events "
        "WHERE job_id = ? AND evidence_id = ? AND kind IN (?, ?, ?) ORDER BY seq DESC LIMIT 1",
        (job, evidence_id, *_LINK_KINDS),
    ).fetchone()
    return None if row is None else Recorded(*row)
