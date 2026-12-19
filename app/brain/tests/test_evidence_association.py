"""Stage 6d: automatic evidence association (evidence_association.py), Rev 5 fix 3 with Option A recording.

  A. Rev 5 fix 3: one test per table row, each in both window orders
  B. Covering windows: tolerance, drone, job
  C. Recording: first evaluation, unchanged, reason-only, result changes, history and replay
  D. Late evidence and late windows; the awaiting list
  E. Eligibility and operator decisions
  F. Refusals, read-only, rollback, locking
  G. Code guards
"""

from __future__ import annotations

import ast
import dataclasses
import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.brain import event_log, ledger, store
from app.brain import evidence_association as ea
from app.brain import evidence_store as es
from app.brain import missions as m
from app.brain import windows as w
from app.brain.errors import ContractError
from app.brain.storage_errors import DatabaseRuleError, StorageError
from app.brain.tests.fake_data import build_stretch_records
from app.brain.tests.replay_helpers import ROUTE, T0
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, logical_snapshot

B = BUSY_TIMEOUT_MS
BASE = datetime(2026, 12, 12, 10, 0, 0)
NOW = "2026-12-12T13:00:00.000Z"


def t(seconds: float) -> str:
    moment = BASE + timedelta(milliseconds=round(seconds * 1000))
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def load_job(handle) -> int:
    config = json.dumps({"settings": {}, "drones": [{"drone_id": 1}, {"drone_id": 3}]}).encode()
    return ledger.load_stretches(handle, route=ROUTE, stretch_records=build_stretch_records(),
                                 drone_config_name="drone_config.json", drone_config_bytes=config,
                                 now_utc=T0).job_id


@pytest.fixture
def handle(tmp_path):
    opened = store.open_database(tmp_path / "brain.db", busy_timeout_ms=B)
    load_job(opened)
    load_job(opened)
    yield opened
    opened.close()


@pytest.fixture
def ms(handle):
    """Four missions of drone 3 in job 1: m, n, p, q."""
    return [m.approve_mission(handle, job_id=1, drone_id=3, waypoints=[{"lat": 19.0, "lon": 72.0}],
                              now_utc=t(-3600 + i)).mission_id for i in range(4)]


def add_window(handle, source: str, start: float = 0, end: float = 600, *, drone: int = 3, job: int = 1) -> int:
    return w.import_window(handle, job_id=job, drone_id=drone, started_utc=t(start), ended_utc=t(end),
                           source=source, now_utc=NOW).window_id


def raw_event(handle, kind: str, *, window=None, mission=None, evidence=None, outcome=None, drone=3, data=None,
              reason="raw test event", job=1):
    handle.connection.execute(
        "INSERT INTO events (job_id, seq, time_utc, kind, drone_id, mission_id, window_id, evidence_id, "
        "link_outcome, reason, data_json) VALUES (?, (SELECT max(seq) + 1 FROM events WHERE job_id = ?), ?, ?, ?, ?, "
        "?, ?, ?, ?, ?)", (job, job, NOW, kind, drone, mission, window, evidence, outcome, reason, data))
    handle.connection.commit()


def link_window_to(handle, window_id: int, mission_id: int):
    raw_event(handle, "window_linked", window=window_id, mission=mission_id)


def evidence(handle, at: float = 300, *, kind: str = "position", source: str = "live", drone=3, job: int = 1,
             **extra) -> int:
    record = {"type": kind, "drone_id": drone, "time_utc": t(at), "source": source, **extra}
    if kind == "position":
        record.update(lat=19.0, lon=72.0)
    elif kind == "waypoint_reached":
        record.update(waypoint=1)
    elif kind == "footage":
        record.update(file="clip.mp4")
    record = {k: v for k, v in record.items() if v is not None}
    return es.import_evidence(handle, job_id=job, raw_bytes=json.dumps(record).encode(), now_utc=NOW).evidence_id


def associate(handle, evidence_id: int, job: int = 1) -> ea.AssociationResult:
    return ea.associate_evidence(handle, job_id=job, evidence_id=evidence_id, now_utc=NOW)


