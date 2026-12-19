"""Stage 4: replay is read-only in WAL mode (rev 5 fix 6; Rev6 change 4; R14, R15).

Every W test uses an observer connection O, opened read-only and never used
to write; data_version is read only on O. Each runs on a clean history and on
one planted-corruption history. The checks:
  1. logical snapshot before and after (on O);
  2. O's data_version before and after;
  3. the statement trace of replay's own connection shows only reads;
  4. a forced write through replay's connection fails;
  5. row counts, through the per-table comparison.
"""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path

import pytest

from app.brain import event_log as el
from app.brain import store
from app.brain.tests.replay_helpers import (
    T1, ConnectionProxy, add_mission, corrupt_db, new_job_db, non_writable_folder, raw_change, wal_files, writer,
)
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, logical_snapshot

B = BUSY_TIMEOUT_MS
ALLOWED = re.compile(r"(BEGIN|COMMIT|ROLLBACK|SELECT\s.*|PRAGMA (data_version|application_id|user_version))", re.S)
TABLES = ("jobs", "stretches", "events", "ledger_state", "evidence", "missions", "mission_windows")


@pytest.fixture(params=["clean", "planted"])
def history(request, tmp_path):
    """A database whose connections are all closed. Mission 2 (drone 2) is ready for a writer's commit."""
    path = tmp_path / "wal.db"
    (corrupt_db if request.param == "planted" else new_job_db)(path)
    conn = writer(path)
    try:
        mission = add_mission(conn, 2, approved_utc=T1)
    finally:
        conn.close()
    return path, mission, request.param == "planted"


class Instrumented:
    """Replaces replay's connection opener: records the trace, runs a hook, forces a write before closing."""

    def __init__(self, monkeypatch, before=None):
        self.trace: list[str] = []
        self.forced_error: sqlite3.Error | None = None
        real = el._open_replay_connection

        def opener(path, busy_timeout_ms):
            connection = real(path, busy_timeout_ms)
            connection.set_trace_callback(self.trace.append)

            def force_write(_proxy):
                connection.set_trace_callback(None)
                try:
                    connection.execute("INSERT INTO jobs (route_id) VALUES ('forced')")
                except sqlite3.Error as error:
                    self.forced_error = error

            return ConnectionProxy(connection, before=before, on_close=force_write)

        monkeypatch.setattr(el, "_open_replay_connection", opener)

    def assert_read_only(self):
        assert self.trace and [s for s in self.trace if not ALLOWED.fullmatch(s.strip())] == []
        assert self.forced_error is not None and "readonly" in str(self.forced_error).lower()


def observer(path: Path) -> sqlite3.Connection:
    return store.connect(path, busy_timeout_ms=B, read_only=True)


def version(o: sqlite3.Connection) -> int:
    return o.execute("PRAGMA data_version").fetchone()[0]


def dump(o: sqlite3.Connection) -> dict[str, list[tuple]]:
    return {table: o.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in TABLES}


def run_replay(path: Path) -> el.ReplayReport:
    return el.reconcile_job(path, job_id=1, busy_timeout_ms=B)


def check_result(report: el.ReplayReport, planted: bool) -> None:
    assert report.has_corruption is planted
    if planted:
        assert "STATE_MISMATCH" in {f.code for f in report.findings}


def commit_on_select(conn: sqlite3.Connection, mission: int, after: callable = None):
    """A hook that makes `conn` commit one known event when replay runs its second SELECT.
    By then replay's read snapshot is certainly fixed."""
    state = {"selects": 0, "done": False}

    def before(_proxy, sql):
        if sql.startswith("SELECT"):
            state["selects"] += 1
        if state["selects"] == 2 and not state["done"]:
            state["done"] = True
            raw_change(conn, 5, "planned", "assigned", 2, 1, mission)
            if after is not None:
                after()
    return before, state


def test_w1_no_writer_and_wal_files_cleaned_up(history, monkeypatch):
    path, _, planted = history
    assert wal_files(path) == {"-wal": False, "-shm": False}  # the writer wrote, then closed
    o = observer(path)
    try:
        v0, snap0, rows0 = version(o), logical_snapshot(o), dump(o)
        tool = Instrumented(monkeypatch)
        check_result(run_replay(path), planted)
        assert (version(o), logical_snapshot(o), dump(o)) == (v0, snap0, rows0)
        tool.assert_read_only()
    finally:
        o.close()


def test_w2_writer_open_and_idle(history, monkeypatch):
    path, _, planted = history
    w = writer(path)
    o = observer(path)
    try:
        v0, snap0, rows0 = version(o), logical_snapshot(o), dump(o)
        tool = Instrumented(monkeypatch)
        check_result(run_replay(path), planted)
        assert (version(o), logical_snapshot(o), dump(o)) == (v0, snap0, rows0)
        tool.assert_read_only()
    finally:
        o.close()
        w.close()


