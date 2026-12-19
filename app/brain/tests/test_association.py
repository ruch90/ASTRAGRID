"""Stage 6c: automatic window-to-mission linking and the unlinked-window list (association.py).

  A. The interval rule: matches, tolerance edges, flag wording
  B. received_utc exclusion, linking once, repeat attempts
  C. Operator window events (raw, as Stage 6f is not built)
  D. The computed lists
  E. Refusals, read-only, rollback, locking, replay
  F. Code guards

Out of scope here: evidence association (6d), operator functions (6e, 6f).
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.brain import association as a
from app.brain import event_log, ledger, store
from app.brain import missions as m
from app.brain import windows as w
from app.brain.errors import ContractError
from app.brain.storage_errors import DatabaseRuleError, StorageError
from app.brain.tests.fake_data import build_stretch_records
from app.brain.tests.replay_helpers import ROUTE, T0
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, logical_snapshot

B = BUSY_TIMEOUT_MS
BASE = datetime(2026, 12, 12, 10, 0, 0)
A1 = "2026-12-12T10:00:00.000Z"      # first approval of drone 3
A2 = "2026-12-12T11:00:00.000Z"      # second approval of drone 3
NOW = "2026-12-12T13:00:00.000Z"     # time of link attempts
LATE = "2026-12-12T12:00:00.000Z"    # a received_utc after both approvals


def t(seconds: float) -> str:
    """BASE + seconds, in P12 format (millisecond precision)."""
    moment = BASE + timedelta(milliseconds=round(seconds * 1000))
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def config(*drones: int) -> bytes:
    return json.dumps({"settings": {}, "drones": [{"drone_id": d} for d in drones]}).encode("utf-8")


def load_job(handle) -> int:
    return ledger.load_stretches(handle, route=ROUTE, stretch_records=build_stretch_records(),
                                 drone_config_name="drone_config.json", drone_config_bytes=config(1, 3),
                                 now_utc=T0).job_id


def approve(handle, when: str, drone: int = 3, job: int = 1) -> int:
    return m.approve_mission(handle, job_id=job, drone_id=drone, waypoints=[{"lat": 19.0, "lon": 72.0}],
                             now_utc=when).mission_id


def window(handle, start: str, end: str, *, drone: int = 3, source: str = "flight_log", received: str = LATE,
           job: int = 1) -> int:
    return w.import_window(handle, job_id=job, drone_id=drone, started_utc=start, ended_utc=end, source=source,
                           now_utc=received).window_id


def link(handle, window_id: int, job: int = 1) -> a.LinkResult:
    return a.link_window(handle, job_id=job, window_id=window_id, now_utc=NOW)


@pytest.fixture
def handle(tmp_path):
    opened = store.open_database(tmp_path / "brain.db", busy_timeout_ms=B)
    load_job(opened)
    load_job(opened)
    yield opened
    opened.close()


@pytest.fixture
def two(handle):
    """Drone 3 approved at A1 (mission 1) and A2 (mission 2)."""
    return handle, approve(handle, A1), approve(handle, A2)


def window_events(handle) -> list[tuple]:
    return handle.connection.execute(
        "SELECT kind, drone_id, mission_id, window_id, trip, time_utc, reason, data_json FROM events "
        "WHERE kind LIKE 'window%' ORDER BY seq").fetchall()


# --- A. The interval rule ---------------------------------------------------------------------------------------------


def test_a_window_inside_the_first_interval_links_to_it(two):
    handle, first, second = two
    wid = window(handle, t(1200), t(2400))
    result = link(handle, wid)
    assert (result.linked, result.reason) == (first, None) and result.event_seq is not None
    assert window_events(handle) == [("window_linked", 3, first, wid, None, NOW, a.LINK_REASON,
                                      '{"rule":"interval_v1","tolerance_ms":5000}')]


def test_the_latest_mission_is_open_ended(two):
    handle, first, second = two
    assert link(handle, window(handle, t(9000), t(10000))).linked == second


@pytest.mark.parametrize(("start", "end", "expected"), [
    (-5.000, 600, "first"),                 # starts exactly tolerance before the approval
    (-5.001, 600, "possible_clock_offset"),  # 1 ms beyond tolerance
    (0, 3605.000, "first"),                 # ends exactly tolerance after the next approval
    (1800, 3605.001, "possible_clock_offset"),
    (-60.000, 600, "possible_clock_offset"),  # 60 s: still the clock-offset wording
    (-60.001, 600, "no_matching_mission"),    # beyond 60 s
    (1800, 3600 + 60.000, "possible_clock_offset"),
    (1800, 3600 + 60.001, "no_matching_mission"),
    (1800, 5400, "no_matching_mission"),     # spans the second approval by 30 minutes
    (3600 - 5, 3700, "second"),              # starts 5 s before the second approval: the second interval
], ids=["start_at_tolerance", "start_beyond", "end_at_tolerance", "end_beyond", "offset_60s", "beyond_60s",
        "end_offset_60s", "end_beyond_60s", "spans_two", "second_at_tolerance"])
def test_tolerance_edges_and_flag_wording(two, start, end, expected):
    handle, first, second = two
    result = link(handle, window(handle, t(start), t(end)))
    names = {"first": first, "second": second}
    if expected in names:
        assert (result.linked, result.reason) == (names[expected], None)
    else:
        assert (result.linked, result.reason, result.event_seq) == (None, expected, None)


def test_two_missions_matching_is_ambiguous(handle):
    first = approve(handle, A1)
    second = approve(handle, A1)  # same approval time: the first interval is [A1, A1]
    result = link(handle, window(handle, t(0), t(3)))
    assert (result.linked, result.reason) == (None, a.AMBIGUOUS)
    assert window_events(handle) == []
    longer = link(handle, window(handle, t(0), t(600)))  # too long for the first interval: unique match
    assert longer.linked == second and first != second


def test_several_windows_link_to_one_mission(two):
    handle, first, _ = two
    ids = [window(handle, t(60), t(900), source="live"), window(handle, t(60), t(900)),
           window(handle, t(1000), t(1500), source="live")]
    assert [link(handle, wid).linked for wid in ids] == [first, first, first]


def test_only_the_windows_own_drone_and_job_count(handle):
    approve(handle, A1, drone=1)
    approve(handle, A1, drone=3, job=2)
    result = link(handle, window(handle, t(60), t(900), drone=3))
    assert (result.linked, result.reason) == (None, a.NO_MATCHING_MISSION)


def test_a_drone_with_no_missions_has_no_match(handle):
    result = link(handle, window(handle, t(60), t(900), drone=1))
    assert (result.linked, result.reason) == (None, a.NO_MATCHING_MISSION)


def test_classify_is_pure_and_inclusive_at_both_edges():
    def mission(mid, sec):
        return a._Mission(mid, BASE + timedelta(seconds=sec))
    def win(start, end):
        return w.StoredWindow(9, 1, 3, t(start), t(end), "live", LATE)
    missions_ = [mission(1, 0), mission(2, 3600)]
    assert a._classify(win(-5, 3605), missions_) == (1, None)
    assert a._classify(win(-5, 3605), missions_[:1]) == (1, None)
    assert a._classify(win(10, 20), []) == (None, a.NO_MATCHING_MISSION)


def test_the_agreed_constants():
    assert (a.RULE, a.TOLERANCE_MS, a.FLAG_BOUND_MS) == ("interval_v1", 5000, 60000)
    assert a.REASONS == ("no_matching_mission", "ambiguous", "possible_clock_offset", "unlinked_by_operator")


# --- B. received_utc, once only, repeat attempts -----------------------------------------------------------------------


def test_missions_approved_after_the_window_was_received_are_ignored(handle):
    wid = window(handle, t(600), t(900), received=t(300))  # the sender's clock reported receipt before the flight
    approve(handle, t(400))                                    # approved after receipt
    result = link(handle, wid)
    assert (result.linked, result.reason) == (None, a.NO_MATCHING_MISSION)


def test_a_mission_approved_exactly_at_receipt_is_considered(handle):
    """The bound is inclusive: approved at or before received_utc."""
    wid = window(handle, t(400), t(900), received=t(300))
    mission = approve(handle, t(300))
    assert link(handle, wid).linked == mission


def test_a_later_approval_never_changes_an_earlier_decision(two):
    handle, first, second = two
    wid = window(handle, t(9000), t(9500), received=t(9600))
    assert link(handle, wid).linked == second
    approve(handle, t(9100))  # a later third approval, timestamped inside the window
    again = link(handle, wid)
    assert (again.linked, again.event_seq) == (second, None)
    assert a.unlinked_windows(handle, job_id=1) == ()


def test_linking_is_written_once_and_repeats_write_nothing(two):
    handle, first, _ = two
    wid = window(handle, t(60), t(900))
    assert link(handle, wid).event_seq is not None
    before = logical_snapshot(handle.connection)
    again = link(handle, wid)
    assert (again.linked, again.reason, again.event_seq) == (first, None, None)
    assert logical_snapshot(handle.connection) == before


def test_an_unlinked_attempt_writes_nothing_and_repeats_identically(two):
    handle, _, _ = two
    wid = window(handle, t(-30), t(900))
    before = logical_snapshot(handle.connection)
    results = {link(handle, wid) for _ in range(3)}
    assert results == {a.LinkResult(wid, None, a.POSSIBLE_CLOCK_OFFSET, None)}
    assert logical_snapshot(handle.connection) == before


def test_the_database_refuses_a_second_automatic_link(two):
    handle, first, second = two
    wid = window(handle, t(60), t(900))
    link(handle, wid)
    with pytest.raises(sqlite3.IntegrityError, match="WINDOW_ALREADY_LINKED"):
        handle.connection.execute(
            "INSERT INTO events (job_id, seq, time_utc, kind, drone_id, mission_id, window_id, reason) "
            "VALUES (1, (SELECT max(seq) + 1 FROM events WHERE job_id = 1), ?, 'window_linked', 3, ?, ?, 'x')",
            (NOW, second, wid))
    handle.connection.rollback()


# --- C. Operator window events (raw inserts; Stage 6f is not built) -----------------------------------------------------


def operator_event(handle, kind: str, wid: int, mission, data=None):
    handle.connection.execute(
        "INSERT INTO events (job_id, seq, time_utc, kind, drone_id, mission_id, window_id, reason, data_json) "
        "VALUES (1, (SELECT max(seq) + 1 FROM events WHERE job_id = 1), ?, ?, 3, ?, ?, 'operator decision', ?)",
        (NOW, kind, mission, wid, data))
    handle.connection.commit()


def test_after_an_operator_unlink_the_window_is_never_linked_automatically(two):
    handle, first, _ = two
    wid = window(handle, t(60), t(900))
    link(handle, wid)
    operator_event(handle, "window_unlinked_by_operator", wid, None)
    before = logical_snapshot(handle.connection)
    result = link(handle, wid)
    assert (result.linked, result.reason, result.event_seq) == (None, a.UNLINKED_BY_OPERATOR, None)
    assert logical_snapshot(handle.connection) == before
    assert a.unlinked_windows(handle, job_id=1) == (a.UnlinkedWindow(wid, 3, a.UNLINKED_BY_OPERATOR),)
    assert a.windows_awaiting_link(handle, job_id=1) == ()


def test_an_operator_relink_is_reported_as_the_current_link(two):
    handle, first, second = two
    wid = window(handle, t(60), t(900))
    link(handle, wid)
    operator_event(handle, "window_relinked_by_operator", wid, second, json.dumps({"previous_mission_id": first}))
    result = link(handle, wid)
    assert (result.linked, result.reason, result.event_seq) == (second, None, None)
    assert a.unlinked_windows(handle, job_id=1) == ()


# --- D. The computed lists -----------------------------------------------------------------------------------------------


def test_unlinked_windows_lists_each_reason_in_window_order(handle):
    approve(handle, A1)
    approve(handle, A1)
    ambiguous = window(handle, t(0), t(3))
    offset = window(handle, t(-30), t(10))
    none_ = window(handle, t(60), t(900), drone=1)
    linked = window(handle, t(0), t(900))
    for wid in (ambiguous, offset, none_, linked):
        link(handle, wid)
    assert a.unlinked_windows(handle, job_id=1) == (
        a.UnlinkedWindow(ambiguous, 3, a.AMBIGUOUS),
        a.UnlinkedWindow(offset, 3, a.POSSIBLE_CLOCK_OFFSET),
        a.UnlinkedWindow(none_, 1, a.NO_MATCHING_MISSION),
    )


def test_flags_are_computed_and_store_nothing(two):
    handle, _, _ = two
    window(handle, t(-30), t(900))
    before = logical_snapshot(handle.connection)
    assert len(a.unlinked_windows(handle, job_id=1)) == 1
    assert logical_snapshot(handle.connection) == before


def test_a_window_not_yet_attempted_is_awaiting_link_not_flagged(two):
    handle, first, _ = two
    wid = window(handle, t(60), t(900))
    assert a.windows_awaiting_link(handle, job_id=1) == (wid,)
    assert a.unlinked_windows(handle, job_id=1) == ()
    link(handle, wid)
    assert a.windows_awaiting_link(handle, job_id=1) == ()


def test_lists_are_per_job(two):
    handle, _, _ = two
    window(handle, t(60), t(900), job=2)
    assert a.windows_awaiting_link(handle, job_id=1) == ()
    assert a.unlinked_windows(handle, job_id=2) == (a.UnlinkedWindow(1, 3, a.NO_MATCHING_MISSION),)
    assert a.unlinked_windows(handle, job_id=1) == ()


# --- E. Refusals, read-only, rollback, locking, replay -------------------------------------------------------------------


def refused(handle, error_type, call):
    before = logical_snapshot(handle.connection)
    with pytest.raises(error_type) as caught:
        call()
    assert logical_snapshot(handle.connection) == before and not handle.connection.in_transaction
    return caught.value


@pytest.mark.parametrize(("kwargs", "error"), [
    ({"job_id": 9, "window_id": 1}, ledger.JobNotFoundError),
    ({"job_id": 1, "window_id": 99}, w.WindowNotFoundError),
    ({"job_id": 2, "window_id": 1}, w.WindowNotFoundError),  # another job's window
    ({"job_id": 0, "window_id": 1}, ContractError),
    ({"job_id": 1, "window_id": True}, ContractError),
    ({"job_id": 1, "window_id": "1"}, ContractError),
])
def test_link_refusals_store_nothing(two, kwargs, error):
    handle, _, _ = two
    window(handle, t(60), t(900))
    refused(handle, error, lambda: a.link_window(handle, now_utc=NOW, **kwargs))


@pytest.mark.parametrize("value", [None, "2026-12-12T13:00:00Z", "2026-12-12T13:00:00.000+00:00"])
def test_now_utc_must_be_p12(two, value):
    handle, _, _ = two
    wid = window(handle, t(60), t(900))
    refused(handle, ContractError, lambda: a.link_window(handle, job_id=1, window_id=wid, now_utc=value))


def test_read_only_handles_refuse_linking_but_allow_the_lists(tmp_path):
    path = tmp_path / "ro.db"
    writable = store.open_database(path, busy_timeout_ms=B)
    load_job(writable)
    approve(writable, A1)
    wid = window(writable, t(-30), t(900))
    writable.close()
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE INDEX test_extra ON jobs (route_id)")  # SCHEMA_ALTERED: opens read-only
    conn.commit()
    conn.close()
    read_only = store.open_database(path, busy_timeout_ms=B)
    try:
        with pytest.raises(ledger.DatabaseReadOnlyError):
            link(read_only, wid)
        assert a.unlinked_windows(read_only, job_id=1) == (a.UnlinkedWindow(wid, 3, a.POSSIBLE_CLOCK_OFFSET),)
        assert a.windows_awaiting_link(read_only, job_id=1) == ()
    finally:
        read_only.close()


def test_a_failed_read_back_saves_nothing(two, monkeypatch):
    handle, _, _ = two
    wid = window(handle, t(60), t(900))
    real = handle.connection

    class Wrapped:
        def execute(self, sql, *args):
            if sql.startswith("SELECT kind, drone_id, mission_id, window_id, time_utc"):
                sql = sql.replace("SELECT kind,", "SELECT 'tampered',")
            return real.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(real, name)
    monkeypatch.setattr(a, "transaction", lambda connection: store.transaction(Wrapped()))
    assert "read-back" in str(refused(handle, StorageError, lambda: link(handle, wid)))


def test_a_database_rule_refusal_rolls_back_and_is_translated(two, monkeypatch):
    """If the mission's drone ever differed, the accepted E6 drone rule refuses and nothing is kept."""
    handle, first, _ = two
    other = approve(handle, A1, drone=1)
    wid = window(handle, t(60), t(900))
    monkeypatch.setattr(a, "_classify", lambda window_, missions_: (other, None))
    error = refused(handle, DatabaseRuleError, lambda: link(handle, wid))
    assert error.code == "DRONE_MISMATCH"