def link_events(handle) -> list[tuple]:
    return handle.connection.execute(
        "SELECT evidence_id, link_outcome, mission_id, window_id, reason FROM events "
        "WHERE kind = 'evidence_linked' ORDER BY seq").fetchall()


# --- A. Rev 5 fix 3, one test per table row, both window orders ----------------------------------------------------------
# Windows are (source, mission index or None). Missions: 0=m, 1=n, 2=p, 3=q.

ROWS = {
    "no_windows": ([], ("unassigned", None, None, "no window covers this time")),
    "live_one": ([("live", 1)], ("matched", 1, "live", "via live window; re-checked when a log window arrives")),
    "live_several": ([("live", 1), ("live", 2)], ("unassigned", None, None, "live windows name several missions")),
    "log_one": ([("flight_log", 0)], ("matched", 0, "flight_log", "via flight-log window")),
    "log_and_live_agree": ([("flight_log", 0), ("live", 0)],
                           ("matched", 0, "flight_log", "via flight-log window; live agrees")),
    "log_m_live_n": ([("flight_log", 0), ("live", 1)], ("unassigned", None, None, "flight log names {m}, live names {n}")),
    "live_also_another": ([("flight_log", 0), ("live", 0), ("live", 1)],
                          ("unassigned", None, None, "live also names another mission")),
    "log_and_live_differ": ([("flight_log", 0), ("live", 1), ("live", 2)],
                            ("unassigned", None, None, "flight log and live name different missions")),
    "log_several": ([("flight_log", 0), ("flight_log", 3)],
                    ("unassigned", None, None, "flight-log windows name several missions")),
    "log_several_live_one_of_them": ([("flight_log", 0), ("flight_log", 3), ("live", 0)],
                                     ("unassigned", None, None, "flight log names several missions")),
    "both_several": ([("flight_log", 0), ("flight_log", 3), ("live", 1)],
                     ("unassigned", None, None, "both sources name several missions")),
    "unlinked_window_first": ([("flight_log", 0), ("live", 0), ("live", None)],
                              ("unassigned", None, None, "window {u} not linked to a mission")),
    "fragments_count_once": ([("flight_log", 0), ("flight_log", 0), ("live", 0), ("live", 0)],
                             ("matched", 0, "flight_log", "via flight-log window; live agrees")),
}


@pytest.mark.parametrize("reverse", [False, True], ids=["in_order", "reversed"])
@pytest.mark.parametrize("row", sorted(ROWS))
def test_rev5_fix3_table(handle, ms, row, reverse):
    windows_spec, (outcome, mission_index, cited_source, reason) = ROWS[row]
    spec = list(reversed(windows_spec)) if reverse else windows_spec
    created = []
    for source, index in spec:
        wid = add_window(handle, source)
        if index is not None:
            link_window_to(handle, wid, ms[index])
        created.append((wid, source, index))
    result = associate(handle, evidence(handle, 300))
    computed = result.computed
    expected_mission = None if mission_index is None else ms[mission_index]
    assert (result.status, computed.outcome, computed.mission_id) == ("written", outcome, expected_mission)
    if cited_source is not None:
        cited = min(wid for wid, source, _ in created if source == cited_source)
        assert computed.window_id == cited
    else:
        assert computed.window_id is None
    unlinked = [wid for wid, _, index in created if index is None]
    expected_reason = reason.format(m=ms[0], n=ms[1], u=min(unlinked) if unlinked else None)
    assert computed.reason.startswith(expected_reason)
    assert link_events(handle) == [(result.evidence_id, outcome, expected_mission, computed.window_id, computed.reason)]


def test_no_row_with_two_or_more_missions_is_matched(handle, ms):
    for row, (windows_spec, _) in ROWS.items():
        named = {index for _, index in windows_spec if index is not None}
        if len(named) >= 2:
            assert ROWS[row][1][0] == "unassigned", row


