"""Helpers for the Stage 4 replay tests (new file; storage_helpers.py is unchanged).

Planted history: a bad history can only be written with the triggers removed.
`triggers_removed` drops every trigger on a copy, lets the test write raw rows,
and then recreates each trigger from its own stored SQL, so the schema check
still passes and the corruption is visible only to replay.
"""

from __future__ import annotations

import contextlib
import getpass
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Callable, Iterator, Optional

from app.brain import ledger, store
from app.brain.tests.fake_data import build_stretch_records
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, CONFIG_BYTES

T0 = "2026-12-12T09:00:00.000Z"
T1 = "2026-12-12T10:00:00.000Z"
T2 = "2026-12-12T11:00:00.000Z"
ROUTE = {"route_id": "R-001", "route_name": "Test line", "start_chainage_km": 0.0,
         "total_length_m": 12_000.0, "stretch_length_m": 500.0, "width_m": 40.0}
LOADED_LAST_SEQ = 25  # job_created + 24 stretch_loaded


def new_job_db(path: Path, jobs: int = 1) -> Path:
    """A database with `jobs` loaded jobs (24 stretches each), all connections closed."""
    handle = store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    try:
        for _ in range(jobs):
            ledger.load_stretches(handle, route=ROUTE, stretch_records=build_stretch_records(),
                                  drone_config_name="drones.json", drone_config_bytes=CONFIG_BYTES, now_utc=T0)
    finally:
        handle.close()
    return path


def writer(path: Path) -> sqlite3.Connection:
    """A writable connection with the Brain's settings (all triggers apply)."""
    return store.connect(path, busy_timeout_ms=BUSY_TIMEOUT_MS)


def add_mission(conn: sqlite3.Connection, drone: int, job: int = 1, approved_utc: str = T0) -> int:
    """Approve a mission by raw SQL. With triggers present, M1 and M4 add its trip and approval event."""
    trip = conn.execute("SELECT coalesce(max(trip), 0) + 1 FROM missions WHERE job_id = ? AND drone_id = ?",
                        (job, drone)).fetchone()[0]
    return conn.execute("INSERT INTO missions (job_id, drone_id, trip, approved_utc, request_json) "
                        "VALUES (?, ?, ?, ?, '{}')", (job, drone, trip, approved_utc)).lastrowid


def mission_trip(conn: sqlite3.Connection, mission: int) -> int:
    return conn.execute("SELECT trip FROM missions WHERE mission_id = ?", (mission,)).fetchone()[0]


def last_seq(conn: sqlite3.Connection, job: int = 1) -> int:
    return conn.execute("SELECT coalesce(max(seq), 0) FROM events WHERE job_id = ?", (job,)).fetchone()[0]


def raw_event(conn: sqlite3.Connection, *, kind: str, job: int = 1, seq: Optional[int] = None,
              time_utc: str = T1, reason: str = "test", **columns: object) -> int:
    """Insert one event row by raw SQL. seq defaults to the next number."""
    values = {"job_id": job, "seq": seq if seq is not None else last_seq(conn, job) + 1,
              "time_utc": time_utc, "kind": kind, "reason": reason, **columns}
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO events ({names}) VALUES ({marks})", tuple(values.values()))
    return values["seq"]


def raw_change(conn: sqlite3.Connection, stretch: int, frm: str, to: str, drone: int, trip: int,
               mission: Optional[int] = None, job: int = 1, time_utc: str = T1, seq: Optional[int] = None) -> int:
    return raw_event(conn, kind="state_change", job=job, seq=seq, time_utc=time_utc, stretch_id=stretch,
                     drone_id=drone, from_state=frm, to_state=to, trip=trip, mission_id=mission)


def input_record(conn: sqlite3.Connection, stretch: int, job: int = 1) -> str:
    return conn.execute("SELECT input_record_json FROM stretches WHERE job_id = ? AND stretch_id = ?",
                        (job, stretch)).fetchone()[0]


