"""Stage 3 acceptance tests: change_state, get_ledger, get_events (Rev 6, change log 2026-12-12: D1-D7).

Groups:
  A. Allowed changes through change_state (P15 / D2)
  B. Forbidden changes: Python refusal, and the trigger backstop
  C. Temporary restrictions (D3), each tested on its own; TO vs FROM reassigned
  D. Missions (D2)
  E. Event and ledger consistency
  F. Input checks and error order
  G. Rollback and locking
  H. get_ledger and get_events (D4)
  I. Code guards
Stretches are put into states change_state may not reach (confirmed, reassigned)
with raw SQL events, which the accepted Stage 1b triggers allow.
"""

from __future__ import annotations

import ast
import dataclasses
import re
import sqlite3
from itertools import product
from pathlib import Path

import pytest

from app.brain import ledger, store
from app.brain.contracts import Stretch, validate_stretch_records
from app.brain.errors import BrainError, ContractError, ForbiddenTransitionError, UnknownStateError
from app.brain.states import ALLOWED_TRANSITIONS, StretchState
from app.brain.storage_errors import DatabaseRuleError, StorageError
from app.brain.tests.fake_data import build_stretch_records
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, CONFIG_BYTES, logical_snapshot

T0 = "2026-12-12T09:00:00.000Z"
T1 = "2026-12-12T10:00:00.000Z"
ROUTE = {"route_id": "R-001", "route_name": "Test line", "start_chainage_km": 0.0,
         "total_length_m": 12_000.0, "stretch_length_m": 500.0, "width_m": 40.0}
S = StretchState


def load_job(handle):
    return ledger.load_stretches(handle, route=ROUTE, stretch_records=build_stretch_records(),
                                 drone_config_name="drones.json", drone_config_bytes=CONFIG_BYTES, now_utc=T0)


@pytest.fixture
def handle(tmp_path):
    opened = store.open_database(tmp_path / "brain.db", busy_timeout_ms=BUSY_TIMEOUT_MS)
    load_job(opened)
    yield opened
    opened.close()


def add_mission(conn, drone, job=1):
    """Approve a mission by raw SQL (Stage 6 builds the real function). M1 and M4 apply."""
    trip = conn.execute("SELECT coalesce(max(trip), 0) + 1 FROM missions WHERE job_id = ? AND drone_id = ?",
                        (job, drone)).fetchone()[0]
    return conn.execute("INSERT INTO missions (job_id, drone_id, trip, approved_utc, request_json) "
                        "VALUES (?, ?, ?, ?, '{}')", (job, drone, trip, T0)).lastrowid


def raw_change(conn, stretch, frm, to, drone, trip, mission=None, job=1):
    seq = conn.execute("SELECT coalesce(max(seq), 0) + 1 FROM events WHERE job_id = ?", (job,)).fetchone()[0]
    conn.execute("INSERT INTO events (job_id, seq, time_utc, kind, stretch_id, drone_id, from_state, to_state, "
                 "reason, trip, mission_id) VALUES (?, ?, ?, 'state_change', ?, ?, ?, ?, 'setup', ?, ?)",
                 (job, seq, T0, stretch, drone, frm, to, trip, mission))


def put_in_state(conn, stretch, state, drone=1):
    """Raw-SQL path to any state. Returns (drone, trip) now held, or (None, None)."""
    if state is S.PLANNED:
        return None, None
    mission = add_mission(conn, drone)
    trip = conn.execute("SELECT trip FROM missions WHERE mission_id = ?", (mission,)).fetchone()[0]
    raw_change(conn, stretch, "planned", "assigned", drone, trip, mission)
    path = {S.ASSIGNED: [], S.IN_PROGRESS: ["in_progress"], S.NOT_SURE: ["in_progress", "not_sure"],
            S.CONFIRMED: ["in_progress", "confirmed"], S.REFLY_NEEDED: ["in_progress", "not_sure", "refly_needed"],
            S.REASSIGNED: ["reassigned"]}[state]
    current = "assigned"
    for nxt in path:
        raw_change(conn, stretch, current, nxt, drone, trip)
        current = nxt
    return drone, trip