def test_ambiguity_reasons_name_each_mission_and_source(handle, ms):
    for source, index in (("flight_log", 0), ("flight_log", 3), ("live", 1)):
        link_window_to(handle, add_window(handle, source), ms[index])
    reason = associate(handle, evidence(handle)).computed.reason
    assert f"flight log names missions {ms[0]}, {ms[3]}" in reason and f"live names mission {ms[1]}" in reason


def test_an_operator_unlinked_covering_window_counts_as_unlinked(handle, ms):
    log = add_window(handle, "flight_log")
    link_window_to(handle, log, ms[0])
    live = add_window(handle, "live")
    link_window_to(handle, live, ms[0])
    raw_event(handle, "window_unlinked_by_operator", window=live)
    computed = associate(handle, evidence(handle)).computed
    assert (computed.outcome, computed.reason) == ("unassigned", f"window {live} not linked to a mission")


# --- B. Covering windows ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("at", "covered"), [(-5.000, True), (-5.001, False), (605.000, True), (605.001, False),
                                             (0, True), (600, True)])
def test_tolerance_edges_are_inclusive_at_5_seconds(handle, ms, at, covered):
    link_window_to(handle, add_window(handle, "flight_log", 0, 600), ms[0])
    computed = associate(handle, evidence(handle, at)).computed
    assert (computed.outcome == "matched") is covered
    if not covered:
        assert computed.reason == "no window covers this time"


def test_other_drones_and_jobs_never_cover(handle, ms):
    other = m.approve_mission(handle, job_id=1, drone_id=1, waypoints=[{"lat": 1, "lon": 1}], now_utc=t(-10)).mission_id
    raw_event(handle, "window_linked", window=add_window(handle, "flight_log", drone=1), mission=other, drone=1)
    add_window(handle, "flight_log", job=2)
    assert associate(handle, evidence(handle)).computed.reason == "no window covers this time"


def test_the_agreed_constants():
    assert (ea.RULE, ea.EVIDENCE_TOLERANCE_MS, ea.ELIGIBLE_TYPES) == ("rev5_fix3", 5000, ("waypoint_reached", "position"))


def test_data_json_records_the_rule_tolerance_and_covering_windows(handle, ms):
    log = add_window(handle, "flight_log")
    link_window_to(handle, log, ms[0])
    live = add_window(handle, "live")
    eid = evidence(handle)
    associate(handle, eid)
    data = handle.connection.execute("SELECT data_json FROM events WHERE kind = 'evidence_linked'").fetchone()[0]
    assert json.loads(data) == {"rule": "rev5_fix3", "tolerance_ms": 5000, "covering_windows": [
        {"window_id": log, "source": "flight_log", "mission_id": ms[0]},
        {"window_id": live, "source": "live", "mission_id": None}]}


# --- C. Recording -------------------------------------------------------------------------------------------------------------


def test_the_first_evaluation_is_recorded_even_when_unassigned(handle, ms):
    eid = evidence(handle)
    result = associate(handle, eid)
    assert result.status == "written" and link_events(handle) == [(eid, "unassigned", None, None,
                                                                   "no window covers this time")]


def test_an_unchanged_result_writes_nothing(handle, ms):
    link_window_to(handle, add_window(handle, "flight_log"), ms[0])
    eid = evidence(handle)
    associate(handle, eid)
    before = logical_snapshot(handle.connection)
    again = associate(handle, eid)
    assert again.status == "unchanged" and logical_snapshot(handle.connection) == before


def test_a_reason_only_change_writes_nothing(handle, ms):
    log = add_window(handle, "flight_log")
    eid = evidence(handle)
    assert associate(handle, eid).computed.reason == f"window {log} not linked to a mission"
    link_window_to(handle, log, ms[0])
    link_window_to(handle, add_window(handle, "live"), ms[1])
    result = associate(handle, eid)
    assert result.status == "unchanged" and result.computed.reason.startswith("flight log names")
    assert len(link_events(handle)) == 1


