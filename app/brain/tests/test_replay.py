"""Stage 4: replay, reconciliation and the two replay views (R1-R12, R16).

Groups:
  A. Clean histories
  B. One planted case per finding code
  C. Recorded chain vs trusted state (R5, Examples A-C)
  D. Trust boundaries: gaps and FIRST_EVENT (R6)
  E. seq is the only order (Rev6 change 5)
  F. replay_to_seq and view_as_of_time (rev 5 fix 5; R9, R10)
  G. Inputs and errors
  H. Python rules agree with the transition table
  I. Code guards
Bad history is planted on a copy with the triggers removed (replay_helpers).
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from pathlib import Path

import pytest

from app.brain import event_log as el
from app.brain import ledger, schema, store
from app.brain.errors import ContractError
from app.brain.states import ALLOWED_TRANSITIONS, StretchState
from app.brain.storage_errors import DatabaseRefusedError
from app.brain.tests.replay_helpers import (
    LOADED_LAST_SEQ, T0, T1, T2, add_mission, input_record, insert_stretch_row, new_job_db, raw_change,
    raw_event, triggers_removed, writer,
)
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, insert_evidence, insert_job, insert_window

B = BUSY_TIMEOUT_MS
S = StretchState


def last(path: Path, job: int = 1) -> int:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("SELECT coalesce(max(seq), 0) FROM events WHERE job_id = ?", (job,)).fetchone()[0]
    finally:
        conn.close()


def upto(path: Path, seq: int | None = None, job: int = 1) -> el.ReplayReport:
    return el.replay_to_seq(path, job_id=job, seq=last(path, job) if seq is None else seq, busy_timeout_ms=B)


def reconcile(path: Path, job: int = 1) -> el.ReplayReport:
    return el.reconcile_job(path, job_id=job, busy_timeout_ms=B)


def codes(report: el.ReplayReport) -> list[str]:
    return [f.code for f in report.findings]


def item(report: el.ReplayReport, stretch_id: int) -> el.ReplayedStretch:
    return next(s for s in report.ledger if s.stretch_id == stretch_id)


@pytest.fixture
def db(tmp_path):
    return new_job_db(tmp_path / "brain.db")


@pytest.fixture
def assigned(db):
    """Mission 1 (drone 3, trip 1) approved at seq 26; stretch 1 planned -> assigned at seq 27."""
    conn = writer(db)
    try:
        mission = add_mission(conn, 3)
        raw_change(conn, 1, "planned", "assigned", 3, 1, mission)
    finally:
        conn.close()
    return db, mission


# --- A. Clean histories ---------------------------------------------------------------------


def test_clean_history_has_no_findings_and_matches_get_ledger(db):
    handle = store.open_database(db, busy_timeout_ms=B)
    try:
        conn = handle.connection
        mission = add_mission(conn, 3)
        for target in ("assigned", "in_progress", "not_sure"):
            ledger.change_state(handle, job_id=1, stretch_id=1, to_state=target, reason="r", now_utc=T1,
                                mission_id=mission if target == "assigned" else None)
        ledger.change_state(handle, job_id=1, stretch_id=2, to_state="assigned", reason="r", now_utc=T1,
                            mission_id=mission)
        report = reconcile(db)
        assert report.findings == ()
        assert report.history_complete and report.trusted_through_seq == report.up_to_seq == last(db)
        assert tuple(s.stretch for s in report.ledger) == ledger.get_ledger(handle, job_id=1)
        for s in report.ledger:
            assert s.state_trustworthy and s.local_corruption_from_seq is None
            assert (s.recorded_state, s.recorded_drone_id, s.recorded_trip) == (
                s.stretch.state, s.stretch.drone_id, s.stretch.trip)
            assert s.trusted_last_seq == s.recorded_last_seq
    finally:
        handle.close()


def test_states_reached_by_raw_sql_are_history_not_findings(assigned):
    """D3's temporary restrictions are write rules only: confirmed and reassigned are legal history."""
    db, mission = assigned
    conn = writer(db)
    try:
        raw_change(conn, 1, "assigned", "in_progress", 3, 1)
        raw_change(conn, 1, "in_progress", "confirmed", 3, 1)
        raw_change(conn, 2, "planned", "assigned", 3, 1, mission)
        raw_change(conn, 2, "assigned", "reassigned", 3, 1)
    finally:
        conn.close()
    report = reconcile(db)
    assert report.findings == ()
    assert item(report, 1).stretch.state is S.CONFIRMED and item(report, 2).stretch.state is S.REASSIGNED