def change(handle, stretch=1, to="assigned", mission=None, reason="test change", now=T1, job=1):
    return ledger.change_state(handle, job_id=job, stretch_id=stretch, to_state=to, reason=reason,
                               now_utc=now, mission_id=mission)


def refused(handle, error_type, **kwargs):
    before = logical_snapshot(handle.connection)
    with pytest.raises(error_type) as caught:
        change(handle, **kwargs)
    assert logical_snapshot(handle.connection) == before
    assert handle.connection.in_transaction is False
    return caught.value


def ledger_row(handle, stretch=1):
    return handle.connection.execute(
        "SELECT state, drone_id, trip FROM ledger_state WHERE job_id = 1 AND stretch_id = ?", (stretch,)).fetchone()


# --- A. Allowed changes ------------------------------------------------------------------


def test_planned_to_assigned_takes_drone_and_trip_from_the_mission(handle):
    mission = add_mission(handle.connection, drone=7)
    result = change(handle, to="assigned", mission=mission)
    assert isinstance(result, Stretch)
    assert (result.state, result.drone_id, result.trip) == (S.ASSIGNED, 7, 1)
    assert ledger_row(handle) == ("assigned", 7, 1)


def test_full_permitted_path_keeps_drone_and_trip(handle):
    mission = add_mission(handle.connection, drone=3)
    change(handle, to="assigned", mission=mission)
    for target in ("in_progress", "not_sure", "refly_needed"):
        result = change(handle, to=target)
        assert (result.state.value, result.drone_id, result.trip) == (target, 3, 1)


def test_refly_needed_to_assigned_with_the_same_drone_is_allowed(handle):
    put_in_state(handle.connection, 1, S.REFLY_NEEDED, drone=4)
    second_trip = add_mission(handle.connection, drone=4)
    result = change(handle, to="assigned", mission=second_trip)
    assert (result.state, result.drone_id, result.trip) == (S.ASSIGNED, 4, 2)


def test_state_given_as_enum_is_accepted(handle):
    mission = add_mission(handle.connection, drone=1)
    assert change(handle, to=S.ASSIGNED, mission=mission).state is S.ASSIGNED


def test_one_mission_can_cover_several_stretches(handle):
    mission = add_mission(handle.connection, drone=2)
    for stretch in (1, 2, 3):
        change(handle, stretch=stretch, to="assigned", mission=mission)
    assert {ledger_row(handle, s) for s in (1, 2, 3)} == {("assigned", 2, 1)}


# --- B. Forbidden changes ------------------------------------------------------------------

FORBIDDEN = [(a, b) for a, b in product(S, S) if b not in ALLOWED_TRANSITIONS[a]]


def test_there_are_39_forbidden_pairs():
    assert len(FORBIDDEN) == 39


@pytest.mark.parametrize(("frm", "to"), FORBIDDEN, ids=[f"{a.value}->{b.value}" for a, b in FORBIDDEN])
def test_forbidden_change_is_refused_in_python(handle, frm, to):
    put_in_state(handle.connection, 1, frm)
    mission = add_mission(handle.connection, drone=9) if to is S.ASSIGNED else None
    error = refused(handle, ForbiddenTransitionError, to=to.value, mission=mission)
    assert (error.from_state, error.to_state) == (frm.value, to.value)