def test_a_result_change_is_recorded_and_history_is_kept(handle, ms):
    live = add_window(handle, "live")
    link_window_to(handle, live, ms[1])
    eid = evidence(handle)
    first = associate(handle, eid)
    log = add_window(handle, "flight_log")          # a late flight log naming another mission
    link_window_to(handle, log, ms[0])
    second = associate(handle, eid)
    assert (first.computed.outcome, second.computed.outcome, second.status) == ("matched", "unassigned", "written")
    history = link_events(handle)
    assert [(row[1], row[2], row[3]) for row in history] == [("matched", ms[1], live), ("unassigned", None, None)]
    assert ea.recorded_association(handle, job_id=1, evidence_id=eid).outcome == "unassigned"


def test_an_operator_relink_of_the_window_moves_the_match_when_rechecked(handle, ms):
    log = add_window(handle, "flight_log")
    link_window_to(handle, log, ms[0])
    eid = evidence(handle)
    associate(handle, eid)
    raw_event(handle, "window_relinked_by_operator", window=log, mission=ms[1],
              data=json.dumps({"previous_mission_id": ms[0]}))
    result = associate(handle, eid)
    assert (result.status, result.computed.mission_id) == ("written", ms[1])
    assert [(r[1], r[2]) for r in link_events(handle)] == [("matched", ms[0]), ("matched", ms[1])]


def test_replay_is_clean_after_changes(tmp_path):
    path = tmp_path / "replay.db"
    h = store.open_database(path, busy_timeout_ms=B)
    try:
        load_job(h)
        mission_ids = [m.approve_mission(h, job_id=1, drone_id=3, waypoints=[{"lat": 1, "lon": 1}],
                                         now_utc=t(-100 + i)).mission_id for i in range(2)]
        live = add_window(h, "live")
        link_window_to(h, live, mission_ids[0])
        eid = evidence(h)
        associate(h, eid)
        link_window_to(h, add_window(h, "flight_log"), mission_ids[1])
        associate(h, eid)
        raw_event(h, "window_relinked_by_operator", window=live, mission=mission_ids[1],
                  data=json.dumps({"previous_mission_id": mission_ids[0]}))
        associate(h, eid)
    finally:
        h.close()
    report = event_log.reconcile_job(path, job_id=1, busy_timeout_ms=B)
    assert report.findings == () and report.history_complete
    checked = event_log.open_checked_database(path, busy_timeout_ms=B)
    try:
        assert checked.handle.writable and checked.handle.findings == ()
    finally:
        checked.handle.close()


# --- D. Late evidence, late windows, the awaiting list --------------------------------------------------------------------


def test_late_evidence_is_associated_when_called(handle, ms):
    link_window_to(handle, add_window(handle, "flight_log"), ms[0])
    eid = evidence(handle)
    assert ea.evidence_awaiting_association(handle, job_id=1) == (eid,)
    assert associate(handle, eid).computed.outcome == "matched"
    assert ea.evidence_awaiting_association(handle, job_id=1) == ()


def test_a_late_window_puts_evidence_back_on_the_awaiting_list(handle, ms):
    eid = evidence(handle)
    associate(handle, eid)                                         # unassigned: nothing covers it yet
    assert ea.evidence_awaiting_association(handle, job_id=1) == ()
    link_window_to(handle, add_window(handle, "flight_log"), ms[0])
    assert ea.evidence_awaiting_association(handle, job_id=1) == (eid,)
    assert associate(handle, eid).computed.mission_id == ms[0]
    assert ea.evidence_awaiting_association(handle, job_id=1) == ()


def test_reads_compute_without_writing(handle, ms):
    link_window_to(handle, add_window(handle, "flight_log"), ms[0])
    eid = evidence(handle)
    before = logical_snapshot(handle.connection)
    computed = ea.computed_association(handle, job_id=1, evidence_id=eid)
    assert computed.outcome == "matched" and ea.recorded_association(handle, job_id=1, evidence_id=eid) is None
    ea.evidence_awaiting_association(handle, job_id=1)
    assert logical_snapshot(handle.connection) == before


