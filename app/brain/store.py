"""Opening, creating and checking the Brain's SQLite database (F8c stage 1a).

What this module does:
  * checks this computer's SQLite can run the schema (errata A4);
  * creates a new database from schema.py in one transaction;
  * opens connections with the required settings (rev 6, "settings");
  * checks an existing database before use (errata A5), and opens it
    read-only if anything is wrong;
  * provides the one-transaction helper used by every later write.

It knows no business rules. Those live in schema.py's triggers and, from
stage 2, in ledger.py.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.brain import schema
from app.brain.storage_errors import (
    DatabaseRefusedError,
    SQLiteEnvironmentError,
    translate_sqlite_error,
)

# Errata A4: first SQLite version with STRICT tables. Proposed minimum,
# pending the team's P22 report.
MIN_SQLITE_VERSION: tuple[int, int, int] = (3, 37, 0)


# --- A4: SQLite environment checks ---------------------------------------------


def _sqlite_version_info() -> tuple[int, ...]:
    """The SQLite library version Python is linked to. Separate so tests can replace it."""
    return sqlite3.sqlite_version_info


def _probe_connect() -> sqlite3.Connection:
    """In-memory connection used only for the startup probes. Replaceable in tests."""
    return sqlite3.connect(":memory:", isolation_level=None)


# Each JSON function used in CHECK constraints, with a call and its expected result.
_JSON_PROBES: tuple[tuple[str, str, object], ...] = (
    ("json_valid", "SELECT json_valid('[1, 2]')", 1),
    ("json_type", "SELECT json_type('[1, 2]')", "array"),
    ("json_array_length", "SELECT json_array_length('[1, 2]')", 2),
)


def check_sqlite_environment() -> None:
    """Raise SQLiteEnvironmentError listing every missing capability (A4).

    Checks: version >= 3.37.0; a STRICT table refuses a wrong-typed value;
    each JSON function used by the schema runs and returns the right result.
    A version number alone does not prove the JSON functions exist: before
    3.38.0 they were an optional build feature.
    """
    problems: list[str] = []

    version = tuple(_sqlite_version_info())
    if version < MIN_SQLITE_VERSION:
        needed = ".".join(str(part) for part in MIN_SQLITE_VERSION)
        found = ".".join(str(part) for part in version)
        problems.append(f"SQLite {needed} or newer is required; this Python uses SQLite {found}.")

    probe = _probe_connect()
    try:
        try:
            probe.execute("CREATE TEMP TABLE strict_probe (x REAL NOT NULL) STRICT")
            try:
                probe.execute("INSERT INTO strict_probe (x) VALUES ('not a number')")
                problems.append("STRICT tables did not refuse a wrong-typed value.")
            except sqlite3.Error:
                pass  # refused, as required
        except sqlite3.Error as error:
            problems.append(f"STRICT tables are not supported: {error}.")

        for name, sql, expected in _JSON_PROBES:
            try:
                result = probe.execute(sql).fetchone()[0]
            except sqlite3.Error as error:
                problems.append(f"JSON function {name} is not available: {error}.")
                continue
            if result != expected:
                problems.append(f"JSON function {name} returned {result!r}, expected {expected!r}.")
    finally:
        probe.close()

    if problems:
        raise SQLiteEnvironmentError("SQLite cannot run the Brain schema: " + " ".join(problems))


# --- Connections ----------------------------------------------------------------


def connect(path: str | Path, *, busy_timeout_ms: int, read_only: bool = False) -> sqlite3.Connection:
    """Open one connection with every setting the schema relies on.

    Writer and reader: foreign_keys = ON, recursive_triggers = ON (so delete
    triggers also run inside REPLACE, change 1), busy_timeout.
    Writer only: synchronous = FULL.
    Read-only: opened with mode=ro, then query_only = ON (change 4).
    Transactions are managed explicitly (isolation_level=None).

    busy_timeout_ms has no default on purpose: it is a tunable value and
    will come from settings (F15).
    """
    if read_only:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, isolation_level=None)
    else:
        connection = sqlite3.connect(str(path), isolation_level=None)

    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA recursive_triggers = ON")
    connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    if read_only:
        connection.execute("PRAGMA query_only = ON")
    else:
        connection.execute("PRAGMA synchronous = FULL")

    # Settings that silently fail would defeat the protections, so confirm them.
    if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise SQLiteEnvironmentError("Could not enable foreign keys on this connection.")
    if connection.execute("PRAGMA recursive_triggers").fetchone()[0] != 1:
        raise SQLiteEnvironmentError("Could not enable recursive triggers on this connection.")
    return connection


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run the block as one write transaction: all of it is saved, or none of it.

    BEGIN IMMEDIATE takes the write lock at the start, so only one writer
    works at a time (needed for gap-free seq, change 1). Any SQLite error
    rolls everything back and is raised as a named Brain error.

    Stage 3 fix (D6, 2026-12-12): a failure of BEGIN IMMEDIATE itself (for
    example, another program holds the write lock) or of COMMIT is now also
    raised as a named Brain error, and no transaction is left open.
    """
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as error:
        raise translate_sqlite_error(error) from error
    try:
        yield connection
    except sqlite3.Error as error:
        connection.execute("ROLLBACK")
        raise translate_sqlite_error(error) from error
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    try:
        connection.execute("COMMIT")
    except sqlite3.Error as error:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise translate_sqlite_error(error) from error