@pytest.mark.parametrize(("frm", "to"), FORBIDDEN, ids=[f"{a.value}->{b.value}" for a, b in FORBIDDEN])
def test_forbidden_change_is_still_refused_by_the_database(handle, monkeypatch, frm, to):
    """Python checks bypassed: the accepted Stage 1b triggers refuse on their own."""
    monkeypatch.setattr(ledger, "check_transition", lambda a, b: None)
    monkeypatch.setattr(ledger, "_check_temporary_restrictions", lambda *args: None)
    put_in_state(handle.connection, 1, frm)
    mission = add_mission(handle.connection, drone=9) if to is S.ASSIGNED else None
    error_type = ledger.ConfirmationRestrictedError if to is S.CONFIRMED else DatabaseRuleError
    error = refused(handle, error_type, to=to.value, mission=mission)
    if to is S.CONFIRMED:
        return
    assert error.code in {"TRANSITION_NOT_ALLOWED", "CONSTRAINT"}


# --- C. Temporary restrictions (D3) -------------------------------------------------------


@pytest.mark.parametrize("frm", [S.IN_PROGRESS, S.NOT_SURE])
def test_restriction_1_blocks_every_change_to_confirmed(handle, frm):
    put_in_state(handle.connection, 1, frm)
    error = refused(handle, ledger.ConfirmationRestrictedError, to="confirmed")
    assert (error.from_state, error.to_state) == (frm.value, "confirmed")
    assert "requires B's approval" in str(error)


def test_matched_assigned_drone_evidence_allows_brain_settlement(handle):
    from app.brain import association, evidence_association, evidence_store, windows
    mission = add_mission(handle.connection, drone=1)
    change(handle, to="assigned", mission=mission)
    change(handle, to="in_progress")
    window = windows.import_window(handle, job_id=1, drone_id=1, started_utc=T1, ended_utc=T1,
                                   source="live", now_utc=T1)
    assert association.link_window(handle, job_id=1, window_id=window.window_id, now_utc=T1).linked == mission
    record = {"type": "waypoint_reached", "drone_id": 1, "time_utc": T1,
              "waypoint": 1, "source": "live"}
    imported = evidence_store.import_evidence_object(handle, job_id=1, record=record, now_utc=T1)
    association = evidence_association.associate_evidence(handle, job_id=1,
                                                          evidence_id=imported.evidence_id, now_utc=T1)
    assert association.computed.mission_id == mission
    settled = ledger.change_state(handle, job_id=1, stretch_id=1, to_state="confirmed", reason="evidence reviewed",
                                  now_utc=T1, evidence_id=imported.evidence_id)
    assert settled.state is S.CONFIRMED
    assert handle.connection.execute("SELECT evidence_id FROM events WHERE to_state='confirmed'").fetchone()[0] == imported.evidence_id


@pytest.mark.parametrize("frm", [S.ASSIGNED, S.IN_PROGRESS])
def test_restriction_2_blocks_every_change_to_reassigned(handle, frm):
    put_in_state(handle.connection, 1, frm)
    error = refused(handle, ledger.ReassignmentRestrictedError, to="reassigned")
    assert (error.from_state, error.to_state) == (frm.value, "reassigned")


def test_restriction_3_blocks_reassigned_to_assigned_with_a_different_drone(handle):
    put_in_state(handle.connection, 1, S.REASSIGNED, drone=1)
    other_drone = add_mission(handle.connection, drone=2)
    error = refused(handle, ledger.DroneChangeRestrictedError, to="assigned", mission=other_drone)
    assert (error.from_state, error.to_state) == ("reassigned", "assigned")


def test_changes_from_reassigned_are_not_blocked_by_restriction_2(handle):
    """Blocking changes TO reassigned does not block changes FROM it: the same-drone
    case reaches the database, which refuses it under the existing rule (E4)."""
    put_in_state(handle.connection, 1, S.REASSIGNED, drone=1)
    same_drone = add_mission(handle.connection, drone=1)
    error = refused(handle, DatabaseRuleError, to="assigned", mission=same_drone)
    assert error.code == "SAME_DRONE_REASSIGNED"
    assert not isinstance(error, ledger.TemporaryRestrictionError)


