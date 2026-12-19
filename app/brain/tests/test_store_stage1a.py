"""Stage 1a acceptance tests for F8c storage (rev 6 + errata A1-A10).

Groups follow errata A6 (as amended by A7):
  A. SQLite environment checks (A4)
  B. Creation, structure and connection settings
  C. Update/delete refused on all seven tables (change 1)
  D. REPLACE refused for every unique rule of tables open in 1a (A2, A7)
  E. INSERT OR IGNORE and UPSERT refused (A3)
  F. Gap-free per-job seq (change 1)
  G. J4 and E2: the job and its first event (A1)
  H. Interim triggers keep later-stage tables closed (A7)
  I. STRICT types
  J. Opening checks (A5)
  K. Error translation (A3)
  L. Code guards (A3 and rev 6 guards)

Tests that attack rules on tables closed in stage 1a use a TEST COPY with
the interim insert triggers dropped (storage_helpers.populate_test_copy).
"""

from __future__ import annotations

import ast
import hashlib
import re
import sqlite3
from pathlib import Path

import pytest

from app.brain import schema, store
from app.brain.errors import BrainError
from app.brain.storage_errors import DatabaseRefusedError, DatabaseRuleError, SQLiteEnvironmentError
from app.brain.tests.storage_helpers import (
    BUSY_TIMEOUT_MS,
    CONFIG_BYTES,
    INTERIM_INSERT_TRIGGERS,
    JOB_TIME,
    count,
    fetch_row,
    insert_job,
    logical_snapshot,
    populate_test_copy,
    raw_connect,
    seq_test_copy,
)

BRAIN_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture
def db_path(tmp_path) -> Path:
    """A freshly created stage 1a database."""
    path = tmp_path / "brain.db"
    store.create_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    return path


@pytest.fixture
def db_with_job(db_path) -> Path:
    connection = raw_connect(db_path, recursive_triggers=True)
    insert_job(connection)
    connection.close()
    return db_path


def refused_code(error: BaseException) -> str:
    """'AG:DUPLICATE_KEY: ...' -> 'DUPLICATE_KEY'."""
    message = str(error)
    assert message.startswith("AG:"), f"not a schema-rule refusal: {message}"
    return message[3:].split(":", 1)[0]


# --- A. SQLite environment checks (A4) --------------------------------------------


def test_environment_check_passes_here():
    store.check_sqlite_environment()
    assert sqlite3.sqlite_version_info >= store.MIN_SQLITE_VERSION