# --- E. Eligibility and operator decisions -----------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["waypoint_reached", "position"])
def test_both_eligible_types_are_associated(handle, ms, kind):
    link_window_to(handle, add_window(handle, "flight_log"), ms[0])
    assert associate(handle, evidence(handle, kind=kind, source="flight_log")).computed.outcome == "matched"


@pytest.mark.parametrize("source", ["video_file", "photo_file"])
def test_footage_is_not_associated(handle, ms, source):
    link_window_to(handle, add_window(handle, "flight_log"), ms[0])
    eid = evidence(handle, kind="footage", source=source)
    before = logical_snapshot(handle.connection)
    result = associate(handle, eid)
    assert (result.status, result.computed) == ("not_eligible", None) and "P10(c)" in result.note
    assert logical_snapshot(handle.connection) == before
    assert ea.evidence_awaiting_association(handle, job_id=1) == ()


def test_duplicate_and_rejected_rows_are_not_associated_but_a_correction_is(handle, ms):
    link_window_to(handle, add_window(handle, "flight_log"), ms[0])
    original = evidence(handle)
    duplicate = evidence(handle)
    rejected = evidence(handle, at=301, drone=None)
    corrected = es.correct_rejected_evidence(handle, job_id=1, rejected_evidence_id=rejected, drone_id=3,
                                             reason="Operator: drone 3", now_utc=NOW).evidence_id
    for eid in (duplicate, rejected):
        assert associate(handle, eid).status == "not_eligible"
    assert associate(handle, original).computed.outcome == "matched"
    assert associate(handle, corrected).computed.outcome == "matched"
    assert sorted(row[0] for row in link_events(handle)) == sorted([original, corrected])


@pytest.mark.parametrize(("kind", "outcome", "with_mission"), [
    ("evidence_assigned_by_operator", "operator_assigned", True),
    ("evidence_cleared_by_operator", "operator_cleared", False)])
def test_an_operator_decision_is_never_overridden(handle, ms, kind, outcome, with_mission):
    eid = evidence(handle)
    associate(handle, eid)
    raw_event(handle, kind, evidence=eid, mission=ms[2] if with_mission else None, outcome=outcome)
    link_window_to(handle, add_window(handle, "flight_log"), ms[0])  # automatic rule would now match ms[0]
    before = logical_snapshot(handle.connection)
    result = associate(handle, eid)
    assert result.status == "operator_decided" and result.recorded.kind == kind
    assert logical_snapshot(handle.connection) == before
    assert ea.evidence_awaiting_association(handle, job_id=1) == ()
    assert ea.computed_association(handle, job_id=1, evidence_id=eid).mission_id == ms[0]  # shown on read only


# --- F. Refusals, read-only, rollback, locking ----------------------------------------------------------------------------------


def refused(handle, error_type, call):
    before = logical_snapshot(handle.connection)
    with pytest.raises(error_type) as caught:
        call()
    assert logical_snapshot(handle.connection) == before and not handle.connection.in_transaction
    return caught.value


@pytest.mark.parametrize(("kwargs", "error"), [
    ({"job_id": 9, "evidence_id": 1}, ledger.JobNotFoundError),
    ({"job_id": 1, "evidence_id": 99}, es.EvidenceNotFoundError),
    ({"job_id": 2, "evidence_id": 1}, es.EvidenceNotFoundError),
    ({"job_id": 0, "evidence_id": 1}, ContractError),
    ({"job_id": 1, "evidence_id": "1"}, ContractError),
    ({"job_id": 1, "evidence_id": 1, "now_utc": "2026-12-12T13:00:00Z"}, ContractError),
])
def test_refusals_store_nothing(handle, ms, kwargs, error):
    evidence(handle)
    args = {"now_utc": NOW, **kwargs}
    refused(handle, error, lambda: ea.associate_evidence(handle, **args))