def test_reassigned_to_other_states_uses_the_normal_rules(handle):
    put_in_state(handle.connection, 1, S.REASSIGNED)
    refused(handle, ForbiddenTransitionError, to="in_progress")


def test_restriction_4_blocks_refly_needed_to_assigned_with_a_different_drone(handle):
    put_in_state(handle.connection, 1, S.REFLY_NEEDED, drone=1)
    other_drone = add_mission(handle.connection, drone=5)
    error = refused(handle, ledger.DroneChangeRestrictedError, to="assigned", mission=other_drone)
    assert (error.from_state, error.to_state) == ("refly_needed", "assigned")


def test_planned_to_assigned_is_not_a_drone_change(handle):
    mission = add_mission(handle.connection, drone=8)
    assert change(handle, to="assigned", mission=mission).drone_id == 8


@pytest.mark.parametrize(
    ("frm", "to", "drone"),
    [(S.ASSIGNED, "reassigned", None), (S.IN_PROGRESS, "reassigned", None),
     (S.REASSIGNED, "assigned", 2), (S.REFLY_NEEDED, "assigned", 2)],
    ids=["assigned->reassigned", "in_progress->reassigned", "reassigned->assigned_new_drone",
         "refly_needed->assigned_new_drone"],
)
def test_restrictions_are_python_only_and_triggers_unchanged(handle, monkeypatch, frm, to, drone):
    """With the restriction bypassed the database accepts the change, so the triggers were not altered."""
    monkeypatch.setattr(ledger, "_check_temporary_restrictions", lambda *args: None)
    put_in_state(handle.connection, 1, frm, drone=1)
    mission = add_mission(handle.connection, drone=drone) if drone else None
    assert change(handle, to=to, mission=mission).state.value == to


def test_restriction_errors_are_named_brain_errors():
    for error_type in (ledger.ConfirmationRestrictedError, ledger.ReassignmentRestrictedError,
                       ledger.DroneChangeRestrictedError):
        assert issubclass(error_type, ledger.TemporaryRestrictionError)
        assert issubclass(error_type, BrainError)
        assert "approval" in error_type.__doc__ or "approval" in ledger.TemporaryRestrictionError.__doc__


def test_approved_handover_requires_brain_lost_and_disarmed_status(handle):
    from app.brain import persist_drone_update
    first = add_mission(handle.connection, drone=1)
    second = add_mission(handle.connection, drone=2)
    change(handle, to="assigned", mission=first)
    change(handle, to="in_progress")
    snapshot = {"drone_id": 1, "health": "lost", "armed": False, "battery_percent": None,
                "lat": None, "lon": None, "alt_m": None, "last_heartbeat_utc": None, "last_gps_utc": None}
    persist_drone_update(handle, job_id=1, record=snapshot, received_utc=T1)
    result = ledger.approve_handover(handle, job_id=1, stretch_id=1, mission_id=second,
                                     operator_approved=True, reason="operator approved recovery", now_utc=T1)
    assert (result.state, result.drone_id, result.trip) == (S.ASSIGNED, 2, 1)
    assert [row[0] for row in handle.connection.execute(
        "SELECT to_state FROM events WHERE stretch_id=1 AND kind='state_change' ORDER BY seq").fetchall()] == [
            "assigned", "in_progress", "reassigned", "assigned"]


# --- D. Missions ----------------------------------------------------------------------


def test_assigned_needs_a_mission(handle):
    error = refused(handle, ContractError, to="assigned", mission=None)
    assert error.field == "mission_id"


@pytest.mark.parametrize("to", ["in_progress", "not_sure"])
def test_mission_is_refused_for_other_targets(handle, to):
    mission = add_mission(handle.connection, drone=1)
    put_in_state(handle.connection, 1, S.ASSIGNED if to == "in_progress" else S.IN_PROGRESS)
    error = refused(handle, ContractError, to=to, mission=mission)
    assert error.field == "mission_id"