def test_a_locked_database_gives_a_translated_error_and_saves_nothing(tmp_path):
    path = tmp_path / "locked.db"
    setup = store.open_database(path, busy_timeout_ms=B)
    load_job(setup)
    approve(setup, A1)
    wid = window(setup, t(60), t(900))
    setup.close()
    writer_handle = store.open_database(path, busy_timeout_ms=50)
    other = sqlite3.connect(str(path), isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageError) as caught:
            link(writer_handle, wid)
        assert "locked" in str(caught.value) and not isinstance(caught.value, DatabaseRuleError)
        assert not writer_handle.connection.in_transaction
        other.execute("ROLLBACK")
        assert link(writer_handle, wid).event_seq is not None
    finally:
        other.close()
        writer_handle.close()


def test_replay_and_opening_checks_are_clean_after_links(tmp_path):
    path = tmp_path / "replay.db"
    writable = store.open_database(path, busy_timeout_ms=B)
    try:
        load_job(writable)
        approve(writable, A1)
        approve(writable, A2)
        for start, end in ((60, 900), (3700, 4000), (-30, 900)):
            link(writable, window(writable, t(start), t(end)))
    finally:
        writable.close()
    report = event_log.reconcile_job(path, job_id=1, busy_timeout_ms=B)
    assert report.findings == () and report.history_complete
    checked = event_log.open_checked_database(path, busy_timeout_ms=B)
    try:
        assert checked.handle.writable and checked.handle.findings == ()
    finally:
        checked.handle.close()


