"""Stage 4: open_checked_database (R13).

  A. Outcomes: clean, corruption, warnings only, already read-only
  B. One snapshot under the write lock; a competing writer waits for the decision
  C. changed_since_check: T1-T3 (already-read-only branch), T4-T6 (after the
     lock is released, corruption branch), T7 (no false change)
  D. Every failure path closes every connection and releases the lock
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.brain import event_log as el
from app.brain import ledger, store
from app.brain.storage_errors import StorageError
from app.brain.tests.replay_helpers import (
    T1, ConnectionProxy, add_mission, can_take_write_lock, corrupt_db, last_seq, new_job_db, raw_change, writer,
)
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, insert_window

B = BUSY_TIMEOUT_MS


def clean_db(path: Path) -> Path:
    """Loaded job; mission 1 (drone 3) at seq 26; stretch 1 assigned at seq 27."""
    new_job_db(path)
    conn = writer(path)
    try:
        mission = add_mission(conn, 3)
        raw_change(conn, 1, "planned", "assigned", 3, 1, mission)
    finally:
        conn.close()
    return path


def alter_schema(path: Path) -> Path:
    """An extra index: the opening checks report SCHEMA_ALTERED; every trigger still applies."""
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE INDEX test_extra ON jobs (route_id)")
    conn.commit()
    conn.close()
    return path


def open_checked(path: Path) -> el.CheckedDatabase:
    return el.open_checked_database(path, busy_timeout_ms=B)


def wrap_writer(monkeypatch, **proxy_options) -> dict:
    """Make store.open_database hand back its connection inside a ConnectionProxy."""
    real = store.open_database
    seen: dict = {}

    def fake(path, *, busy_timeout_ms):
        handle = real(path, busy_timeout_ms=busy_timeout_ms)
        seen["proxy"] = ConnectionProxy(handle.connection, **proxy_options)
        return store.StoreHandle(handle.path, seen["proxy"], handle.writable, handle.findings)

    monkeypatch.setattr(store, "open_database", fake)
    return seen


def wrap_replay(monkeypatch, before=None) -> list[ConnectionProxy]:
    real = el._open_replay_connection
    made: list[ConnectionProxy] = []

    def opener(path, busy_timeout_ms):
        made.append(ConnectionProxy(real(path, busy_timeout_ms), before=before))
        return made[-1]

    monkeypatch.setattr(el, "_open_replay_connection", opener)
    return made


def other_commit(path: Path, stretch: int = 2) -> None:
    """Another connection commits one legal event: stretch planned -> assigned with mission 1 (drone 3)."""
    conn = writer(path)
    try:
        raw_change(conn, stretch, "planned", "assigned", 3, 1, 1)
    finally:
        conn.close()


def seq_now(path: Path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        return last_seq(conn)
    finally:
        conn.close()


def is_read_only(connection) -> bool:
    try:
        connection.execute("INSERT INTO jobs (route_id) VALUES ('x')")
    except sqlite3.OperationalError as error:
        return "readonly" in str(error).lower()
    return False


# --- A. Outcomes ---------------------------------------------------------------------------------


def test_clean_database_opens_writable(tmp_path):
    path = clean_db(tmp_path / "b.db")
    result = open_checked(path)
    try:
        assert result.writable and result.handle.findings == ()
        assert [r.has_corruption for r in result.replay_reports] == [False]
        assert (dict(result.checked_marker), result.changed_since_check, result.jobs_changed_since_check) == (
            {1: 27}, False, ())
        assert not result.handle.connection.in_transaction  # the lock was released
        ledger.change_state(result.handle, job_id=1, stretch_id=1, to_state="in_progress", reason="r", now_utc=T1)
    finally:
        result.handle.close()


def test_corruption_gives_a_new_read_only_handle_and_closes_the_writer(tmp_path, monkeypatch):
    path = corrupt_db(tmp_path / "b.db")
    seen = wrap_writer(monkeypatch)
    result = open_checked(path)
    try:
        assert seen["proxy"].closed and result.handle.connection is not seen["proxy"]
        assert not result.writable and is_read_only(result.handle.connection)
        assert result.handle.connection.execute("PRAGMA query_only").fetchone()[0] == 1
        assert [f.code for f in result.handle.findings] == ["REPLAY_CORRUPTION"]
        assert "Job 1" in result.handle.findings[0].message
        assert result.replay_reports[0].has_corruption
        with pytest.raises(ledger.DatabaseReadOnlyError):
            ledger.change_state(result.handle, job_id=1, stretch_id=2, to_state="assigned", reason="r",
                                now_utc=T1, mission_id=1)
        assert can_take_write_lock(path)
    finally:
        result.handle.close()


def test_warnings_alone_keep_the_database_writable(tmp_path):
    path = clean_db(tmp_path / "b.db")
    conn = writer(path)
    try:
        raw_change(conn, 1, "assigned", "in_progress", 3, 1, time_utc="2026-12-12T08:00:00.000Z")
    finally:
        conn.close()
    result = open_checked(path)
    try:
        assert result.writable
        assert [f.code for f in result.replay_reports[0].findings] == ["TIME_ORDER"]
    finally:
        result.handle.close()


def test_schema_findings_and_corruption_are_combined_on_the_moved_connection(tmp_path, monkeypatch):
    path = alter_schema(corrupt_db(tmp_path / "b.db"))
    seen = wrap_writer(monkeypatch)
    result = open_checked(path)
    assert result.handle.connection is seen["proxy"] and not seen["proxy"].closed  # moved, not duplicated
    assert {f.code for f in result.handle.findings} == {"SCHEMA_ALTERED", "REPLAY_CORRUPTION"}
    assert not result.writable
    result.handle.close()
    assert seen["proxy"].closed  # one owner: the returned handle


def test_schema_findings_with_a_clean_history(tmp_path):
    path = alter_schema(clean_db(tmp_path / "b.db"))
    result = open_checked(path)
    try:
        assert {f.code for f in result.handle.findings} == {"SCHEMA_ALTERED"}
        assert not result.writable and not result.replay_reports[0].has_corruption
    finally:
        result.handle.close()


def test_store_open_database_itself_is_unchanged(tmp_path):
    path = corrupt_db(tmp_path / "b.db")
    handle = store.open_database(path, busy_timeout_ms=B)
    try:
        assert handle.writable and handle.findings == ()  # Stage 1a behaviour: it does not replay
    finally:
        handle.close()


def test_every_job_is_reconciled_from_one_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "b.db"
    corrupt_db(path, jobs=2)  # the planted corruption is in job 1 only
    made = wrap_replay(monkeypatch)
    result = open_checked(path)
    try:
        assert len(made) == 1 and made[0].closed
        assert made[0].statements[:2] == ["BEGIN", "PRAGMA data_version"]
        assert made[0].statements.count("BEGIN") == 2  # the snapshot, then the marker check
        assert [r.job_id for r in result.replay_reports] == [1, 2]
        assert [f.code for f in result.handle.findings] == ["REPLAY_CORRUPTION"]  # only job 1 is corrupt
    finally:
        result.handle.close()


# --- B. One snapshot under the write lock -------------------------------------------------------------


def test_snapshot_is_read_while_the_write_lock_is_held(tmp_path, monkeypatch):
    path = clean_db(tmp_path / "b.db")
    log: list[tuple[str, str]] = []
    wrap_writer(monkeypatch, before=lambda _p, sql: log.append(("writer", sql)))
    wrap_replay(monkeypatch, before=lambda _p, sql: log.append(("replay", sql)))
    open_checked(path).handle.close()
    lock = log.index(("writer", "BEGIN IMMEDIATE"))
    release = log.index(("writer", "ROLLBACK"))
    reads = [i for i, (who, sql) in enumerate(log) if who == "replay" and sql.startswith("SELECT")]
    assert lock < log.index(("replay", "BEGIN")) and lock < reads[0] and reads[-1] < release


@pytest.mark.parametrize("make", [clean_db, corrupt_db], ids=["clean", "corruption"])
def test_a_competing_writer_waits_for_the_decision_and_commits_after_release(tmp_path, monkeypatch, make):
    path = make(tmp_path / "b.db")
    attempts: list[str] = []

    def try_to_write(_proxy, sql):
        if sql.startswith("SELECT") and not attempts:
            other = sqlite3.connect(str(path), isolation_level=None, timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                attempts.append("got the lock")
                other.execute("ROLLBACK")
            except sqlite3.OperationalError as error:
                attempts.append(str(error))
            finally:
                other.close()

    wrap_replay(monkeypatch, before=try_to_write)
    result = open_checked(path)
    try:
        assert attempts == ["database is locked"]
        before = seq_now(path)
        other_commit(path)
        assert seq_now(path) == before + 1
    finally:
        result.handle.close()


# --- C. changed_since_check ------------------------------------------------------------------------


def _commit_at(path: Path, test, nth: int = 1) -> dict:
    """A replay-connection hook: another connection commits when `test(sql)` is true for the nth time."""
    state = {"count": 0, "done": False}

    def before(_proxy, sql):
        if test(sql):
            state["count"] += 1
            if state["count"] == nth and not state["done"]:
                state["done"] = True
                other_commit(path)
    state["before"] = before
    return state


def test_t1_commit_after_v_snap_before_the_first_select_is_detected(tmp_path, monkeypatch, record_property):
    path = alter_schema(clean_db(tmp_path / "b.db"))
    state = _commit_at(path, lambda sql: sql.startswith("SELECT"))
    wrap_replay(monkeypatch, before=state["before"])
    result = open_checked(path)
    try:
        assert state["done"] and result.changed_since_check and result.jobs_changed_since_check == (1,)
        included = result.replay_reports[0].up_to_seq == 28
        record_property("pragma_data_version_starts_the_snapshot", str(not included))  # recorded, not assumed
    finally:
        result.handle.close()


def test_t2_commit_after_begin_before_v_snap_is_part_of_the_snapshot(tmp_path, monkeypatch):
    path = alter_schema(clean_db(tmp_path / "b.db"))
    state = _commit_at(path, lambda sql: sql == "PRAGMA data_version")
    wrap_replay(monkeypatch, before=state["before"])
    result = open_checked(path)
    try:
        assert state["done"] and not result.changed_since_check and result.jobs_changed_since_check == ()
        assert result.replay_reports[0].up_to_seq == 28 and result.checked_marker[1] == 28
    finally:
        result.handle.close()


def test_t3_commit_during_the_snapshot_is_excluded_and_detected(tmp_path, monkeypatch):
    path = alter_schema(clean_db(tmp_path / "b.db"))
    state = _commit_at(path, lambda sql: sql.startswith("SELECT"), nth=2)
    wrap_replay(monkeypatch, before=state["before"])
    result = open_checked(path)
    try:
        assert state["done"] and result.changed_since_check and result.jobs_changed_since_check == (1,)
        assert result.replay_reports[0].up_to_seq == 27  # snapshot isolation
    finally:
        result.handle.close()


def _at_marker_check(seen: dict, action) -> callable:
    """Hook for the replay connection's second BEGIN (the marker check), after the lock is released."""
    state = {"begins": 0}

    def before(_proxy, sql):
        if sql == "BEGIN":
            state["begins"] += 1
            if state["begins"] == 2:
                assert seen["proxy"].closed  # the writer and its lock are gone
                action()
    return before