# --- Creating a database ---------------------------------------------------------


def create_database(path: str | Path, *, busy_timeout_ms: int) -> None:
    """Create a new, empty Brain database file from schema.py.

    Refuses if the file already exists. Every table, index and trigger is
    created in one transaction, so a failure leaves no half-built schema.
    """
    check_sqlite_environment()
    path = Path(path)
    if path.exists():
        raise DatabaseRefusedError(f"Cannot create {path}: the file already exists.")

    connection = connect(path, busy_timeout_ms=busy_timeout_ms)
    try:
        mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            raise SQLiteEnvironmentError(f"Could not switch the database to WAL mode (got {mode!r}).")
        with transaction(connection):
            for statement in schema.all_statements():
                connection.execute(statement)
            connection.execute(f"PRAGMA application_id = {schema.APPLICATION_ID}")
            connection.execute(f"PRAGMA user_version = {schema.SCHEMA_VERSION}")
    finally:
        connection.close()


# --- A5: checking a database on opening --------------------------------------------


@dataclass(frozen=True)
class Finding:
    """One problem found when checking a database. `code` is stable for tests."""

    code: str
    message: str


@dataclass
class StoreHandle:
    """An open Brain database.

    `writable` is False when the opening checks found a problem: the
    connection is then read-only and `findings` says why.
    """

    path: Path
    connection: sqlite3.Connection
    writable: bool
    findings: tuple[Finding, ...]

    def close(self) -> None:
        self.connection.close()


def _normalise_sql(sql: str) -> str:
    """Collapse runs of whitespace, so layout changes alone are not reported."""
    return " ".join(sql.split())