# --- F. Code guards ----------------------------------------------------------------------------------------------------------

BRAIN_DIR = Path(a.__file__).parent


def _strings(path: Path) -> list[str]:
    return [n.value for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def test_association_writes_only_events():
    text = " ".join(_strings(BRAIN_DIR / "association.py"))
    writes = re.findall(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+(\w+)", text, re.IGNORECASE)
    assert set(writes) == {"events"}


def test_association_writes_only_the_window_linked_kind(two):
    handle, _, _ = two
    for start, end in ((60, 900), (-30, 900), (3700, 4000)):
        link(handle, window(handle, t(start), t(end)))
    kinds = {k for (k,) in handle.connection.execute(
        "SELECT kind FROM events WHERE kind NOT IN ('job_created', 'stretch_loaded', 'mission_approved')")}
    assert kinds == {"window_linked"}


def test_association_does_not_open_the_database_itself():
    tree = ast.parse((BRAIN_DIR / "association.py").read_text(encoding="utf-8"))
    called = {getattr(n.func, "attr", getattr(n.func, "id", None)) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not called & {"open_database", "connect", "open_checked_database"}


def test_association_sql_never_touches_evidence():
    sql = [s for s in _strings(BRAIN_DIR / "association.py") if re.search(r"\b(SELECT|INSERT)\b", s)]
    assert sql and not any("evidence" in s for s in sql)
