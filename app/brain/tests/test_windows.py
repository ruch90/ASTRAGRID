"""Stage 6b: flight-window intake and reading (windows.py).

  A. Valid imports and read-back
  B. Nothing else is written: no events, no links, replay unchanged
  C. Refusals store nothing
  D. Read-only handles, rollback and locking
  E. Lookups
  F. Code guards

Not tested here, because the rules are still open (P17(a), P17(b), P18):
overlapping or repeated windows, unknown drones, late flight logs, clock
tolerance, and any window-to-mission or evidence link.
"""

from __future__ import annotations

import ast
import dataclasses
import re
import sqlite3
from pathlib import Path

import pytest

from app.brain import event_log, ledger, store
from app.brain import windows as w
from app.brain.errors import ContractError
from app.brain.storage_errors import DatabaseRuleError, StorageError
from app.brain.tests.replay_helpers import T2, new_job_db
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, logical_snapshot

B = BUSY_TIMEOUT_MS
START = "2026-12-12T10:00:00.000Z"
END = "2026-12-12T10:25:30.250Z"


@pytest.fixture
def handle(tmp_path):
    opened = store.open_database(new_job_db(tmp_path / "brain.db", jobs=2), busy_timeout_ms=B)
    yield opened
    opened.close()


def imp(handle, **overrides) -> w.StoredWindow:
    args = {"job_id": 1, "drone_id": 3, "started_utc": START, "ended_utc": END, "source": "flight_log",
            "now_utc": T2, **overrides}
    return w.import_window(handle, **args)


def windows_count(handle) -> int:
    return handle.connection.execute("SELECT count(*) FROM mission_windows").fetchone()[0]


def refused(handle, error_type, call):
    before = logical_snapshot(handle.connection)
    with pytest.raises(error_type) as caught:
        call()
    assert logical_snapshot(handle.connection) == before and not handle.connection.in_transaction
    return caught.value


# --- A. Valid imports and read-back --------------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["live", "flight_log"])
def test_a_closed_window_is_stored_exactly(handle, source):
    stored = imp(handle, source=source)
    assert stored == w.StoredWindow(stored.window_id, 1, 3, START, END, source, T2)
    row = handle.connection.execute(
        "SELECT job_id, drone_id, started_utc, ended_utc, source, received_utc FROM mission_windows "
        "WHERE window_id = ?", (stored.window_id,)).fetchone()
    assert row == (1, 3, START, END, source, T2)
    assert w.get_window(handle, job_id=1, window_id=stored.window_id) == stored


def test_identical_closed_window_records_remain_distinct_brain_arrivals(handle):
    later = "2026-12-12T12:00:00.000Z"
    first = w.import_window(handle, job_id=1, drone_id=3, started_utc=START, ended_utc=END,
                            source="live", now_utc=T2)
    repeated = w.import_window(handle, job_id=1, drone_id=3, started_utc=START, ended_utc=END,
                               source="live", now_utc=later)
    assert repeated.window_id != first.window_id
    assert windows_count(handle) == 2


def test_the_sources_are_exactly_the_p2_list():
    assert w.WINDOW_SOURCES == ("live", "flight_log")


def test_a_window_may_start_and_end_at_the_same_instant(handle):
    stored = imp(handle, started_utc=START, ended_utc=START)
    assert (stored.started_utc, stored.ended_utc) == (START, START)


def test_a_window_may_cross_midnight_and_month_end(handle):
    stored = imp(handle, started_utc="2026-11-30T23:59:59.999Z", ended_utc="2026-12-01T00:00:00.000Z")
    assert stored.ended_utc == "2026-12-01T00:00:00.000Z"


def test_end_is_compared_as_a_time_to_the_millisecond(handle):
    assert imp(handle, started_utc="2026-12-12T10:00:00.999Z", ended_utc="2026-12-12T10:00:01.000Z")
    refused(handle, ContractError,
            lambda: imp(handle, started_utc="2026-12-12T10:00:01.000Z", ended_utc="2026-12-12T10:00:00.999Z"))
    refused(handle, ContractError,  # same second, end 1 ms before start
            lambda: imp(handle, started_utc="2026-12-12T10:00:00.500Z", ended_utc="2026-12-12T10:00:00.499Z"))


def test_drone_bound_follows_the_accepted_rule_until_p16_is_implemented(handle):
    """P16 (1 to 255) is approved but not implemented; the database CHECK and contracts still allow 0 or more."""
    assert imp(handle, drone_id=0).drone_id == 0
    assert imp(handle, drone_id=255).drone_id == 255
    refused(handle, ContractError, lambda: imp(handle, drone_id=-1))