def _assert_only_the_known_change(before: dict, after: dict) -> None:
    for table in TABLES:
        if table == "events":
            assert after[table][:-1] == before[table] and len(after[table]) == len(before[table]) + 1
            assert after[table][-1][4] == "state_change" and after[table][-1][5] == 5
        elif table == "ledger_state":
            changed = [new for old, new in zip(before[table], after[table]) if old != new]
            assert len(after[table]) == len(before[table]) and [row[1] for row in changed] == [5]
        else:
            assert after[table] == before[table]


def test_w3_writer_commits_during_replay(history, monkeypatch):
    path, mission, planted = history
    expected = run_replay(path)  # replay_to_seq/reconcile as at the moment replay starts
    w = writer(path)
    o = observer(path)
    try:
        v0, rows0 = version(o), dump(o)
        before, state = commit_on_select(w, mission)
        tool = Instrumented(monkeypatch, before=before)
        result = run_replay(path)
        assert state["done"] and result == expected  # the new event is not included
        _assert_only_the_known_change(rows0, dump(o))
        assert version(o) != v0  # the observer does see the writer's commit
        tool.assert_read_only()
    finally:
        o.close()
        w.close()


def test_w4_writer_closes_during_replay(history, monkeypatch, record_property):
    path, mission, planted = history
    expected = run_replay(path)
    w = writer(path)
    o = observer(path)
    try:
        rows0 = dump(o)

        def checkpoint_and_close():
            w.execute("PRAGMA wal_checkpoint(PASSIVE)")
            w.close()

        before, state = commit_on_select(w, mission, after=checkpoint_and_close)
        tool = Instrumented(monkeypatch, before=before)
        result = run_replay(path)
        assert state["done"] and result == expected
        _assert_only_the_known_change(rows0, dump(o))
        tool.assert_read_only()
        record_property("wal_files_after_writer_closed", str(wal_files(path)))  # recorded, not assumed
    finally:
        o.close()


def test_w5_control_a_writing_replay_is_caught(history):
    path, _, _ = history
    o = observer(path)
    try:
        v0, snap0, rows0 = version(o), logical_snapshot(o), dump(o)
        trace: list[str] = []
        conn = store.connect(path, busy_timeout_ms=B)  # deliberately writable
        conn.set_trace_callback(trace.append)
        add_mission(conn, 7, approved_utc=T1)
        conn.close()
        assert version(o) != v0
        assert logical_snapshot(o) != snap0 and dump(o) != rows0
        assert [s for s in trace if not ALLOWED.fullmatch(s.strip())]
    finally:
        o.close()


def test_read_only_data_folder_gives_a_clear_error_and_no_write_access(tmp_path):
    """Rev6 change 4 environment test. Only a subfolder of tmp_path is ever changed (R15)."""
    folder = tmp_path / "ro_data"
    folder.mkdir()
    path = new_job_db(folder / "brain.db")
    assert wal_files(path) == {"-wal": False, "-shm": False}
    with non_writable_folder(folder, tmp_path) as reached:
        if not reached:
            if os.name == "nt":
                pytest.fail("The folder could not be made non-writable on Windows; the test condition was not met.")
            pytest.skip("Cannot create a non-writable folder as this user (for example root).")
        with pytest.raises(el.ReplayOpenError, match="writable data folder"):
            el.reconcile_job(path, job_id=1, busy_timeout_ms=B)
        assert wal_files(path) == {"-wal": False, "-shm": False}
    assert el.reconcile_job(path, job_id=1, busy_timeout_ms=B).findings == ()


def test_the_folder_helper_refuses_paths_outside_the_test_folder(tmp_path):
    with pytest.raises(ValueError):
        with non_writable_folder(Path.cwd(), tmp_path):
            pass


@pytest.mark.parametrize("name", ["SQLITE_READONLY_DIRECTORY", "SQLITE_READONLY_CANTINIT", "SQLITE_CANTOPEN"])
def test_open_failures_are_named_by_sqlite_error_code(name):
    """The read-only-folder outcome recorded on Linux (SQLITE_READONLY_DIRECTORY) and its relatives
    become ReplayOpenError, whichever machine runs the suite."""
    error = sqlite3.OperationalError("simulated")
    error.sqlite_errorname = name
    assert isinstance(el._open_error(Path("brain.db"), error), el.ReplayOpenError)


def test_other_sqlite_errors_are_not_reported_as_open_failures():
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorname = "SQLITE_BUSY"
    translated = el._open_error(Path("brain.db"), error)
    assert not isinstance(translated, el.ReplayOpenError) and "locked" in str(translated)