def test_unknown_mission_is_refused(handle):
    refused(handle, ledger.MissionNotFoundError, to="assigned", mission=999)


def test_mission_from_another_job_is_refused(handle):
    load_job(handle)  # job 2
    other_job_mission = add_mission(handle.connection, drone=1, job=2)
    refused(handle, ledger.MissionNotFoundError, to="assigned", mission=other_job_mission)


def test_unapproved_mission_is_refused_by_the_database(tmp_path):
    path = tmp_path / "test_copy.db"
    first = store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    load_job(first)
    first.close()
    conn = store.connect(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    conn.execute("DROP TRIGGER m_approved_event")  # TEST COPY ONLY: a mission with no approval event
    mission = add_mission(conn, drone=1)
    writable_copy = store.StoreHandle(path, conn, True, ())
    try:
        error = refused(writable_copy, DatabaseRuleError, to="assigned", mission=mission)
        assert error.code == "MISSION_NOT_APPROVED"
    finally:
        conn.close()


# --- E. Event and ledger consistency -------------------------------------------------------


def test_one_event_is_recorded_with_exact_fields(handle):
    mission = add_mission(handle.connection, drone=6)
    before = handle.connection.execute("SELECT max(seq) FROM events").fetchone()[0]
    change(handle, stretch=4, to="assigned", mission=mission, reason="  pilot ready  ")
    rows = handle.connection.execute(
        "SELECT seq, time_utc, kind, stretch_id, drone_id, from_state, to_state, reason, trip, mission_id "
        "FROM events WHERE seq > ? ORDER BY seq", (before,)).fetchall()
    assert rows == [(before + 1, T1, "state_change", 4, 6, "planned", "assigned", "  pilot ready  ", 1, mission)]


def test_ledger_row_points_at_the_new_event(handle):
    mission = add_mission(handle.connection, drone=6)
    change(handle, to="assigned", mission=mission)
    seq = handle.connection.execute("SELECT max(seq) FROM events").fetchone()[0]
    assert handle.connection.execute(
        "SELECT last_seq, updated_utc FROM ledger_state WHERE job_id = 1 AND stretch_id = 1").fetchone() == (seq, T1)


def test_seq_stays_gap_free_across_many_changes(handle):
    mission = add_mission(handle.connection, drone=1)
    for stretch in range(1, 6):
        change(handle, stretch=stretch, to="assigned", mission=mission)
        change(handle, stretch=stretch, to="in_progress")
    seqs = [r[0] for r in handle.connection.execute("SELECT seq FROM events WHERE job_id = 1 ORDER BY seq")]
    assert seqs == list(range(1, len(seqs) + 1))


def test_other_stretches_and_jobs_are_untouched(handle):
    load_job(handle)  # job 2
    other_job = handle.connection.execute("SELECT * FROM ledger_state WHERE job_id = 2").fetchall()
    other_stretch = ledger_row(handle, 2)
    change(handle, stretch=1, to="assigned", mission=add_mission(handle.connection, drone=1))
    assert handle.connection.execute("SELECT * FROM ledger_state WHERE job_id = 2").fetchall() == other_job
    assert ledger_row(handle, 2) == other_stretch


def test_event_time_is_stored_exactly_and_may_be_earlier_than_the_last(handle):
    """D7: no ordering rule on event times is added."""
    change(handle, to="assigned", mission=add_mission(handle.connection, drone=1), now="2020-01-01T00:00:00.000Z")
    assert handle.connection.execute("SELECT time_utc FROM events ORDER BY seq DESC LIMIT 1").fetchone() == (
        "2020-01-01T00:00:00.000Z",)


# --- F. Input checks -------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["job", "stretch"])
@pytest.mark.parametrize("value", [0, -1, True, 1.0, "1", None], ids=["zero", "negative", "bool", "float", "text", "none"])
def test_bad_ids_are_refused(handle, field, value):
    error = refused(handle, ContractError, **{field: value}, to="in_progress")
    assert error.field == f"{field}_id"


@pytest.mark.parametrize("value", ["Assigned", " assigned", "flying", "", None, 3])
def test_unknown_state_is_refused(handle, value):
    refused(handle, UnknownStateError, to=value)


@pytest.mark.parametrize("reason", ["", "   ", None, 5])
def test_reason_must_be_non_blank_text(handle, reason):
    error = refused(handle, ContractError, to="assigned", mission=1, reason=reason)
    assert error.field == "reason"


@pytest.mark.parametrize("now", ["2026-12-12T10:00:00Z", "2026-12-12T10:00:00.000+05:30", "2026-02-30T10:00:00.000Z", None])
def test_bad_time_is_refused(handle, now):
    error = refused(handle, ContractError, to="assigned", mission=1, now=now)
    assert error.field == "now_utc"


def test_unknown_job_is_refused(handle):
    refused(handle, ledger.JobNotFoundError, job=99, to="in_progress")


def test_unknown_stretch_is_refused(handle):
    refused(handle, ledger.StretchNotFoundError, stretch=99, to="in_progress")


def test_lookup_errors_are_brain_errors():
    for error_type in (ledger.JobNotFoundError, ledger.StretchNotFoundError, ledger.MissionNotFoundError):
        assert issubclass(error_type, BrainError) and issubclass(error_type, LookupError)


def read_only_copy(tmp_path):
    path = tmp_path / "altered.db"
    writable = store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    load_job(writable)
    writable.close()
    raw = sqlite3.connect(path)
    raw.execute("DROP TRIGGER e5_once")
    raw.commit()
    raw.close()
    return store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)