def test_t4_commit_after_release_before_the_marker_check(tmp_path, monkeypatch):
    path = corrupt_db(tmp_path / "b.db")
    seen = wrap_writer(monkeypatch)
    wrap_replay(monkeypatch, before=_at_marker_check(seen, lambda: other_commit(path)))
    result = open_checked(path)
    try:
        assert result.changed_since_check and result.jobs_changed_since_check == (1,)
        assert result.replay_reports[0].up_to_seq == result.checked_marker[1] == 28  # still the checked snapshot
    finally:
        result.handle.close()


def test_t5_commit_after_the_marker_check_is_not_covered(tmp_path):
    path = corrupt_db(tmp_path / "b.db")
    result = open_checked(path)
    try:
        other_commit(path)
        assert not result.changed_since_check  # the field covers only snapshot start to marker start
        assert last_seq(result.handle.connection) == 29  # the read-only handle is live, not frozen
        assert result.replay_reports[0].up_to_seq == 28
    finally:
        result.handle.close()


def test_t6_a_commit_without_events_is_detected_with_no_job_named(tmp_path, monkeypatch):
    path = corrupt_db(tmp_path / "b.db")
    seen = wrap_writer(monkeypatch)

    def add_window():
        conn = writer(path)
        try:
            insert_window(conn, drone_id=3)
        finally:
            conn.close()

    wrap_replay(monkeypatch, before=_at_marker_check(seen, add_window))
    result = open_checked(path)
    try:
        assert result.changed_since_check and result.jobs_changed_since_check == ()
    finally:
        result.handle.close()