def insert_stretch_row(conn: sqlite3.Connection, stretch: int, start: float, *, job: int = 1,
                       record: Optional[dict] = None, input_json: Optional[str] = None) -> str:
    """A stretches row by raw SQL (with S4 removed, no event or ledger row follows). Returns its record JSON."""
    record = record or {"stretch_id": stretch, "start_chainage_m": start, "end_chainage_m": start + 500.0,
                        "centreline_points": [[19.0, 72.0], [19.1, 72.0]], "width_m": 40.0,
                        "state": "planned", "drone_id": None, "trip": None}
    text = input_json if input_json is not None else json.dumps(record)
    conn.execute(
        "INSERT INTO stretches (job_id, stretch_id, start_chainage_m, end_chainage_m, centreline_points, width_m, "
        "input_record_json, loaded_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (job, stretch, start, start + 500.0, json.dumps(record["centreline_points"]), 40.0, text, T0))
    return text


@contextlib.contextmanager
def triggers_removed(path: Path, *, foreign_keys: bool = True, restore: bool = True) -> Iterator[sqlite3.Connection]:
    """TEST COPY ONLY. Drop every trigger, yield a raw connection, then recreate them from their stored SQL."""
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.execute(f"PRAGMA foreign_keys = {'ON' if foreign_keys else 'OFF'}")
    saved = conn.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'trigger'").fetchall()
    try:
        for name, _ in saved:
            conn.execute(f"DROP TRIGGER {name}")
        yield conn
        if restore:
            for _, sql in saved:
                conn.execute(sql)
    finally:
        conn.close()


def corrupt_db(path: Path, jobs: int = 1) -> Path:
    """Loaded job(s), stretch 1 assigned (drone 3), then a planted STATE_MISMATCH on stretch 1 in job 1.
    Triggers are restored, so the schema check passes; only replay sees the corruption."""
    new_job_db(path, jobs)
    conn = writer(path)
    try:
        mission = add_mission(conn, 3)
        raw_change(conn, 1, "planned", "assigned", 3, 1, mission)
    finally:
        conn.close()
    with triggers_removed(path) as raw:
        raw_change(raw, 1, "in_progress", "not_sure", 3, 1)
    return path


def wal_files(path: Path) -> dict[str, bool]:
    return {suffix: Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm")}


class ConnectionProxy:
    """Wraps a connection used by event_log. `before(proxy, sql)` runs before each statement is forwarded."""

    def __init__(self, connection: sqlite3.Connection, before: Optional[Callable] = None,
                 fail_on: Optional[str] = None, on_close: Optional[Callable] = None) -> None:
        self._connection = connection
        self.before = before
        self.fail_on = fail_on
        self.on_close = on_close
        self.statements: list[str] = []
        self.closed = False

    def execute(self, sql: str, *args: object):
        if self.before is not None:
            self.before(self, sql)
        self.statements.append(sql)
        if self.fail_on is not None and sql.startswith(self.fail_on):
            raise sqlite3.OperationalError(f"simulated failure of {sql}")
        return self._connection.execute(sql, *args)

    @property
    def in_transaction(self) -> bool:
        return self._connection.in_transaction

    def close(self) -> None:
        if self.on_close is not None and not self.closed:
            self.on_close(self)
        self.closed = True
        self._connection.close()

    def __getattr__(self, name: str):
        return getattr(self._connection, name)


def can_take_write_lock(path: Path) -> bool:
    """True if another connection can take the write lock at once (timeout 0)."""
    other = sqlite3.connect(str(path), isolation_level=None, timeout=0)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        other.close()


# --- A non-writable data folder, safely (R15) -----------------------------------------------


@contextlib.contextmanager
def non_writable_folder(folder: Path, tmp_root: Path) -> Iterator[bool]:
    """Make `folder` non-writable for the current user; always restore it.

    Refuses any folder outside tmp_root (pytest's tmp_path), so the real
    project or data folder can never be touched. Yields True if the
    condition was actually reached (a probe file could not be created).
    """
    folder = folder.resolve()
    tmp_root = tmp_root.resolve()
    if tmp_root not in folder.parents:
        raise ValueError(f"Refusing to change permissions outside the test folder: {folder}")
    user = getpass.getuser()
    if os.name == "nt":
        apply = ["icacls", str(folder), "/deny", f"{user}:(WD,AD)"]
        undo = ["icacls", str(folder), "/remove:d", user]
    else:
        apply = undo = None
    try:
        if apply:
            subprocess.run(apply, check=True, capture_output=True)
        else:
            os.chmod(folder, 0o555)
        yield not _can_create(folder)
    finally:
        if undo:
            subprocess.run(undo, check=True, capture_output=True)
        else:
            os.chmod(folder, 0o755)
        if not _can_create(folder):
            raise AssertionError(f"Permissions on {folder} were not restored.")


def _can_create(folder: Path) -> bool:
    probe = folder / "probe.tmp"
    try:
        probe.write_bytes(b"x")
    except OSError:
        return False
    probe.unlink()
    return True