def test_replay_to_last_seq_equals_reconcile_on_a_clean_history(assigned):
    db, _ = assigned
    assert upto(db) == reconcile(db)


def test_jobs_are_replayed_independently(tmp_path):
    db = new_job_db(tmp_path / "two.db", jobs=2)
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "assigned", "in_progress", 3, 1, job=2)
    assert reconcile(db, 1).findings == ()
    assert "MISSING_LOAD" not in codes(reconcile(db, 2))
    assert "STATE_MISMATCH" in codes(upto(db, job=2))


# --- B. One planted case per finding ----------------------------------------------------------


def test_missing_load(assigned):
    db, mission = assigned
    with triggers_removed(db) as raw:
        insert_stretch_row(raw, 99, 30_000.0)
        seq = raw_change(raw, 99, "planned", "assigned", 3, 1, mission)
    report = upto(db)
    assert codes(report) == ["MISSING_LOAD"]
    finding = report.findings[0]
    assert (finding.seq, finding.stretch_id, finding.severity) == (seq, 99, "corruption")
    s = item(report, 99)
    assert s.stretch is None and s.local_corruption_from_seq == seq and s.recorded_state is S.ASSIGNED


def test_duplicate_load(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        seq = raw_event(raw, kind="stretch_loaded", stretch_id=2, to_state="planned", data_json=input_record(raw, 2))
    report = upto(db)
    assert codes(report) == ["DUPLICATE_LOAD"]
    s = item(report, 2)
    assert s.local_corruption_from_seq == seq and s.trusted_last_seq < seq and not s.state_trustworthy


def test_duplicate_change(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        seq = raw_change(raw, 1, "planned", "assigned", 3, 1, 1)
    assert [(f.code, f.seq, f.stretch_id) for f in upto(db).findings] == [("DUPLICATE_CHANGE", seq, 1)]


def test_state_mismatch(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "in_progress", "not_sure", 3, 1)
    assert codes(upto(db)) == ["STATE_MISMATCH"]


def test_illegal_transition(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "assigned", "confirmed", 3, 1)
    assert codes(upto(db)) == ["ILLEGAL_TRANSITION"]


def _drone_change(raw, mission):
    raw_change(raw, 1, "assigned", "in_progress", 4, 1)


def _trip_change(raw, mission):
    raw_change(raw, 1, "assigned", "in_progress", 3, 2)


def _unapproved_mission(raw, mission):
    unapproved = raw.execute("INSERT INTO missions (job_id, drone_id, trip, approved_utc, request_json) "
                             "VALUES (1, 5, 1, ?, '{}')", (T0,)).lastrowid  # M4 removed: no approval event
    raw_change(raw, 2, "planned", "assigned", 5, 1, unapproved)


def _mission_of_another_drone(raw, mission):
    raw_change(raw, 2, "planned", "assigned", 4, 1, mission)


@pytest.mark.parametrize("plant", [_drone_change, _trip_change, _unapproved_mission, _mission_of_another_drone])
def test_drone_trip_rule(assigned, plant):
    db, mission = assigned
    with triggers_removed(db) as raw:
        plant(raw, mission)
    assert codes(upto(db)) == ["DRONE_TRIP_RULE"]


def test_drone_trip_rule_reassigned_to_assigned_needs_a_new_drone(assigned):
    db, _ = assigned
    conn = writer(db)
    try:
        raw_change(conn, 1, "assigned", "reassigned", 3, 1)
        same_drone = add_mission(conn, 3, approved_utc=T1)
    finally:
        conn.close()
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "reassigned", "assigned", 3, 2, same_drone)
    assert codes(upto(db)) == ["DRONE_TRIP_RULE"]


def _record(**changes):
    record = {"stretch_id": 60, "start_chainage_m": 30_000.0, "end_chainage_m": 30_500.0,
              "centreline_points": [[19.0, 72.0], [19.1, 72.0]], "width_m": 40.0,
              "state": "planned", "drone_id": None, "trip": None}
    record.update(changes)
    return record


@pytest.mark.parametrize("case", ["missing_field", "not_new", "other_id", "row_json_differs", "row_columns_differ",
                                  "no_row"])
def test_bad_input_record(assigned, case):
    db, _ = assigned
    with triggers_removed(db, foreign_keys=(case != "no_row")) as raw:
        record = _record()
        if case == "missing_field":
            del record["width_m"]
        if case == "not_new":
            record = _record(state="assigned", drone_id=1, trip=1)
        if case == "other_id":
            record = _record(stretch_id=61)
        text = json.dumps(record)
        if case == "row_json_differs":
            insert_stretch_row(raw, 60, 30_000.0, record=record, input_json=json.dumps(record, indent=1))
        elif case == "row_columns_differ":
            insert_stretch_row(raw, 60, 31_000.0, record=record, input_json=text)  # row at 31 km, record at 30 km
        elif case != "no_row":
            insert_stretch_row(raw, 60, 30_000.0, record=_record(), input_json=text)
        seq = raw_event(raw, kind="stretch_loaded", stretch_id=60, to_state="planned", data_json=text)
    report = upto(db)
    assert codes(report) == ["BAD_INPUT_RECORD"]
    s = item(report, 60)
    assert s.stretch is None and s.local_corruption_from_seq == seq and s.recorded_state is S.PLANNED


def test_orphan_stretch_is_a_reconciliation_finding(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        insert_stretch_row(raw, 80, 40_000.0)
    assert codes(upto(db)) == []
    report = reconcile(db)
    assert [(f.code, f.seq, f.stretch_id) for f in report.findings] == [("ORPHAN_STRETCH", None, 80)]
    assert item(report, 80).stretch is None and not item(report, 80).state_trustworthy


@pytest.mark.parametrize("sql", [
    "UPDATE ledger_state SET state = 'in_progress' WHERE stretch_id = 1",
    "UPDATE ledger_state SET drone_id = 4 WHERE stretch_id = 1",
    "UPDATE ledger_state SET last_seq = 26 WHERE stretch_id = 1",
    "DELETE FROM ledger_state WHERE stretch_id = 1",
], ids=["state", "drone", "last_seq", "row_missing"])
def test_ledger_mismatch(assigned, sql):
    db, _ = assigned
    with triggers_removed(db) as raw:
        raw.execute(sql)
    assert codes(upto(db)) == []
    report = reconcile(db)
    assert [(f.code, f.seq, f.stretch_id) for f in report.findings] == [("LEDGER_MISMATCH", None, 1)]
    assert item(report, 1).state_trustworthy  # the history is sound; the stored row is not


def test_sequence_gap(assigned):
    db, mission = assigned
    with triggers_removed(db) as raw:
        raw_change(raw, 2, "planned", "assigned", 3, 1, mission, seq=29)
    report = upto(db)
    assert [(f.code, f.seq, f.stretch_id) for f in report.findings] == [("SEQUENCE_GAP", None, None)]
    assert report.job_findings == report.findings


@pytest.fixture
def linked(assigned):
    """Window 1 (drone 3) linked to mission 1; mission 2 (drone 3) approved; evidence 1 (drone 3)."""
    db, mission = assigned
    conn = writer(db)
    try:
        window = insert_window(conn, drone_id=3)
        raw_event(conn, kind="window_linked", drone_id=3, mission_id=mission, window_id=window)
        second = add_mission(conn, 3, approved_utc=T1)
        evidence = insert_evidence(conn, drone_id=3)
    finally:
        conn.close()
    return db, mission, second, window, evidence


def _link(conn, mission, window, evidence):
    return raw_event(conn, kind="evidence_linked", drone_id=3, evidence_id=evidence, mission_id=mission,
                     window_id=window, link_outcome="matched")


def test_matched_link_to_the_windows_mission_is_consistent(linked):
    db, mission, _, window, evidence = linked
    conn = writer(db)
    try:
        _link(conn, mission, window, evidence)
    finally:
        conn.close()
    assert reconcile(db).findings == ()


def test_link_inconsistent(linked):
    db, _, second, window, evidence = linked
    with triggers_removed(db) as raw:
        seq = _link(raw, second, window, evidence)
    report = upto(db)
    assert [(f.code, f.seq, f.stretch_id) for f in report.findings] == [("LINK_INCONSISTENT", seq, None)]
    assert all(s.state_trustworthy for s in report.ledger)  # a link changes no stretch state


def test_link_follows_relinks_and_unlinks_in_seq_order(linked):
    db, mission, second, window, evidence = linked
    conn = writer(db)
    try:
        raw_event(conn, kind="window_relinked_by_operator", drone_id=3, mission_id=second, window_id=window,
                  data_json=json.dumps({"previous_mission_id": mission}))
        _link(conn, second, window, evidence)  # consistent after the relink
    finally:
        conn.close()
    with triggers_removed(db) as raw:
        old = _link(raw, mission, window, evidence)  # the old mission: inconsistent
        raw_event(raw, kind="window_unlinked_by_operator", drone_id=3, window_id=window)
        unlinked = _link(raw, second, window, evidence)
        other_window = insert_window(raw, drone_id=3)
        never = _link(raw, second, other_window, evidence)
    found = [(f.code, f.seq) for f in upto(db).findings]
    assert found == [("LINK_INCONSISTENT", old), ("LINK_INCONSISTENT", unlinked), ("LINK_INCONSISTENT", never)]


def test_time_order_is_a_warning_only(assigned):
    db, mission = assigned
    conn = writer(db)
    try:
        seq = raw_change(conn, 2, "planned", "assigned", 3, 1, mission, time_utc="2026-12-12T08:00:00.000Z")
    finally:
        conn.close()
    report = reconcile(db)
    assert [(f.code, f.severity, f.seq, f.stretch_id) for f in report.findings] == [
        ("TIME_ORDER", "warning", seq, 2)]
    assert not report.has_corruption and all(s.state_trustworthy for s in report.ledger)


# --- C. Recorded chain vs trusted state (R5) ----------------------------------------------------


def _s1(report):
    s = item(report, 1)
    trusted = (s.stretch.state.value, s.trusted_last_seq) if s.stretch else None
    return trusted, (s.recorded_state.value, s.recorded_last_seq), s.local_corruption_from_seq


def test_example_a_state_mismatch_then_valid_continuation(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "in_progress", "not_sure", 3, 1)  # 28
        raw_change(raw, 1, "not_sure", "refly_needed", 3, 1)  # 29
    assert _s1(upto(db, 27)) == (("assigned", 27), ("assigned", 27), None)
    r28 = upto(db, 28)
    assert [(f.code, f.seq) for f in r28.findings] == [("STATE_MISMATCH", 28)]
    assert _s1(r28) == (("assigned", 27), ("not_sure", 28), 28)
    r29 = upto(db, 29)
    assert [(f.code, f.seq) for f in r29.findings] == [("STATE_MISMATCH", 28)]
    assert _s1(r29) == (("assigned", 27), ("refly_needed", 29), 28)
    assert not item(r29, 1).state_trustworthy and item(r29, 2).state_trustworthy


def test_example_b_state_mismatch_then_independent_illegal_change(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "in_progress", "not_sure", 3, 1)  # 28
        raw_change(raw, 1, "not_sure", "in_progress", 3, 1)  # 29
    report = upto(db)
    assert [(f.code, f.seq) for f in report.findings] == [("STATE_MISMATCH", 28), ("ILLEGAL_TRANSITION", 29)]
    assert _s1(report) == (("assigned", 27), ("in_progress", 29), 28)


def test_example_c_duplicate_change_replaces_state_mismatch(assigned):
    db, _ = assigned
    conn = writer(db)
    try:
        raw_change(conn, 1, "assigned", "in_progress", 3, 1)  # 28, legal
    finally:
        conn.close()
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "assigned", "in_progress", 3, 1)  # 29, duplicate of 28
        raw_change(raw, 1, "in_progress", "not_sure", 3, 1)  # 30, valid against R
    assert [(f.code, f.seq) for f in upto(db, 29).findings] == [("DUPLICATE_CHANGE", 29)]
    assert _s1(upto(db, 29)) == (("in_progress", 28), ("in_progress", 29), 29)
    report = upto(db)
    assert [(f.code, f.seq) for f in report.findings] == [("DUPLICATE_CHANGE", 29)]
    assert _s1(report) == (("in_progress", 28), ("not_sure", 30), 29)


def test_independent_overlapping_codes_are_all_reported(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        seq = raw_change(raw, 1, "planned", "confirmed", 4, 1)
    assert sorted(codes(upto(db))) == ["DRONE_TRIP_RULE", "ILLEGAL_TRANSITION", "STATE_MISMATCH"]
    assert {f.seq for f in upto(db).findings} == {seq}


def test_trust_is_never_restored_by_a_later_matching_history(assigned):
    """R returns to exactly T's values, yet the stretch stays untrusted (corruption marker never cleared)."""
    db, _ = assigned
    conn = writer(db)
    try:
        raw_change(conn, 1, "assigned", "reassigned", 3, 1)  # 28: trusted reassigned
    finally:
        conn.close()
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "reassigned", "in_progress", 3, 1)  # 29: illegal
        raw_change(raw, 1, "in_progress", "reassigned", 3, 1)  # 30: legal; R equals T again
    report = upto(db)
    s = item(report, 1)
    assert (s.stretch.state, s.trusted_last_seq) == (S.REASSIGNED, 28)
    assert (s.recorded_state, s.recorded_drone_id, s.recorded_trip) == (S.REASSIGNED, 3, 1)
    assert s.local_corruption_from_seq == 29 and not s.state_trustworthy


# --- D. Trust boundaries (R6) ----------------------------------------------------------------------


def test_gap_example_two_stretches(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "assigned", "in_progress", 3, 1, seq=29)  # seq 28 missing
    report = upto(db)
    assert codes(report) == ["SEQUENCE_GAP"]
    assert (report.history_complete, report.trusted_through_seq) == (False, 27)
    s1, s2 = item(report, 1), item(report, 2)
    assert (s1.stretch.state, s1.trusted_last_seq, s1.recorded_state, s1.recorded_last_seq) == (
        S.ASSIGNED, 27, S.IN_PROGRESS, 29)
    assert s1.local_corruption_from_seq is None and not s1.state_trustworthy
    assert s2.stretch.state is S.PLANNED and not s2.state_trustworthy
    assert not any(s.state_trustworthy for s in report.ledger)
    assert "event(s) 28 missing" in report.label and "only up to event 27" in report.label
    prefix = upto(db, 27)
    assert prefix.findings == () and all(s.state_trustworthy for s in prefix.ledger)
    assert tuple(s.stretch for s in prefix.ledger) == tuple(s.stretch for s in report.ledger)


def test_events_after_a_gap_are_still_checked(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "assigned", "confirmed", 3, 1, seq=29)
    assert codes(upto(db)) == ["ILLEGAL_TRANSITION", "SEQUENCE_GAP"]


def test_local_corruption_before_a_gap(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "in_progress", "not_sure", 3, 1)  # 28 mismatch
        raw_change(raw, 2, "planned", "assigned", 3, 1, 1, seq=30)  # 29 missing
    report = upto(db)
    assert report.trusted_through_seq == 28 and item(report, 1).local_corruption_from_seq == 28
    assert item(report, 2).stretch.state is S.PLANNED  # event 30 lies beyond the trust bound


def _second_job(raw) -> int:
    return insert_job(raw)  # J4 removed: the job has no events of its own


def _load(raw, job, stretch, start, seq):
    text = insert_stretch_row(raw, stretch, start, job=job)
    return raw_event(raw, kind="stretch_loaded", job=job, seq=seq, stretch_id=stretch, to_state="planned",
                     data_json=text)


def test_first_event_case_a_load_at_seq_1_is_never_trusted(db):
    with triggers_removed(db) as raw:
        job = _second_job(raw)
        _load(raw, job, 1, 0.0, 1)
        _load(raw, job, 2, 500.0, 2)
    report = upto(db, job=job)
    assert [(f.code, f.seq, f.stretch_id) for f in report.findings] == [("FIRST_EVENT", 1, 1)]
    assert (report.history_complete, report.trusted_through_seq) == (True, 2)
    s1, s2 = item(report, 1), item(report, 2)
    assert s1.stretch is None and s1.local_corruption_from_seq == 1 and s1.recorded_state is S.PLANNED
    assert s2.state_trustworthy


def test_first_event_case_b_first_event_is_seq_2(db):
    with triggers_removed(db) as raw:
        job = _second_job(raw)
        _load(raw, job, 1, 0.0, 2)
    report = upto(db, job=job)
    assert sorted((f.code, f.seq) for f in report.findings) == [("FIRST_EVENT", None), ("SEQUENCE_GAP", None)]
    assert (report.history_complete, report.trusted_through_seq) == (False, 0)
    assert all(s.stretch is None for s in report.ledger) and item(report, 1).recorded_state is S.PLANNED


def test_first_event_case_c_empty_event_stream(db):
    with triggers_removed(db) as raw:
        job = _second_job(raw)
    for report in (reconcile(db, job), upto(db, 0, job)):
        assert [(f.code, f.seq, f.stretch_id) for f in report.findings] == [("FIRST_EVENT", None, None)]
        assert (report.history_complete, report.trusted_through_seq, report.ledger) == (False, 0, ())


def test_first_event_case_d_job_created_later(db):
    with triggers_removed(db) as raw:
        seq = raw_event(raw, kind="job_created")
    report = upto(db)
    assert [(f.code, f.seq, f.stretch_id) for f in report.findings] == [("FIRST_EVENT", seq, None)]
    assert report.history_complete and all(s.state_trustworthy for s in report.ledger)


def test_replay_to_zero_on_a_normal_job_is_an_empty_complete_ledger(db):
    report = upto(db, 0)
    assert (report.findings, report.ledger, report.history_complete) == ((), (), True)
    assert report.label == "As recorded, up to event 0"


# --- E. seq is the only order -----------------------------------------------------------------------


def test_event_id_order_is_ignored(assigned):
    db, _ = assigned
    before = (upto(db), reconcile(db))
    with triggers_removed(db) as raw:
        raw.execute("UPDATE events SET event_id = 1000000 - event_id")
        order = [r[0] for r in raw.execute("SELECT seq FROM events ORDER BY event_id")]
    assert order == sorted(order, reverse=True)
    assert (upto(db), reconcile(db)) == before and before[1].findings == ()


# --- F. The two views ---------------------------------------------------------------------------------


def view(path, as_of, job=1):
    return el.view_as_of_time(path, job_id=job, as_of_utc=as_of, busy_timeout_ms=B)


def test_view_with_ordered_clocks_equals_replay_to_the_matching_seq(assigned):
    db, _ = assigned
    v = view(db, "2026-12-12T09:30:00.000Z")
    assert (v.stopped_at_seq, v.earlier_timestamp_seqs, v.warnings) == (26, (), ())
    assert v.report == upto(db, 26)
    assert v.label == "As of 2026-12-12T09:30:00.000Z (by recorded clock)"


@pytest.fixture
def clock_step(assigned):
    """Event 28 at 11:00, then event 29 recorded earlier, at 10:30 (D7 allows this)."""
    db, _ = assigned
    conn = writer(db)
    try:
        raw_change(conn, 1, "assigned", "in_progress", 3, 1, time_utc=T2)
        raw_change(conn, 1, "in_progress", "not_sure", 3, 1, time_utc="2026-12-12T10:30:00.000Z")
    finally:
        conn.close()
    return db


def test_view_after_a_clock_step_back_stops_before_the_later_event(clock_step):
    v = view(clock_step, "2026-12-12T10:45:00.000Z")
    assert (v.stopped_at_seq, v.earlier_timestamp_seqs) == (27, (29,))
    assert [(w.code, w.seq) for w in v.warnings] == [("TIME_ORDER", 29)]
    assert v.report == upto(clock_step, 27)
    assert v.label == "As of 2026-12-12T10:45:00.000Z (by recorded clock); 1 later events have earlier timestamps"


def test_replay_to_seq_ignores_timestamps(clock_step):
    report = upto(clock_step)
    assert item(report, 1).stretch.state is S.NOT_SURE and not report.has_corruption
    assert [(f.code, f.seq) for f in report.findings] == [("TIME_ORDER", 29)]


def test_view_before_the_first_event_is_empty(assigned):
    db, _ = assigned
    v = view(db, "2020-01-01T00:00:00.000Z")
    assert (v.stopped_at_seq, v.report.ledger) == (0, ()) and v.report == upto(db, 0)


def test_view_after_the_last_event_equals_full_replay(clock_step):
    v = view(clock_step, "2030-01-01T00:00:00.000Z")
    assert v.stopped_at_seq == 29 and v.report == upto(clock_step) and v.earlier_timestamp_seqs == ()


def test_unreadable_event_time(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        seq = raw_change(raw, 1, "assigned", "in_progress", 3, 1, time_utc="yesterday")
    v = view(db, "2030-01-01T00:00:00.000Z")
    assert v.stopped_at_seq == seq - 1 and [(w.code, w.seq) for w in v.warnings] == [("TIME_ORDER", seq)]
    report = upto(db)
    assert [(f.code, f.severity, f.seq) for f in report.findings] == [("TIME_ORDER", "warning", seq)]
    assert item(report, 1).stretch.state is S.IN_PROGRESS


@pytest.mark.parametrize("value", ["2026-12-12T10:00:00Z", "2026-02-30T10:00:00.000Z", None, 5])
def test_view_time_must_be_a_p12_time(assigned, value):
    db, _ = assigned
    with pytest.raises(ContractError):
        view(db, value)


# --- G. Inputs and errors -------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [0, -1, True, 1.0, "1", None])
def test_bad_job_id(db, value):
    with pytest.raises(ContractError):
        el.replay_to_seq(db, job_id=value, seq=1, busy_timeout_ms=B)
    with pytest.raises(ContractError):
        el.reconcile_job(db, job_id=value, busy_timeout_ms=B)


def test_unknown_job(db):
    with pytest.raises(ledger.JobNotFoundError):
        el.replay_to_seq(db, job_id=9, seq=0, busy_timeout_ms=B)
    with pytest.raises(ledger.JobNotFoundError):
        el.reconcile_job(db, job_id=9, busy_timeout_ms=B)
    with pytest.raises(ledger.JobNotFoundError):
        view(db, T1, job=9)


@pytest.mark.parametrize("seq", [-1, LOADED_LAST_SEQ + 1])
def test_seq_out_of_range(db, seq):
    with pytest.raises(el.SeqOutOfRangeError):
        el.replay_to_seq(db, job_id=1, seq=seq, busy_timeout_ms=B)


@pytest.mark.parametrize("seq", [True, 1.0, "3", None])
def test_seq_must_be_a_whole_number(db, seq):
    with pytest.raises(ContractError):
        el.replay_to_seq(db, job_id=1, seq=seq, busy_timeout_ms=B)


def test_missing_file_is_not_created(tmp_path):
    path = tmp_path / "none.db"
    with pytest.raises(el.ReplayOpenError):
        el.reconcile_job(path, job_id=1, busy_timeout_ms=B)
    assert not path.exists()


def test_a_non_astragrid_file_is_refused(tmp_path):
    path = tmp_path / "other.db"
    sqlite3.connect(str(path)).execute("CREATE TABLE t (x)").connection.close()
    with pytest.raises(DatabaseRefusedError) as caught:
        el.reconcile_job(path, job_id=1, busy_timeout_ms=B)
    assert not isinstance(caught.value, el.ReplayOpenError)


def test_replay_runs_on_an_altered_schema_and_reports_no_schema_code(assigned):
    """R2/R12: replay checks identity, not the schema; SCHEMA_ALTERED belongs to the opening checks."""
    db, _ = assigned
    with triggers_removed(db, restore=False):
        pass
    report = reconcile(db)
    assert report.findings == () and "SCHEMA_ALTERED" not in el.CORRUPTION_CODES


# --- H. Transition rules agree with F8a for all 49 state pairs -----------------------------------------

_PATHS = {
    S.PLANNED: [], S.ASSIGNED: [("planned", "assigned")],
    S.IN_PROGRESS: [("planned", "assigned"), ("assigned", "in_progress")],
    S.NOT_SURE: [("planned", "assigned"), ("assigned", "in_progress"), ("in_progress", "not_sure")],
    S.CONFIRMED: [("planned", "assigned"), ("assigned", "in_progress"), ("in_progress", "confirmed")],
    S.REFLY_NEEDED: [("planned", "assigned"), ("assigned", "in_progress"), ("in_progress", "not_sure"),
                     ("not_sure", "refly_needed")],
    S.REASSIGNED: [("planned", "assigned"), ("assigned", "reassigned")],
}
ALL_PAIRS = [(a, b) for a in S for b in S]


def _plant_change_to_planned(raw: sqlite3.Connection, frm: StretchState) -> int:
    """A state_change to planned is refused by the events table's own CHECK, not by a trigger.
    It is planted with CHECK enforcement switched off on this scratch connection only, then restored."""
    raw.execute("PRAGMA ignore_check_constraints = ON")
    try:
        return raw_change(raw, 1, frm.value, "planned", 3, 1)
    finally:
        raw.execute("PRAGMA ignore_check_constraints = OFF")
        assert raw.execute("PRAGMA ignore_check_constraints").fetchone()[0] == 0


@pytest.mark.parametrize(("frm", "to"), ALL_PAIRS, ids=[f"{a.value}->{b.value}" for a, b in ALL_PAIRS])
def test_illegal_transition_matches_the_f8a_table(db, frm, to):
    conn = writer(db)
    try:
        first = add_mission(conn, 3)
        other_drone = add_mission(conn, 4)
        for a, b in _PATHS[frm]:
            raw_change(conn, 1, a, b, 3, 1, first if b == "assigned" else None)
    finally:
        conn.close()
    trusted_before = item(upto(db), 1)
    with triggers_removed(db) as raw:
        if to is S.PLANNED:
            seq = _plant_change_to_planned(raw, frm)
        elif to is S.ASSIGNED:
            seq = raw_change(raw, 1, frm.value, "assigned", 4, 1, other_drone)
        else:
            seq = raw_change(raw, 1, frm.value, to.value, 3, 1)
    report = upto(db)
    found = {f.code for f in report.findings if f.seq == seq}
    assert ("ILLEGAL_TRANSITION" in found) == (to not in ALLOWED_TRANSITIONS[frm])
    if to is S.PLANNED:
        # Never allowed. The corrupt event is recorded but never trusted: T stays where it was.
        s = item(report, 1)
        assert "ILLEGAL_TRANSITION" in found
        assert (s.recorded_state, s.recorded_last_seq, s.local_corruption_from_seq) == (S.PLANNED, seq, seq)
        assert s.stretch == trusted_before.stretch and s.trusted_last_seq == trusted_before.trusted_last_seq
        assert not s.state_trustworthy


def test_all_49_pairs_are_covered():
    assert len(ALL_PAIRS) == len(set(ALL_PAIRS)) == 49
    assert sum(1 for _, b in ALL_PAIRS if b is S.PLANNED) == 7


# --- I. Code guards -------------------------------------------------------------------------------------

BRAIN_DIR = Path(el.__file__).parent


def _strings(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body
                  and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings]


def test_event_log_writes_nothing():
    """Only reads, the read/lock transaction statements and PRAGMA data_version."""
    write = re.compile(r"\b(INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|REPLACE|VACUUM|ATTACH|DETACH)\b")
    strings = _strings(BRAIN_DIR / "event_log.py")
    assert [s for s in strings if write.search(s)] == []
    pragmas = {s for s in strings if s.startswith("PRAGMA")}
    assert pragmas == {"PRAGMA data_version"}


def test_only_event_log_opens_the_database_outside_store_and_tests():
    callers = []
    for path in BRAIN_DIR.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", None))
                if name == "open_database":
                    callers.append(path.name)
    assert sorted(set(callers)) == ["event_log.py"]


def test_kind_names_and_codes():
    assert set(el.WINDOW_KINDS) | {el.AUTOMATIC_LINK} <= set(schema.EVENT_KINDS)
    assert (el.JOB_CREATED, el.STRETCH_LOADED, el.STATE_CHANGE, el.MISSION_APPROVED) == schema.STAGE_1B_EVENT_KINDS
    assert len(el.CORRUPTION_CODES) + len(el.WARNING_CODES) == 13


def test_ledger_is_compared_with_the_recorded_history_not_the_trusted_state(assigned):
    """R8: a stored row that follows the (corrupt) history as written is not a LEDGER_MISMATCH;
    one that stayed at the trusted state is."""
    db, _ = assigned
    with triggers_removed(db) as raw:
        seq = raw_change(raw, 1, "in_progress", "not_sure", 3, 1)  # STATE_MISMATCH; T stays assigned
        raw.execute("UPDATE ledger_state SET state = 'not_sure', last_seq = ? WHERE stretch_id = 1", (seq,))
    report = reconcile(db)
    assert codes(report) == ["STATE_MISMATCH"]
    assert item(report, 1).stretch.state is S.ASSIGNED


def test_a_stored_row_left_at_the_trusted_state_is_a_ledger_mismatch(assigned):
    db, _ = assigned
    with triggers_removed(db) as raw:
        raw_change(raw, 1, "in_progress", "not_sure", 3, 1)  # ledger_state not updated (E13 removed)
    assert codes(reconcile(db)) == ["STATE_MISMATCH", "LEDGER_MISMATCH"]