@pytest.mark.parametrize("make", [clean_db, corrupt_db], ids=["clean", "corruption"])
def test_t7_no_other_commit_means_no_change(tmp_path, make):
    """The snapshot, our own lock, ROLLBACK and writer close never count as a commit."""
    result = open_checked(make(tmp_path / "b.db"))
    try:
        assert not result.changed_since_check and result.jobs_changed_since_check == ()
    finally:
        result.handle.close()


# --- D. Failure paths ----------------------------------------------------------------------------------


def test_lock_not_obtained(tmp_path, monkeypatch):
    path = clean_db(tmp_path / "b.db")
    seen = wrap_writer(monkeypatch)
    holder = sqlite3.connect(str(path), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(StorageError) as caught:
            el.open_checked_database(path, busy_timeout_ms=50)
        assert "locked" in str(caught.value) and seen["proxy"].closed
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert can_take_write_lock(path)


def test_replay_connection_fails_writable_branch(tmp_path, monkeypatch):
    path = clean_db(tmp_path / "b.db")
    seen = wrap_writer(monkeypatch)

    def fail(path, busy_timeout_ms):
        raise el.ReplayOpenError("simulated")

    monkeypatch.setattr(el, "_open_replay_connection", fail)
    with pytest.raises(el.ReplayOpenError):
        open_checked(path)
    assert seen["proxy"].closed and can_take_write_lock(path)


def test_snapshot_read_fails_writable_branch(tmp_path, monkeypatch):
    path = clean_db(tmp_path / "b.db")
    seen = wrap_writer(monkeypatch)
    real = el._open_replay_connection
    made = []

    def opener(path, busy_timeout_ms):
        made.append(ConnectionProxy(real(path, busy_timeout_ms), fail_on="SELECT"))
        return made[-1]

    monkeypatch.setattr(el, "_open_replay_connection", opener)
    with pytest.raises(StorageError):
        open_checked(path)
    assert made[0].closed and made[0].statements[-1] == "ROLLBACK"  # read transaction ended, then closed
    assert seen["proxy"].closed and can_take_write_lock(path)


def test_reconciliation_fails_writable_branch(tmp_path, monkeypatch):
    path = clean_db(tmp_path / "b.db")
    seen = wrap_writer(monkeypatch)
    made = wrap_replay(monkeypatch)

    def broken(job, data):
        raise RuntimeError("simulated bug")

    monkeypatch.setattr(el, "_reconcile", broken)
    with pytest.raises(RuntimeError):
        open_checked(path)
    assert made[0].closed and seen["proxy"].closed and can_take_write_lock(path)


def test_rollback_failure_on_the_clean_path_gives_no_writable_handle(tmp_path, monkeypatch):
    path = clean_db(tmp_path / "b.db")
    seen = wrap_writer(monkeypatch, fail_on="ROLLBACK")
    with pytest.raises(StorageError):
        open_checked(path)
    assert seen["proxy"].closed and can_take_write_lock(path)


def test_replacement_connection_fails_in_the_corruption_branch(tmp_path, monkeypatch):
    path = corrupt_db(tmp_path / "b.db")
    seen = wrap_writer(monkeypatch)
    made = wrap_replay(monkeypatch)

    def fail(path, busy_timeout_ms):
        raise el.ReplayOpenError("simulated")

    monkeypatch.setattr(el, "_open_replacement_connection", fail)
    with pytest.raises(el.ReplayOpenError):
        open_checked(path)
    assert seen["proxy"].closed and made[0].closed and can_take_write_lock(path)


def test_failure_in_the_read_only_branch_closes_the_moved_connection(tmp_path, monkeypatch):
    path = alter_schema(corrupt_db(tmp_path / "b.db"))
    seen = wrap_writer(monkeypatch)
    made = wrap_replay(monkeypatch)

    def broken(job, data):
        raise RuntimeError("simulated bug")

    monkeypatch.setattr(el, "_reconcile", broken)
    with pytest.raises(RuntimeError):
        open_checked(path)
    assert seen["proxy"].closed and made[0].closed