def test_read_only_handles_refuse_association_but_allow_reads(tmp_path):
    path = tmp_path / "ro.db"
    writable = store.open_database(path, busy_timeout_ms=B)
    load_job(writable)
    eid = evidence(writable)
    writable.close()
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE INDEX test_extra ON jobs (route_id)")
    conn.commit()
    conn.close()
    read_only = store.open_database(path, busy_timeout_ms=B)
    try:
        with pytest.raises(ledger.DatabaseReadOnlyError):
            associate(read_only, eid)
        assert ea.computed_association(read_only, job_id=1, evidence_id=eid).outcome == "unassigned"
        assert ea.evidence_awaiting_association(read_only, job_id=1) == (eid,)
        assert ea.recorded_association(read_only, job_id=1, evidence_id=eid) is None
    finally:
        read_only.close()


def test_the_database_refuses_a_wrong_mission_and_nothing_is_kept(handle, ms, monkeypatch):
    log = add_window(handle, "flight_log")
    link_window_to(handle, log, ms[0])
    eid = evidence(handle)
    monkeypatch.setattr(ea, "_compute", lambda c, j, e: ea.Outcome("matched", ms[1], log, "forced", ()))
    error = refused(handle, DatabaseRuleError, lambda: associate(handle, eid))
    assert error.code == "WINDOW_MISSION_MISMATCH"  # the accepted E9 rule


def test_a_failed_read_back_saves_nothing(handle, ms, monkeypatch):
    eid = evidence(handle)
    real = ea._recorded
    calls = {"n": 0}

    def wrong(connection, job, evidence_id):
        calls["n"] += 1
        found = real(connection, job, evidence_id)
        return dataclasses.replace(found, reason="tampered") if found is not None and calls["n"] > 1 else found
    monkeypatch.setattr(ea, "_recorded", wrong)
    assert "read-back" in str(refused(handle, StorageError, lambda: associate(handle, eid)))


def test_a_locked_database_gives_a_translated_error_and_saves_nothing(tmp_path):
    path = tmp_path / "locked.db"
    setup = store.open_database(path, busy_timeout_ms=B)
    load_job(setup)
    eid = evidence(setup)
    setup.close()
    writer_handle = store.open_database(path, busy_timeout_ms=50)
    other = sqlite3.connect(str(path), isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageError) as caught:
            associate(writer_handle, eid)
        assert "locked" in str(caught.value) and not isinstance(caught.value, DatabaseRuleError)
        other.execute("ROLLBACK")
        assert associate(writer_handle, eid).status == "written"
    finally:
        other.close()
        writer_handle.close()


# --- G. Code guards ------------------------------------------------------------------------------------------------------------

BRAIN_DIR = Path(ea.__file__).parent


def _strings(path: Path) -> list[str]:
    return [n.value for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def test_evidence_association_writes_only_events():
    text = " ".join(_strings(BRAIN_DIR / "evidence_association.py"))
    writes = re.findall(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+(\w+)", text, re.IGNORECASE)
    assert set(writes) == {"events"}


def test_evidence_association_writes_only_evidence_linked(handle, ms):
    link_window_to(handle, add_window(handle, "flight_log"), ms[0])
    associate(handle, evidence(handle))
    associate(handle, evidence(handle, at=5000))
    kinds = {k for (k,) in handle.connection.execute(
        "SELECT kind FROM events WHERE kind LIKE 'evidence%'")}
    assert kinds == {"evidence_linked"}


def test_evidence_association_does_not_open_the_database_itself():
    tree = ast.parse((BRAIN_DIR / "evidence_association.py").read_text(encoding="utf-8"))
    called = {getattr(n.func, "attr", getattr(n.func, "id", None)) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not called & {"open_database", "connect", "open_checked_database"}


def test_no_operator_write_path_exists():
    sql = [s for s in _strings(BRAIN_DIR / "evidence_association.py") if re.search(r"\bINSERT\b", s)]
    assert len(sql) == 1 and "link_outcome" in sql[0]
    assert not any(name.startswith(("assign", "clear", "relink", "unlink")) for name in dir(ea))