def test_read_only_handle_is_refused_before_any_check(tmp_path):
    read_only = read_only_copy(tmp_path)
    try:
        assert not read_only.writable
        with pytest.raises(ledger.DatabaseReadOnlyError):
            ledger.change_state(read_only, job_id=None, stretch_id=None, to_state=None, reason=None,
                                now_utc=None, mission_id=None)
    finally:
        read_only.close()


# --- G. Rollback and locking -----------------------------------------------------------------


def test_failed_read_back_saves_nothing(handle, monkeypatch):
    def failing(*args):
        raise StorageError("simulated read-back mismatch")

    monkeypatch.setattr(ledger, "_check_changed_row", failing)
    mission = add_mission(handle.connection, drone=1)
    refused(handle, StorageError, to="assigned", mission=mission)
    assert ledger_row(handle) == ("planned", None, None)


def test_read_back_check_detects_a_mismatch(handle):
    with pytest.raises(StorageError, match="read-back"):
        ledger._check_changed_row(handle.connection, 1, 1, S.ASSIGNED, 1, 1, 2, T1)


def test_locked_database_gives_a_translated_error_and_saves_nothing(tmp_path):
    path = tmp_path / "locked.db"
    writer = store.open_database(path, busy_timeout_ms=50)
    load_job(writer)
    mission = add_mission(writer.connection, drone=1)
    other = sqlite3.connect(path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageError) as caught:
            change(writer, to="assigned", mission=mission)
        assert "locked" in str(caught.value) and not isinstance(caught.value, DatabaseRuleError)
        assert writer.connection.in_transaction is False
        other.execute("ROLLBACK")
        assert ledger_row(writer) == ("planned", None, None)
        assert change(writer, to="assigned", mission=mission).state is S.ASSIGNED
    finally:
        other.close()
        writer.close()


# --- H. get_ledger and get_events -------------------------------------------------------------


def test_get_ledger_after_load_matches_the_loaded_stretches(handle):
    stretches = ledger.get_ledger(handle, job_id=1)
    assert stretches == validate_stretch_records(build_stretch_records())
    assert [s.stretch_id for s in stretches] == list(range(1, 25))


