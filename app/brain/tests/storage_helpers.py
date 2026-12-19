"""Helpers for the F8c storage tests.

A new module, so the approved F8a/F8b support files (conftest.py,
fake_data.py) stay unchanged. Nothing here is used by Brain code.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

BUSY_TIMEOUT_MS = 2000  # test value; real value will come from settings (F15)

JOB_TIME = "2026-12-11T06:00:00.000Z"  # P12 recommended format (provisional)
CONFIG_BYTES = b'{\r\n  "suspect_after_s": 3,\r\n  "lost_after_s": 10\r\n}\r\n'


def job_values(**overrides: object) -> dict[str, object]:
    """A valid jobs row. Override any column to make an invalid one."""
    values: dict[str, object] = {
        "route_id": "R-001",
        "route_name": "Test railway section",
        "start_chainage_km": 104.5,
        "total_length_m": 12000.0,
        "stretch_length_m": 500.0,
        "width_m": 40.0,
        "drone_config_name": "drone_config.json",
        "drone_config_bytes": CONFIG_BYTES,
        "drone_config_sha256": hashlib.sha256(CONFIG_BYTES).hexdigest(),
        "drone_config_size": len(CONFIG_BYTES),
        "created_utc": JOB_TIME,
    }
    values.update(overrides)
    return values


def insert_job(connection: sqlite3.Connection, verb: str = "INSERT", suffix: str = "", **overrides: object) -> int:
    """Insert a job with plain SQL. `verb`/`suffix` let tests try REPLACE, IGNORE, UPSERT."""
    values = job_values(**overrides)
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    cursor = connection.execute(f"{verb} INTO jobs ({columns}) VALUES ({marks}) {suffix}", tuple(values.values()))
    return cursor.lastrowid


def raw_connect(path: Path, *, recursive_triggers: bool) -> sqlite3.Connection:
    """A plain connection that bypasses store.py, for attacking the schema directly."""
    connection = sqlite3.connect(str(path), isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(f"PRAGMA recursive_triggers = {'ON' if recursive_triggers else 'OFF'}")
    return connection


def logical_snapshot(connection: sqlite3.Connection) -> str:
    """SHA-256 over the database's logical content (rev 5 fix 6), not its file bytes.

    Every table in name order, rows in rowid order, each value tagged with
    its type; plus the schema SQL, user_version and application_id.
    """
    digest = hashlib.sha256()
    for (sql,) in connection.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name"):
        digest.update(sql.encode())
    for pragma in ("user_version", "application_id"):
        digest.update(f"{pragma}={connection.execute(f'PRAGMA {pragma}').fetchone()[0]}".encode())
    tables = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )]
    for table in tables:
        digest.update(f"#{table}".encode())
        for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            for value in row:
                tag = type(value).__name__
                text = value.hex() if isinstance(value, bytes) else repr(value)
                digest.update(f"{tag}:{text}|".encode())
            digest.update(b"\n")
    return digest.hexdigest()


def fetch_row(connection: sqlite3.Connection, table: str, where: str, args: tuple = ()) -> tuple:
    return connection.execute(f"SELECT * FROM {table} WHERE {where}", args).fetchone()


def count(connection: sqlite3.Connection, table: str) -> int:
    return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# A7 interim insert triggers still present. Empty since stage 1c: every table
# and event kind is open with its full rules. Kept so populate_test_copy and the
# stage history stay readable.
INTERIM_INSERT_TRIGGERS: tuple[str, ...] = ()


def insert_stretch(connection: sqlite3.Connection, stretch_id: int = 1, start: float = 0.0,
                   job_id: int = 1, verb: str = "INSERT", suffix: str = "", loaded_utc: str = JOB_TIME,
                   width_m: float = 40.0) -> None:
    """Insert one stretch with plain SQL. S4 and E12 then add its event and planned row."""
    connection.execute(
        f"{verb} INTO stretches (job_id, stretch_id, start_chainage_m, end_chainage_m, centreline_points, "
        f"width_m, input_record_json, loaded_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?) {suffix}",
        (job_id, stretch_id, start, start + 500.0, "[[19.076, 72.8777], [19.0805, 72.8777]]",
         width_m, '{"stretch_id": %d}' % stretch_id, loaded_utc),
    )


def insert_mission(connection: sqlite3.Connection, drone_id: int = 1, trip: int = 1, job_id: int = 1,
                   mission_id: int | None = None, verb: str = "INSERT", suffix: str = "",
                   approved_utc: str = JOB_TIME) -> int:
    """Insert one mission with plain SQL. M4 then adds its mission_approved event."""
    columns, values = "job_id, drone_id, trip, approved_utc, request_json", [job_id, drone_id, trip, approved_utc, "{}"]
    if mission_id is not None:
        columns, values = "mission_id, " + columns, [mission_id, *values]
    marks = ", ".join("?" for _ in values)
    cursor = connection.execute(f"{verb} INTO missions ({columns}) VALUES ({marks}) {suffix}", values)
    return cursor.lastrowid


def populate_test_copy(path: Path) -> sqlite3.Connection:
    """Put one row in every table, dropping any A7 interim insert triggers first.

    Since stage 1c no interim triggers remain, so nothing is dropped and every
    row goes through the full rules: S4/E12 create the stretch's event and
    ledger row, M4 creates the approval event, V1-V3 and W1 check the evidence
    and window rows. Resulting events for job 1: seq 1 job_created,
    2 stretch_loaded, 3 mission_approved. (Before stage 1c this helper made a
    TEST COPY that failed the A5 schema check; seq_test_copy still does.)
    """
    connection = raw_connect(path, recursive_triggers=True)
    for name in INTERIM_INSERT_TRIGGERS:
        connection.execute(f"DROP TRIGGER IF EXISTS {name}")
    job_id = insert_job(connection)
    insert_stretch(connection, job_id=job_id)
    insert_mission(connection, job_id=job_id, mission_id=1)
    connection.execute(
        "INSERT INTO mission_windows VALUES (1, ?, 1, ?, ?, 'flight_log', ?)", (job_id, JOB_TIME, JOB_TIME, JOB_TIME)
    )
    raw = b'{"type": "position"}'
    connection.execute(
        "INSERT INTO evidence (evidence_id, job_id, type, drone_id, time_utc, lat, lon, imported_utc, "
        "validation_status, content_hash, raw_record, raw_form, raw_sha256) "
        "VALUES (1, ?, 'position', 1, ?, 19.076, 72.8777, ?, 'valid', ?, ?, 'received_bytes', ?)",
        (job_id, JOB_TIME, JOB_TIME, "b" * 64, raw, hashlib.sha256(raw).hexdigest()),
    )
    connection.execute(
        "INSERT INTO drone_status (status_id, job_id, drone_id, health, battery_percent, latitude, longitude, "
        "altitude_m, last_heartbeat_utc, last_gps_utc, received_utc) VALUES (1, ?, 1, 'fine', NULL, NULL, NULL, "
        "NULL, ?, NULL, ?)", (job_id, JOB_TIME, JOB_TIME),
    )
    return connection


def seq_test_copy(path: Path) -> sqlite3.Connection:
    """TEST COPY ONLY: populate_test_copy, plus E5's "approve once" rule dropped.

    The seq rules (E1, E2) need an event that a test can insert repeatedly
    with a chosen seq. With e5_once removed, mission 1's mission_approved
    event can be repeated; every seq, key and immutability trigger stays.
    """
    connection = populate_test_copy(path)
    connection.execute("DROP TRIGGER IF EXISTS e5_once")
    return connection


def insert_window(connection: sqlite3.Connection, window_id: int | None = None, drone_id: int = 1,
                  job_id: int = 1, verb: str = "INSERT", suffix: str = "", source: str = "flight_log") -> int:
    """Insert one closed mission window with plain SQL."""
    columns = "job_id, drone_id, started_utc, ended_utc, source, received_utc"
    values: list[object] = [job_id, drone_id, JOB_TIME, JOB_TIME, source, JOB_TIME]
    if window_id is not None:
        columns, values = "window_id, " + columns, [window_id, *values]
    marks = ", ".join("?" for _ in values)
    return connection.execute(f"{verb} INTO mission_windows ({columns}) VALUES ({marks}) {suffix}", values).lastrowid


def insert_evidence(connection: sqlite3.Connection, *, evidence_id: int | None = None, job_id: int = 1,
                    status: str = "valid", drone_id: int | None = 1, content_hash: str | None = "a" * 64,
                    duplicate_of: int | None = None, corrects: int | None = None,
                    raw: bytes = b'{"type": "position"}', raw_form: str = "received_bytes",
                    notes: str | None = None, type_: str | None = "position", time_utc: str | None = JOB_TIME,
                    lat: float | None = 19.076, lon: float | None = 72.8777, waypoint: int | None = None,
                    duration_s: float | None = None, verb: str = "INSERT", suffix: str = "") -> int:
    """Insert one evidence row with plain SQL. raw_sha256 is computed from `raw`."""
    values: dict[str, object] = {
        "job_id": job_id, "type": type_, "drone_id": drone_id, "time_utc": time_utc, "lat": lat, "lon": lon,
        "waypoint": waypoint, "duration_s": duration_s, "imported_utc": JOB_TIME,
        "validation_status": status, "validation_notes": notes, "content_hash": content_hash,
        "duplicate_of": duplicate_of, "corrects_evidence_id": corrects, "raw_record": raw,
        "raw_form": raw_form, "raw_sha256": hashlib.sha256(raw).hexdigest(),
    }
    if evidence_id is not None:
        values = {"evidence_id": evidence_id, **values}
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    return connection.execute(
        f"{verb} INTO evidence ({columns}) VALUES ({marks}) {suffix}", tuple(values.values())
    ).lastrowid