def test_get_windows_returns_storage_order_and_filters_by_drone(handle):
    first = imp(handle, drone_id=3, source="live")
    second = imp(handle, drone_id=4)
    third = imp(handle, drone_id=3)
    other_job = imp(handle, job_id=2, drone_id=3)
    assert w.get_windows(handle, job_id=1) == (first, second, third)
    assert w.get_windows(handle, job_id=1, drone_id=3) == (first, third)
    assert w.get_windows(handle, job_id=1, drone_id=9) == ()
    assert w.get_windows(handle, job_id=2) == (other_job,)


def test_a_job_with_no_windows_reads_as_empty(handle):
    assert w.get_windows(handle, job_id=1) == ()


# --- B. Nothing else is written ------------------------------------------------------------------------------------


def _other_tables(connection) -> dict:
    tables = [t for (t,) in connection.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name <> 'mission_windows' ORDER BY name")]
    return {t: connection.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables}


def test_importing_writes_only_one_window_row(handle):
    before = _other_tables(handle.connection)
    imp(handle)
    imp(handle, source="live", drone_id=5)
    assert _other_tables(handle.connection) == before
    assert windows_count(handle) == 2


def test_no_window_event_or_link_is_written(handle):
    imp(handle)
    kinds = [k for (k,) in handle.connection.execute("SELECT DISTINCT kind FROM events")]
    assert not any("window" in k or "evidence" in k for k in kinds)


def test_replay_and_opening_checks_are_unchanged_after_imports(tmp_path):
    path = new_job_db(tmp_path / "replay.db")
    before = event_log.reconcile_job(path, job_id=1, busy_timeout_ms=B)
    writable = store.open_database(path, busy_timeout_ms=B)
    try:
        imp(writable)
        imp(writable, source="live")
    finally:
        writable.close()
    after = event_log.reconcile_job(path, job_id=1, busy_timeout_ms=B)
    assert after.findings == () and after.ledger == before.ledger and after.up_to_seq == before.up_to_seq
    checked = event_log.open_checked_database(path, busy_timeout_ms=B)
    try:
        assert checked.handle.writable and checked.handle.findings == ()
    finally:
        checked.handle.close()


# --- C. Refusals store nothing -------------------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["LIVE", "Flight_log", "video_file", "photo_file", "", " live", "live ", None, 1,
                                    b"live"])
def test_a_source_outside_p2_is_refused(handle, source):
    error = refused(handle, ContractError, lambda: imp(handle, source=source))
    assert "source" in str(error) and "P2" in str(error)


def test_a_window_ending_before_it_starts_is_refused(handle):
    error = refused(handle, ContractError,
                    lambda: imp(handle, started_utc=END, ended_utc=START))
    assert "ended_utc" in str(error) and "before started_utc" in str(error)


@pytest.mark.parametrize("field", ["started_utc", "ended_utc", "now_utc"])
@pytest.mark.parametrize("value", [None, "", "2026-12-12T10:00:00Z", "2026-12-12T10:00:00.00Z",
                                   "2026-12-12T10:00:00.000+00:00", "2026-12-12 10:00:00.000Z",
                                   "2026-02-30T10:00:00.000Z", "2026-12-12T24:00:00.000Z", 1765533600])
def test_times_must_be_p12(handle, field, value):
    error = refused(handle, ContractError, lambda: imp(handle, **{field: value}))
    assert field in str(error)


@pytest.mark.parametrize("value", [None, -1, True, False, 3.0, "3", "drone-3", [3]])
def test_an_invalid_drone_is_refused(handle, value):
    error = refused(handle, ContractError, lambda: imp(handle, drone_id=value))
    assert "drone_id" in str(error)


@pytest.mark.parametrize(("value", "error"), [(0, ContractError), (True, ContractError), ("1", ContractError),
                                              (1.0, ContractError), (9, ledger.JobNotFoundError)])
def test_job_id_is_checked(handle, value, error):
    refused(handle, error, lambda: imp(handle, job_id=value))


def test_every_check_runs_before_the_database_is_touched(handle, monkeypatch):
    """A refused import never opens a transaction."""
    def must_not_run(*args, **kwargs):
        raise AssertionError("transaction opened for an invalid window")
    monkeypatch.setattr(w, "transaction", must_not_run)
    for bad in ({"source": "x"}, {"ended_utc": "2026-12-12T09:00:00.000Z"}, {"drone_id": None},
                {"now_utc": "bad"}, {"job_id": 0}):
        with pytest.raises(ContractError):
            imp(handle, **bad)