def test_too_old_sqlite_is_refused_and_nothing_is_created(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_sqlite_version_info", lambda: (3, 36, 0))
    path = tmp_path / "brain.db"
    with pytest.raises(SQLiteEnvironmentError, match="SQLite 3.37.0 or newer is required.*3.36.0"):
        store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    assert not path.exists()


class _ProbeWrapper:
    """A real in-memory connection that pretends one capability is missing."""

    def __init__(self, broken: str) -> None:
        self._real = sqlite3.connect(":memory:", isolation_level=None)
        self._broken = broken

    def execute(self, sql: str, *args):
        if self._broken == "json_type" and "json_type" in sql:
            raise sqlite3.OperationalError("no such function: json_type")
        if self._broken == "strict" and sql.startswith("INSERT INTO strict_probe"):
            return None  # pretend the wrong-typed value was accepted
        return self._real.execute(sql, *args)

    def close(self) -> None:
        self._real.close()


def test_missing_json_function_is_named_and_nothing_is_created(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_probe_connect", lambda: _ProbeWrapper("json_type"))
    path = tmp_path / "brain.db"
    with pytest.raises(SQLiteEnvironmentError, match="JSON function json_type is not available"):
        store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    assert not path.exists()


def test_strict_not_enforced_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_probe_connect", lambda: _ProbeWrapper("strict"))
    with pytest.raises(SQLiteEnvironmentError, match="STRICT tables did not refuse"):
        store.open_database(tmp_path / "brain.db", busy_timeout_ms=BUSY_TIMEOUT_MS)


# --- B. Creation, structure and connection settings --------------------------------


EXPECTED_TABLES = {"jobs", "stretches", "events", "ledger_state", "evidence", "missions", "mission_windows", "drone_status"}


def test_fresh_database_has_the_complete_schema(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    names = {kind: set() for kind in ("table", "index", "trigger")}
    for kind, name in connection.execute(
        "SELECT type, name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
    ):
        names[kind].add(name)
    assert names["table"] == EXPECTED_TABLES
    assert names["index"] == set(schema.INDEXES)
    assert names["trigger"] == set(schema.TRIGGERS)
    assert connection.execute("PRAGMA application_id").fetchone()[0] == schema.APPLICATION_ID
    assert connection.execute("PRAGMA user_version").fetchone()[0] == schema.SCHEMA_VERSION
    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert store.full_integrity_check(connection) == ["ok"]


def test_every_table_is_strict(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    strict = {row[1]: row[5] for row in connection.execute("PRAGMA table_list") if row[1] in EXPECTED_TABLES}
    assert strict == {table: 1 for table in EXPECTED_TABLES}


def test_l3_and_no_interim_gap_for_ledger_state(db_path):
    """ledger_state: L3 since stage 1a; the interim insert/update triggers replaced by L1/L2 in 1b (A7)."""
    for name in ("l_key", "l_insert_rules", "l_update_rules", "l_no_delete"):
        assert name in schema.TRIGGERS
    assert "interim_ledger_insert" not in schema.TRIGGERS
    assert "interim_ledger_update" not in schema.TRIGGERS


def test_writer_connection_settings(db_path):
    connection = store.connect(db_path, busy_timeout_ms=1234)
    assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert connection.execute("PRAGMA recursive_triggers").fetchone()[0] == 1
    assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
    assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL


def test_read_only_connection_cannot_write(db_path):
    connection = store.connect(db_path, busy_timeout_ms=BUSY_TIMEOUT_MS, read_only=True)
    assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
    with pytest.raises(sqlite3.Error):
        insert_job(connection)


def test_create_refuses_an_existing_file(db_path):
    with pytest.raises(DatabaseRefusedError, match="already exists"):
        store.create_database(db_path, busy_timeout_ms=BUSY_TIMEOUT_MS)


def test_open_creates_then_reopens_with_data_kept(tmp_path):
    path = tmp_path / "brain.db"
    handle = store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    assert handle.writable and handle.findings == ()
    with store.transaction(handle.connection):
        insert_job(handle.connection)
    handle.close()
    handle = store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    assert handle.writable
    assert count(handle.connection, "jobs") == 1
    handle.close()


# --- C. Update and delete refused on all seven tables (change 1) ---------------------


UPDATES = [
    ("jobs", "UPDATE jobs SET route_name = 'changed'", "IMMUTABLE"),
    ("jobs", "UPDATE jobs SET job_id = 99", "IMMUTABLE"),
    ("stretches", "UPDATE stretches SET width_m = 1.0", "IMMUTABLE"),
    ("events", "UPDATE events SET reason = 'changed' WHERE seq = 1", "IMMUTABLE"),
    ("events", "UPDATE events SET seq = 9 WHERE seq = 2", "IMMUTABLE"),
    ("events", "UPDATE events SET job_id = 2 WHERE seq = 2", "IMMUTABLE"),
    ("ledger_state", "UPDATE ledger_state SET state = 'assigned', drone_id = 1, trip = 1", "LEDGER_UPDATE_INVALID"),
    ("evidence", "UPDATE evidence SET file = 'changed.mp4'", "IMMUTABLE"),
    ("missions", "UPDATE missions SET trip = 2", "IMMUTABLE"),
    ("mission_windows", "UPDATE mission_windows SET source = 'live'", "IMMUTABLE"),
    ("drone_status", "UPDATE drone_status SET battery_percent = 50", "IMMUTABLE"),
]


@pytest.mark.parametrize(("table", "sql", "code"), UPDATES)
def test_update_is_refused(db_path, table, sql, code):
    connection = populate_test_copy(db_path)
    before = logical_snapshot(connection)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        connection.execute(sql)
    assert refused_code(caught.value) == code
    assert logical_snapshot(connection) == before


@pytest.mark.parametrize("table", sorted(EXPECTED_TABLES))
def test_delete_is_refused(db_path, table):
    connection = populate_test_copy(db_path)
    before = logical_snapshot(connection)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        connection.execute(f"DELETE FROM {table}")
    assert refused_code(caught.value) == "NO_DELETE"
    assert logical_snapshot(connection) == before


@pytest.mark.parametrize("recursive", [True, False], ids=["recursive_on", "recursive_off"])
def test_update_or_replace_on_ledger_state_is_refused(db_path, recursive):
    populate_test_copy(db_path).close()
    connection = raw_connect(db_path, recursive_triggers=recursive)
    row = fetch_row(connection, "ledger_state", "stretch_id = 1")
    before = logical_snapshot(connection)
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE OR REPLACE ledger_state SET stretch_id = 2 WHERE stretch_id = 1")
    assert fetch_row(connection, "ledger_state", "stretch_id = 1") == row
    assert logical_snapshot(connection) == before


# --- D and E. REPLACE, IGNORE and UPSERT on every unique rule open in 1a ----------------
#
# Stage 1a opens jobs and events only (A7); the other tables' unique rules
# are tested in the step that opens them. Each case checks: refused with the
# expected code; original row unchanged (all columns, BLOBs included); row
# count unchanged; logical snapshot unchanged. Run with recursive_triggers
# on and off.

CONFLICT_FORMS = {
    # name: (verb, suffix builder taking the conflict target)
    "insert_or_replace": ("INSERT OR REPLACE", lambda target, update: ""),
    "replace_into": ("REPLACE", lambda target, update: ""),
    "insert_or_ignore": ("INSERT OR IGNORE", lambda target, update: ""),
    "on_conflict_do_nothing": ("INSERT", lambda target, update: f"ON CONFLICT ({target}) DO NOTHING"),
    "on_conflict_do_update": ("INSERT", lambda target, update: f"ON CONFLICT ({target}) DO UPDATE SET {update}"),
}


def _event_insert(connection, verb, suffix, *, event_id, seq):
    columns = "job_id, seq, time_utc, kind, drone_id, trip, mission_id, reason"
    values = [1, seq, JOB_TIME, "mission_approved", 1, 1, 1, "attacker"]
    if event_id is not None:
        columns = "event_id, " + columns
        values = [event_id, *values]
    marks = ", ".join("?" for _ in values)
    connection.execute(f"{verb} INTO events ({columns}) VALUES ({marks}) {suffix}", values)


UNIQUE_RULES = {
    # name: (prepare database, attempt(connection, verb, suffix), target, update, row selector, allowed codes)
    "jobs.job_id": (
        "job",
        lambda c, verb, suffix: insert_job(c, verb, suffix, job_id=1, route_name="attacker"),
        "job_id",
        "route_name = 'attacker'",
        ("jobs", "job_id = 1"),
        {"DUPLICATE_KEY"},
    ),
    "events.event_id": (
        "seqcopy",
        lambda c, verb, suffix: _event_insert(c, verb, suffix, event_id=2, seq=4),
        "event_id",
        "reason = 'attacker'",
        ("events", "event_id = 2"),
        {"DUPLICATE_KEY"},
    ),
    "events.(job_id, seq)": (
        "seqcopy",
        lambda c, verb, suffix: _event_insert(c, verb, suffix, event_id=None, seq=3),
        "job_id, seq",
        "reason = 'attacker'",
        ("events", "job_id = 1 AND seq = 3"),
        # A repeated seq also breaks the seq rule; whichever trigger SQLite
        # runs first refuses it. Both are refusals; the row is what matters.
        {"DUPLICATE_KEY", "SEQ_NOT_NEXT"},
    ),
}


@pytest.mark.parametrize("recursive", [True, False], ids=["recursive_on", "recursive_off"])
@pytest.mark.parametrize("form", list(CONFLICT_FORMS))
@pytest.mark.parametrize("rule", list(UNIQUE_RULES))
def test_conflicting_insert_is_refused_and_original_row_kept(db_path, rule, form, recursive):
    prepare, attempt, target, update, (table, where), codes = UNIQUE_RULES[rule]
    if prepare == "job":
        setup = raw_connect(db_path, recursive_triggers=True)
        insert_job(setup)
    else:
        setup = seq_test_copy(db_path)
    setup.close()

    connection = raw_connect(db_path, recursive_triggers=recursive)
    original = fetch_row(connection, table, where)
    assert original is not None
    rows_before = count(connection, table)
    snapshot_before = logical_snapshot(connection)

    verb, suffix_for = CONFLICT_FORMS[form]
    with pytest.raises(sqlite3.IntegrityError) as caught:
        attempt(connection, verb, suffix_for(target, update))

    assert refused_code(caught.value) in codes
    assert fetch_row(connection, table, where) == original
    assert count(connection, table) == rows_before
    assert logical_snapshot(connection) == snapshot_before


# --- F. Gap-free per-job seq (change 1) --------------------------------------------


def _add_event(connection, seq, job_id=1):
    connection.execute(
        "INSERT INTO events (job_id, seq, time_utc, kind, drone_id, trip, mission_id, reason) "
        "VALUES (?, ?, ?, 'mission_approved', 1, 1, 1, 'test event')",
        (job_id, seq, JOB_TIME),
    )


def _seqs(connection, job_id=1):
    return [row[0] for row in connection.execute("SELECT seq FROM events WHERE job_id = ? ORDER BY seq", (job_id,))]


def test_seq_must_be_next_and_refusal_consumes_nothing(db_path):
    connection = seq_test_copy(db_path)  # job 1 has seq 1, 2, 3
    with pytest.raises(sqlite3.IntegrityError) as caught:
        _add_event(connection, 5)
    assert refused_code(caught.value) == "SEQ_NOT_NEXT"
    _add_event(connection, 4)  # the refused attempt did not use up a number
    assert _seqs(connection) == [1, 2, 3, 4]


def test_repeated_seq_is_refused(db_path):
    connection = seq_test_copy(db_path)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        _add_event(connection, 3)
    assert refused_code(caught.value) in {"DUPLICATE_KEY", "SEQ_NOT_NEXT"}
    assert _seqs(connection) == [1, 2, 3]


def test_seq_stays_gap_free_after_full_rollback(db_path):
    connection = seq_test_copy(db_path)
    connection.execute("BEGIN IMMEDIATE")
    _add_event(connection, 4)
    _add_event(connection, 5)
    connection.execute("ROLLBACK")
    assert _seqs(connection) == [1, 2, 3]
    _add_event(connection, 4)
    assert _seqs(connection) == [1, 2, 3, 4]


def test_seq_stays_gap_free_after_savepoint_rollback(db_path):
    connection = seq_test_copy(db_path)
    connection.execute("BEGIN IMMEDIATE")
    _add_event(connection, 4)
    connection.execute("SAVEPOINT partial")
    _add_event(connection, 5)
    connection.execute("ROLLBACK TO partial")
    _add_event(connection, 5)
    connection.execute("COMMIT")
    assert _seqs(connection) == [1, 2, 3, 4, 5]


def test_seq_is_per_job(db_path):
    connection = seq_test_copy(db_path)
    second_job = insert_job(connection, route_id="R-002")
    _add_event(connection, 4)  # job 1 continues
    assert _seqs(connection, job_id=1) == [1, 2, 3, 4]
    assert _seqs(connection, job_id=second_job) == [1]


# --- G. J4 and E2: a job and its first event (A1) -------------------------------------


def test_job_insert_creates_exactly_one_job_created_event(db_path):
    handle = store.open_database(db_path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    with store.transaction(handle.connection):
        job_id = insert_job(handle.connection)
    events = handle.connection.execute(
        "SELECT seq, kind, time_utc, reason, stretch_id, drone_id, trip FROM events WHERE job_id = ?", (job_id,)
    ).fetchall()
    assert events == [(1, "job_created", JOB_TIME, "job created", None, None, None)]


def test_job_insert_fails_entirely_if_its_event_fails(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute(
        "CREATE TRIGGER test_force_fail BEFORE INSERT ON events WHEN NEW.kind = 'job_created' "
        "BEGIN SELECT RAISE(ABORT, 'AG:TEST_FORCED: forced failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError) as caught:
        insert_job(connection)
    assert refused_code(caught.value) == "TEST_FORCED"
    assert count(connection, "jobs") == 0
    assert count(connection, "events") == 0


def test_direct_job_created_for_existing_job_is_refused(db_with_job):
    connection = raw_connect(db_with_job, recursive_triggers=True)
    for seq, codes in ((1, {"DUPLICATE_KEY", "SEQ_NOT_NEXT"}), (2, {"FIRST_EVENT"})):
        with pytest.raises(sqlite3.IntegrityError) as caught:
            connection.execute(
                "INSERT INTO events (job_id, seq, time_utc, kind, reason) VALUES (1, ?, ?, 'job_created', 'x')",
                (seq, JOB_TIME),
            )
        assert refused_code(caught.value) in codes
    assert _seqs(connection) == [1]


def test_first_event_must_be_job_created(db_path):
    """E2 on its own: on a test copy without J4, a job has no events; the first event
    written for it (here M4's mission_approved, at seq 1) is refused, and the mission
    insert that caused it is undone."""
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute("DROP TRIGGER IF EXISTS j_created_event")
    insert_job(connection)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        connection.execute("INSERT INTO missions VALUES (1, 1, 1, 1, ?, '{}')", (JOB_TIME,))
    assert refused_code(caught.value) == "FIRST_EVENT"
    assert count(connection, "missions") == 0
    assert count(connection, "events") == 0


# --- H. Interim triggers keep later-stage tables closed (A7) ---------------------------


# The "still closed" checks (test_later_stage_writes_are_refused) were removed in
# stage 1c: every table and event kind is now open with its full rules, tested in
# test_store_stage1b.py and test_store_stage1c.py.


def test_every_table_is_closed_or_fully_protected():
    """No table accepts inserts without either its interim trigger or its full key/rule triggers."""
    insert_guards = {
        "jobs": "j_key", "events": "e_key", "stretches": "s_key",
        "ledger_state": "l_key", "missions": "m_key",
        "evidence": "v_key", "mission_windows": "w_key",
        "drone_status": "d_key",
    }
    assert set(insert_guards) == EXPECTED_TABLES
    for trigger in insert_guards.values():
        assert trigger in schema.TRIGGERS
    assert INTERIM_INSERT_TRIGGERS == ()
    assert [name for name in schema.TRIGGERS if name.startswith("interim_")] == []


# --- I. STRICT types ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "value"),
    [("width_m", "not a number"), ("route_id", b"\x00\x01"), ("drone_config_size", "two")],
)
def test_strict_refuses_wrong_typed_values(db_path, column, value):
    connection = raw_connect(db_path, recursive_triggers=True)
    with pytest.raises(sqlite3.IntegrityError, match="cannot store"):
        insert_job(connection, **{column: value})
    assert count(connection, "jobs") == 0


def test_strict_converts_numeric_text_and_python_validation_must_catch_it(db_path):
    """Documents a correction to rev 6: STRICT converts '500' to 500.0 rather than refusing it.

    Text that is a valid number is stored as a number. F8b's Python
    validation already rejects '500' before it reaches SQL.
    """
    connection = raw_connect(db_path, recursive_triggers=True)
    insert_job(connection, width_m="40")
    assert connection.execute("SELECT width_m, typeof(width_m) FROM jobs").fetchone() == (40.0, "real")


# --- J. Opening checks (A5) ----------------------------------------------------------


def _open(path):
    return store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)


def test_clean_database_opens_writable_with_no_findings(db_path):
    handle = _open(db_path)
    assert handle.writable and handle.findings == ()


def test_changed_trigger_body_opens_read_only(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute("DROP TRIGGER e_seq_next")
    connection.execute(
        "CREATE TRIGGER e_seq_next BEFORE INSERT ON events WHEN 0 BEGIN SELECT RAISE(ABORT, 'x'); END"
    )
    connection.close()
    handle = _open(db_path)
    assert not handle.writable
    assert any(f.code == "SCHEMA_ALTERED" and "e_seq_next" in f.message for f in handle.findings)
    with pytest.raises(sqlite3.Error):
        insert_job(handle.connection)


def test_dropped_index_opens_read_only(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute("DROP INDEX evidence_one_valid")
    connection.close()
    handle = _open(db_path)
    assert not handle.writable
    assert any("evidence_one_valid" in f.message for f in handle.findings)


def test_extra_trigger_opens_read_only(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute("CREATE TRIGGER extra AFTER INSERT ON jobs BEGIN SELECT 1; END")
    connection.close()
    handle = _open(db_path)
    assert not handle.writable
    assert any("Unexpected trigger extra" in f.message for f in handle.findings)


def test_test_copy_with_a_protective_trigger_dropped_cannot_be_used_normally(db_path):
    seq_test_copy(db_path).close()  # drops e5_once
    handle = _open(db_path)
    assert not handle.writable
    assert {f.code for f in handle.findings} == {"SCHEMA_ALTERED"}
    assert any("e5_once" in f.message for f in handle.findings)


def test_whitespace_only_change_is_not_reported(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    original = schema.TRIGGERS["e_first_event"]
    connection.execute("DROP TRIGGER e_first_event")
    connection.execute(original.replace("\n", "\n\n      ").replace(" ", "  ", 3))
    connection.close()
    handle = _open(db_path)
    assert handle.writable and handle.findings == ()


def test_wrong_application_id_is_refused(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute("PRAGMA application_id = 123")
    connection.close()
    with pytest.raises(DatabaseRefusedError, match="not an AstraGrid Brain database"):
        _open(db_path)


def test_wrong_schema_version_is_refused(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute("PRAGMA user_version = 3")
    connection.close()
    with pytest.raises(DatabaseRefusedError, match="schema version 3"):
        _open(db_path)


def test_open_migrates_exact_v1_schema_additively_and_keeps_job_rows(tmp_path):
    path = tmp_path / "legacy-v1.db"
    current = store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    with store.transaction(current.connection):
        insert_job(current.connection)
    current.close()

    legacy = raw_connect(path, recursive_triggers=True)
    legacy.execute("DROP INDEX drone_status_job")
    legacy.execute("DROP TABLE drone_status")
    legacy.execute("PRAGMA user_version = 1")
    legacy.close()

    migrated = store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    try:
        assert migrated.writable and migrated.findings == ()
        assert migrated.connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert count(migrated.connection, "jobs") == 1
        assert migrated.connection.execute("SELECT count(*) FROM drone_status").fetchone()[0] == 0
    finally:
        migrated.close()


def test_config_bytes_with_windows_line_endings_are_kept_exactly(db_path):
    handle = _open(db_path)
    with store.transaction(handle.connection):
        insert_job(handle.connection)
    stored, digest, size = handle.connection.execute(
        "SELECT drone_config_bytes, drone_config_sha256, drone_config_size FROM jobs"
    ).fetchone()
    assert stored == CONFIG_BYTES and b"\r\n" in stored
    assert digest == hashlib.sha256(stored).hexdigest()
    assert size == len(stored)


# --- K. Error translation (A3) -------------------------------------------------------


def test_refusal_inside_transaction_surfaces_as_named_brain_error_and_rolls_back(db_with_job):
    handle = _open(db_with_job)
    with pytest.raises(DatabaseRuleError) as caught:
        with store.transaction(handle.connection):
            insert_job(handle.connection, route_id="R-NEW")  # fine on its own
            insert_job(handle.connection, job_id=1)  # duplicate key
    assert caught.value.code == "DUPLICATE_KEY"
    assert isinstance(caught.value, BrainError)
    assert count(handle.connection, "jobs") == 1  # the first insert was rolled back too


def test_plain_constraint_failure_is_translated(db_path):
    handle = _open(db_path)
    with pytest.raises(DatabaseRuleError) as caught:
        with store.transaction(handle.connection):
            insert_job(handle.connection, width_m=-1.0)
    assert caught.value.code == "CONSTRAINT"


# --- L. Code guards --------------------------------------------------------------------


def _brain_modules() -> list[Path]:
    return sorted(path for path in BRAIN_DIR.glob("*.py"))


def _sql_strings(path: Path) -> list[str]:
    """String constants in a module, excluding docstrings."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    return [
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    ]


CONFLICT_CLAUSE = re.compile(
    r"\bOR\s+(REPLACE|IGNORE|FAIL|ROLLBACK|ABORT)\b|\bREPLACE\s+INTO\b|\bON\s+CONFLICT\b", re.IGNORECASE
)


def test_no_conflict_clauses_in_brain_code():
    offenders = [
        f"{path.name}: {text[:60]!r}"
        for path in _brain_modules() for text in _sql_strings(path) if CONFLICT_CLAUSE.search(text)
    ]
    assert offenders == []


def test_no_ordering_by_event_id():
    offenders = [
        path.name for path in _brain_modules() for text in _sql_strings(path)
        if re.search(r"ORDER\s+BY\s+event_id", text, re.IGNORECASE)
    ]
    assert offenders == []


def test_only_the_schema_writes_ledger_state_or_generated_events():
    write = re.compile(r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+ledger_state\b", re.IGNORECASE)
    generated = re.compile(r"\b(job_created|stretch_loaded|mission_approved)\b")
    offenders = [
        path.name for path in _brain_modules() if path.name != "schema.py"
        for text in _sql_strings(path) if write.search(text) or generated.search(text)
    ]
    assert offenders == []


# store.check_sqlite_environment deliberately catches SQLite errors from its
# probes: detecting a failure is its purpose, and each one is reported in the
# SQLiteEnvironmentError it raises. No other handler may swallow an error.
PROBE_HANDLERS_ALLOWED = {("store.py", "check_sqlite_environment")}


def test_sqlite_errors_are_never_silently_swallowed():
    offenders = []
    for path in _brain_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for handler in [n for n in ast.walk(function) if isinstance(n, ast.ExceptHandler)]:
                caught = ast.unparse(handler.type) if handler.type else "everything"
                if "sqlite3" not in caught:
                    continue
                if (path.name, function.name) in PROBE_HANDLERS_ALLOWED:
                    continue
                if not any(isinstance(n, ast.Raise) for n in ast.walk(handler)):
                    offenders.append(f"{path.name}:{function.name}:{handler.lineno}")
    assert offenders == []