def _schema_objects(connection: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """name -> (type, normalised SQL) for every table, index and trigger we created."""
    rows = connection.execute(
        "SELECT type, name, sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {name: (kind, _normalise_sql(sql)) for kind, name, sql in rows}


def _structure(connection: sqlite3.Connection) -> dict[str, object]:
    """Columns, indexes (including partial ones) and foreign keys, table by table."""
    result: dict[str, object] = {}
    for table in sorted(schema.TABLES):
        result[f"{table}:columns"] = connection.execute(f"PRAGMA table_xinfo({table})").fetchall()
        result[f"{table}:foreign_keys"] = sorted(
            row[2:] for row in connection.execute(f"PRAGMA foreign_key_list({table})").fetchall()
        )
        indexes = sorted(row[1:] for row in connection.execute(f"PRAGMA index_list({table})").fetchall())
        result[f"{table}:indexes"] = indexes
        for index in indexes:
            result[f"index:{index[0]}"] = connection.execute(f"PRAGMA index_xinfo({index[0]})").fetchall()
    return result


def _reference(version: int = schema.SCHEMA_VERSION) -> sqlite3.Connection:
    """An in-memory database built from the same constants, used as the expected schema."""
    reference = sqlite3.connect(":memory:", isolation_level=None)
    for statement in schema.all_statements(version):
        reference.execute(statement)
    return reference


def check_schema(connection: sqlite3.Connection, *, version: int | None = None) -> list[Finding]:
    """Compare a database with the expected schema; return every difference found (A5)."""
    findings: list[Finding] = []
    expected_version = version if version is not None else connection.execute("PRAGMA user_version").fetchone()[0]
    reference = _reference(expected_version)
    try:
        expected = _schema_objects(reference)
        actual = _schema_objects(connection)
        for name in sorted(expected.keys() - actual.keys()):
            findings.append(Finding("SCHEMA_ALTERED", f"{expected[name][0]} {name} is missing."))
        for name in sorted(actual.keys() - expected.keys()):
            findings.append(Finding("SCHEMA_ALTERED", f"Unexpected {actual[name][0]} {name}."))
        for name in sorted(expected.keys() & actual.keys()):
            if expected[name] != actual[name]:
                findings.append(Finding("SCHEMA_ALTERED", f"{expected[name][0]} {name} differs from the expected SQL."))

        expected_structure = _structure(reference)
        actual_structure = _structure(connection)
        for key in sorted(expected_structure.keys() | actual_structure.keys()):
            if expected_structure.get(key) != actual_structure.get(key):
                findings.append(Finding("SCHEMA_ALTERED", f"Structure differs: {key}."))
    finally:
        reference.close()

    quick = connection.execute("PRAGMA quick_check").fetchall()
    if quick != [("ok",)]:
        findings.append(Finding("QUICK_CHECK_FAILED", "; ".join(str(row[0]) for row in quick)))
    if connection.execute("PRAGMA foreign_key_check").fetchall():
        findings.append(Finding("FOREIGN_KEY_VIOLATION", "Some rows refer to rows that do not exist."))
    return findings


def full_integrity_check(connection: sqlite3.Connection) -> list[str]:
    """PRAGMA integrity_check: slower than quick_check, run before reports and in tests (A5)."""
    return [row[0] for row in connection.execute("PRAGMA integrity_check").fetchall()]


def _check_identity(connection: sqlite3.Connection, path: Path) -> None:
    """Refuse a file that is not an AstraGrid Brain database of this schema version."""
    application_id = connection.execute("PRAGMA application_id").fetchone()[0]
    if application_id != schema.APPLICATION_ID:
        raise DatabaseRefusedError(
            f"{path} is not an AstraGrid Brain database (application_id {application_id})."
        )
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in (1, schema.SCHEMA_VERSION):
        raise DatabaseRefusedError(
            f"{path} has schema version {version}; this code supports only version "
            f"1 or {schema.SCHEMA_VERSION}. It will not guess."
        )


def _migrate_v1_to_v2(connection: sqlite3.Connection) -> None:
    """Add only Brain-owned telemetry storage after the exact v1 schema passed checks."""
    with transaction(connection):
        connection.execute(schema.TABLES["drone_status"])
        connection.execute(schema.INDEXES["drone_status_job"])
        for name, statement in schema.TRIGGERS.items():
            if name.startswith("d_"):
                connection.execute(statement)
        connection.execute(f"PRAGMA user_version = {schema.SCHEMA_VERSION}")


def open_database(path: str | Path, *, busy_timeout_ms: int) -> StoreHandle:
    """Open (creating if absent) and check a Brain database.

    * SQLite cannot run the schema           -> SQLiteEnvironmentError, nothing touched.
    * Wrong application_id or schema version -> DatabaseRefusedError.
    * Schema altered, quick_check or foreign-key problems -> opened READ-ONLY,
      with `findings` saying why.
    * Otherwise -> a writable handle with no findings.
    """
    check_sqlite_environment()
    path = Path(path)
    if not path.exists():
        create_database(path, busy_timeout_ms=busy_timeout_ms)

    connection = connect(path, busy_timeout_ms=busy_timeout_ms)
    try:
        _check_identity(connection, path)
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        findings = check_schema(connection, version=version)
        if version == 1 and not findings:
            _migrate_v1_to_v2(connection)
            findings = check_schema(connection, version=schema.SCHEMA_VERSION)
    except BaseException:
        connection.close()
        raise

    if not findings:
        return StoreHandle(path, connection, writable=True, findings=())

    connection.close()
    read_only = connect(path, busy_timeout_ms=busy_timeout_ms, read_only=True)
    return StoreHandle(path, read_only, writable=False, findings=tuple(findings))