def test_the_database_still_refuses_what_python_refuses(handle):
    """Defence in depth: the accepted schema refuses a blank source and a negative drone by itself."""
    for column, value in (("source", " "), ("drone_id", -1)):
        values = {"job_id": 1, "drone_id": 3, "started_utc": START, "ended_utc": END, "source": "live",
                  "received_utc": T2, column: value}
        with pytest.raises(sqlite3.IntegrityError):
            handle.connection.execute(
                f"INSERT INTO mission_windows ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                tuple(values.values()))
    assert windows_count(handle) == 0


# --- D. Read-only handles, rollback and locking -----------------------------------------------------------------------


def test_read_only_handles_refuse_imports_but_allow_reads(tmp_path):
    path = new_job_db(tmp_path / "ro.db")
    writable = store.open_database(path, busy_timeout_ms=B)
    stored = imp(writable)
    writable.close()
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE INDEX test_extra ON jobs (route_id)")  # SCHEMA_ALTERED: opens read-only
    conn.commit()
    conn.close()
    read_only = store.open_database(path, busy_timeout_ms=B)
    try:
        assert not read_only.writable
        with pytest.raises(ledger.DatabaseReadOnlyError):
            imp(read_only)
        assert w.get_window(read_only, job_id=1, window_id=stored.window_id) == stored
        assert w.get_windows(read_only, job_id=1) == (stored,)
    finally:
        read_only.close()


def test_a_failed_read_back_saves_nothing(handle, monkeypatch):
    real_read = w._read

    def wrong(connection, job, window_id):
        found = real_read(connection, job, window_id)
        return None if found is None else dataclasses.replace(found, received_utc="1999-01-01T00:00:00.000Z")
    monkeypatch.setattr(w, "_read", wrong)
    error = refused(handle, StorageError, lambda: imp(handle))
    assert "read-back" in str(error)


def test_a_database_rule_refusal_rolls_back_and_is_translated(handle, monkeypatch):
    """If the database ever refused the row, the refusal surfaces as a Brain error and nothing is kept."""
    monkeypatch.setattr(w, "_window_drone", lambda value: -1)  # bypass the Python check; the CHECK refuses
    error = refused(handle, DatabaseRuleError, lambda: imp(handle))
    assert error.code == "CONSTRAINT"


def test_a_locked_database_gives_a_translated_error_and_saves_nothing(tmp_path):
    path = new_job_db(tmp_path / "locked.db")
    writer_handle = store.open_database(path, busy_timeout_ms=50)
    other = sqlite3.connect(str(path), isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageError) as caught:
            imp(writer_handle)
        assert "locked" in str(caught.value) and not isinstance(caught.value, DatabaseRuleError)
        assert not writer_handle.connection.in_transaction
        other.execute("ROLLBACK")
        assert windows_count(writer_handle) == 0
        assert imp(writer_handle).window_id == 1
    finally:
        other.close()
        writer_handle.close()


# --- E. Lookups ----------------------------------------------------------------------------------------------------------


def test_lookups(handle):
    stored = imp(handle)
    with pytest.raises(w.WindowNotFoundError):
        w.get_window(handle, job_id=1, window_id=stored.window_id + 1)
    with pytest.raises(w.WindowNotFoundError):
        w.get_window(handle, job_id=2, window_id=stored.window_id)  # another job's window is not visible
    with pytest.raises(ledger.JobNotFoundError):
        w.get_window(handle, job_id=9, window_id=1)
    with pytest.raises(ledger.JobNotFoundError):
        w.get_windows(handle, job_id=9)
    for call in (lambda: w.get_window(handle, job_id=1, window_id="1"),
                 lambda: w.get_window(handle, job_id=True, window_id=1),
                 lambda: w.get_windows(handle, job_id=1, drone_id="3")):
        with pytest.raises(ContractError):
            call()


# --- F. Code guards -----------------------------------------------------------------------------------------------------

BRAIN_DIR = Path(w.__file__).parent


def _strings(path: Path) -> list[str]:
    return [n.value for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def test_only_windows_inserts_mission_windows():
    insert = re.compile(r"\bINSERT\s+(OR\s+\w+\s+)?INTO\s+mission_windows\b", re.IGNORECASE)
    writers = sorted({p.name for p in BRAIN_DIR.glob("*.py") for s in _strings(p) if insert.search(s)})
    assert writers == ["windows.py"]


def test_windows_writes_only_mission_windows_and_names_no_mission_or_event():
    text = " ".join(_strings(BRAIN_DIR / "windows.py"))
    writes = re.findall(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+(\w+)", text, re.IGNORECASE)
    assert set(writes) == {"mission_windows"}
    assert not re.search(r"\bevents\b|\bmission_id\b|\bmissions\b", " ".join(
        s for s in _strings(BRAIN_DIR / "windows.py") if re.search(r"\b(SELECT|INSERT|UPDATE|DELETE)\b", s)))


def test_windows_does_not_open_the_database_itself():
    tree = ast.parse((BRAIN_DIR / "windows.py").read_text(encoding="utf-8"))
    called = {getattr(n.func, "attr", getattr(n.func, "id", None)) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not called & {"open_database", "connect", "open_checked_database"}