def test_get_ledger_reflects_changes(handle):
    change(handle, stretch=3, to="assigned", mission=add_mission(handle.connection, drone=5))
    stretch = ledger.get_ledger(handle, job_id=1)[2]
    assert (stretch.stretch_id, stretch.state, stretch.drone_id, stretch.trip) == (3, S.ASSIGNED, 5, 1)
    assert stretch.to_record()["state"] == "assigned"


def test_get_ledger_is_in_chainage_order(tmp_path):
    handle = store.open_database(tmp_path / "b.db", busy_timeout_ms=BUSY_TIMEOUT_MS)
    records = [dict(r) for r in build_stretch_records()[:2]]
    records[0]["stretch_id"], records[1]["stretch_id"] = 9, 4
    ledger.load_stretches(handle, route=dict(ROUTE, total_length_m=1000.0), stretch_records=records,
                          drone_config_name="d.json", drone_config_bytes=b"x", now_utc=T0)
    assert [s.stretch_id for s in ledger.get_ledger(handle, job_id=1)] == [9, 4]
    handle.close()


def test_events_have_exactly_seq_and_the_seven_contract_fields():
    assert [f.name for f in dataclasses.fields(ledger.EventRecord)] == [
        "seq", "time_utc", "kind", "stretch_id", "drone_id", "from_state", "to_state", "reason"]


def test_get_events_returns_the_job_in_seq_order_without_internal_fields(handle):
    mission = add_mission(handle.connection, drone=2)
    change(handle, stretch=1, to="assigned", mission=mission)
    events = ledger.get_events(handle, job_id=1)
    assert [e.seq for e in events] == list(range(1, 28))
    assert [e.kind for e in events[:2]] == ["job_created", "stretch_loaded"]
    assert events[-1] == ledger.EventRecord(27, T1, "state_change", 1, 2, "planned", "assigned", "test change")
    record = events[-1].to_record()
    assert set(record) == {"seq", "time_utc", "kind", "stretch_id", "drone_id", "from_state", "to_state", "reason"}
    assert not hasattr(events[-1], "event_id") and not hasattr(events[-1], "mission_id")


def test_get_events_for_one_stretch(handle):
    change(handle, stretch=2, to="assigned", mission=add_mission(handle.connection, drone=2))
    events = ledger.get_events(handle, job_id=1, stretch_id=2)
    assert [(e.kind, e.to_state) for e in events] == [("stretch_loaded", "planned"), ("state_change", "assigned")]


def test_get_events_unknown_job_or_stretch(handle):
    with pytest.raises(ledger.JobNotFoundError):
        ledger.get_events(handle, job_id=5)
    with pytest.raises(ledger.StretchNotFoundError):
        ledger.get_events(handle, job_id=1, stretch_id=99)
    with pytest.raises(ledger.JobNotFoundError):
        ledger.get_ledger(handle, job_id=5)
    with pytest.raises(ContractError):
        ledger.get_ledger(handle, job_id="1")


def test_reads_work_on_a_read_only_handle(tmp_path):
    read_only = read_only_copy(tmp_path)
    try:
        assert len(ledger.get_ledger(read_only, job_id=1)) == 24
        assert len(ledger.get_events(read_only, job_id=1)) == 25
    finally:
        read_only.close()


# --- I. Code guards ----------------------------------------------------------------------------

BRAIN_DIR = Path(ledger.__file__).parent


def _strings(path):
    return [n.value for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def test_only_ledger_inserts_state_change_events():
    offenders = [p.name for p in BRAIN_DIR.glob("*.py") if p.name != "ledger.py"
                 for text in _strings(p) if re.search(r"INSERT\s+INTO\s+events", text, re.I) and "state_change" in text]
    assert offenders == []


def test_ledger_inserts_state_change_in_one_place_only():
    inserts = [t for t in _strings(BRAIN_DIR / "ledger.py") if t.startswith("INSERT INTO events")]
    assert len(inserts) == 1 and "'state_change'" in inserts[0]
