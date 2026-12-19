"""Stage 2 acceptance tests: ledger.load_stretches (F8c Rev 6, errata A1-A10, change log 2026-12-12).

Groups:
  A. Successful load
  B. Route-settings refusals
  C. Stretch refusals (F8b checks reach the caller unchanged)
  D. P6 cross-check, including the three tolerances and S2-1 / S2-2
  E. Time (P12) and drone config (P4, B2, B3) refusals
  F. Atomicity: all or nothing
  G. Handle and locking
  H. Code guards for ledger.py
Every refusal test also proves the database is unchanged.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import random
import sqlite3
from datetime import datetime
from fractions import Fraction
from pathlib import Path

import pytest

from app.brain import ledger, store
from app.brain.contracts import Stretch, validate_stretch_records
from app.brain.errors import BrainError, ContractError, StretchSetError
from app.brain.states import StretchState
from app.brain.storage_errors import DatabaseRuleError, StorageError
from app.brain.tests.fake_data import build_stretch_records
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, CONFIG_BYTES, count, logical_snapshot

NOW = "2026-12-12T10:15:30.250Z"
ROUTE = {
    "route_id": "R-001",
    "route_name": "Mumbai test line",
    "start_chainage_km": 12.5,
    "total_length_m": 12_000.0,
    "stretch_length_m": 500.0,
    "width_m": 40.0,
}


def route(**overrides):
    values = dict(ROUTE)
    values.update(overrides)
    return values


def stretch_record(stretch_id, start, end, width=40.0):
    return {
        "stretch_id": stretch_id,
        "start_chainage_m": start,
        "end_chainage_m": end,
        "centreline_points": [[19.0760, 72.8777], [19.0765, 72.8777]],
        "width_m": width,
        "state": "planned",
        "drone_id": None,
        "trip": None,
    }


@pytest.fixture
def handle(tmp_path):
    opened = store.open_database(tmp_path / "brain.db", busy_timeout_ms=BUSY_TIMEOUT_MS)
    yield opened
    opened.close()


DEFAULT = object()


def load(handle, *, route_values=DEFAULT, records=DEFAULT, name="drones.json", data=CONFIG_BYTES, now=NOW):
    return ledger.load_stretches(
        handle,
        route=ROUTE if route_values is DEFAULT else route_values,
        stretch_records=build_stretch_records() if records is DEFAULT else records,
        drone_config_name=name,
        drone_config_bytes=data,
        now_utc=now,
    )


def refused(handle, error_type, **kwargs):
    """Call load_stretches, expect error_type, and prove nothing changed."""
    before = logical_snapshot(handle.connection)
    with pytest.raises(error_type) as caught:
        load(handle, **kwargs)
    assert logical_snapshot(handle.connection) == before
    assert handle.connection.in_transaction is False
    return caught.value


# --- A. Successful load ----------------------------------------------------------------


def test_load_returns_the_new_job_and_its_stretches(handle, stretch_records):
    job = load(handle)
    assert job.job_id == 1
    assert job.route == ledger.RouteSettings("R-001", "Mumbai test line", 12.5, 12_000.0, 500.0, 40.0)
    assert job.stretches == validate_stretch_records(stretch_records)
    assert all(s.state is StretchState.PLANNED and s.drone_id is None and s.trip is None for s in job.stretches)


def test_job_row_is_stored_exactly(handle):
    load(handle)
    row = handle.connection.execute(
        "SELECT job_id, route_id, route_name, start_chainage_km, total_length_m, stretch_length_m, width_m, "
        "drone_config_name, drone_config_bytes, drone_config_sha256, drone_config_size, created_utc FROM jobs"
    ).fetchall()
    assert row == [(1, "R-001", "Mumbai test line", 12.5, 12_000.0, 500.0, 40.0, "drones.json", CONFIG_BYTES,
                    hashlib.sha256(CONFIG_BYTES).hexdigest(), len(CONFIG_BYTES), NOW)]


@pytest.mark.parametrize(
    "data",
    [CONFIG_BYTES, b"\xff\xfe\x00not utf-8\r\n", b"\n", bytes(range(256))],
    ids=["json_with_crlf", "not_utf8", "single_newline", "all_byte_values"],
)
def test_drone_config_is_stored_byte_for_byte_and_not_read(handle, data):
    load(handle, data=data)
    stored, sha, size = handle.connection.execute(
        "SELECT drone_config_bytes, drone_config_sha256, drone_config_size FROM jobs"
    ).fetchone()
    assert stored == data and sha == hashlib.sha256(data).hexdigest() and size == len(data)


def test_events_are_created_by_the_database_in_order(handle):
    load(handle)
    events = handle.connection.execute(
        "SELECT seq, kind, stretch_id, to_state, time_utc FROM events WHERE job_id = 1 ORDER BY seq"
    ).fetchall()
    assert len(events) == 25
    assert events[0] == (1, "job_created", None, None, NOW)
    assert [e[0] for e in events] == list(range(1, 26))
    assert [e[1] for e in events[1:]] == ["stretch_loaded"] * 24
    assert [e[2] for e in events[1:]] == list(range(1, 25))
    assert {(e[3], e[4]) for e in events[1:]} == {("planned", NOW)}


def test_each_stretch_event_carries_the_record_as_received(handle, stretch_records):
    load(handle)
    rows = handle.connection.execute(
        "SELECT e.data_json, s.input_record_json FROM events e JOIN stretches s "
        "ON s.job_id = e.job_id AND s.stretch_id = e.stretch_id ORDER BY e.seq"
    ).fetchall()
    assert len(rows) == 24
    for (event_json, stored_json), record in zip(rows, stretch_records):
        assert event_json == stored_json
        assert json.loads(stored_json) == record
        assert list(json.loads(stored_json)) == list(record)  # original field order (B4)


def test_record_values_are_stored_as_received_not_converted(handle):
    records = [stretch_record(1, 0, 500), stretch_record(2, 500, 1000)]  # whole numbers, not floats
    load(handle, route_values=route(total_length_m=1000.0), records=records)
    stored = [json.loads(r[0]) for r in handle.connection.execute(
        "SELECT input_record_json FROM stretches ORDER BY stretch_id")]
    assert stored == records
    assert isinstance(stored[0]["start_chainage_m"], int)


def test_ledger_rows_are_planned_with_no_drone_or_trip(handle):
    load(handle)
    rows = handle.connection.execute(
        "SELECT l.stretch_id, l.state, l.drone_id, l.trip, l.updated_utc, e.stretch_id "
        "FROM ledger_state l JOIN events e ON e.job_id = l.job_id AND e.seq = l.last_seq ORDER BY l.stretch_id"
    ).fetchall()
    assert len(rows) == 24
    assert all(r[1:5] == ("planned", None, None, NOW) and r[5] == r[0] for r in rows)


def test_stretch_rows_hold_geometry_and_load_time(handle, stretch_records):
    load(handle)
    rows = handle.connection.execute(
        "SELECT stretch_id, start_chainage_m, end_chainage_m, centreline_points, width_m, loaded_utc "
        "FROM stretches ORDER BY stretch_id").fetchall()
    for row, record in zip(rows, stretch_records):
        assert row[0] == record["stretch_id"]
        assert row[1:3] == (record["start_chainage_m"], record["end_chainage_m"])
        assert json.loads(row[3]) == record["centreline_points"]
        assert row[4:] == (record["width_m"], NOW)


def test_shuffled_input_is_stored_in_chainage_order(handle, stretch_records):
    shuffled = list(stretch_records)
    random.Random(7).shuffle(shuffled)
    job = load(handle, records=shuffled)
    assert [s.stretch_id for s in job.stretches] == list(range(1, 25))
    order = [r[0] for r in handle.connection.execute(
        "SELECT stretch_id FROM events WHERE job_id = 1 AND seq >= 2 ORDER BY seq")]
    assert order == list(range(1, 25))


def test_ids_need_not_follow_chainage_order(handle):
    records = [stretch_record(7, 0.0, 500.0), stretch_record(3, 500.0, 900.0)]
    job = load(handle, route_values=route(total_length_m=900.0), records=records)
    assert [s.stretch_id for s in job.stretches] == [7, 3]


def test_single_shorter_stretch_job(handle):
    job = load(handle, route_values=route(total_length_m=300.0), records=[stretch_record(1, 0.0, 300.0)])
    assert len(job.stretches) == 1
    assert count(handle.connection, "events") == 2


def test_tuple_of_records_is_accepted(handle, stretch_records):
    job = load(handle, records=tuple(stretch_records))
    assert len(job.stretches) == 24


def test_same_route_twice_creates_two_independent_jobs(handle):
    first = load(handle)
    snapshot_job_1 = handle.connection.execute("SELECT * FROM events WHERE job_id = 1 ORDER BY seq").fetchall()
    second = load(handle, now="2026-12-12T11:00:00.000Z")
    assert (first.job_id, second.job_id) == (1, 2)
    assert handle.connection.execute("SELECT * FROM events WHERE job_id = 1 ORDER BY seq").fetchall() == snapshot_job_1
    assert handle.connection.execute("SELECT min(seq), max(seq) FROM events WHERE job_id = 2").fetchone() == (1, 25)
    assert count(handle.connection, "ledger_state") == 48


def test_text_is_kept_exactly_as_given(handle):
    load(handle, route_values=route(route_id="  R-001 ", route_name="Line ३"), name=" drones v2.json ")
    assert handle.connection.execute("SELECT route_id, route_name, drone_config_name FROM jobs").fetchone() == (
        "  R-001 ", "Line ३", " drones v2.json ")


def test_whole_numbers_in_route_settings_are_accepted(handle):
    job = load(handle, route_values=route(start_chainage_km=0, total_length_m=12000, stretch_length_m=500, width_m=40))
    assert job.route.total_length_m == 12000.0
    assert handle.connection.execute("SELECT start_chainage_km FROM jobs").fetchone() == (0.0,)


def test_database_opens_clean_after_a_load(handle):
    load(handle)
    path = handle.path
    handle.close()
    reopened = store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    try:
        assert reopened.writable and reopened.findings == ()
        assert store.full_integrity_check(reopened.connection) == ["ok"]
    finally:
        reopened.close()


# --- B. Route-settings refusals --------------------------------------------------------

NUMBER_FIELDS = ["start_chainage_km", "total_length_m", "stretch_length_m", "width_m"]
TEXT_FIELDS = ["route_id", "route_name"]

BAD_ROUTE_VALUES = (
    [(f, "500") for f in NUMBER_FIELDS] + [(f, True) for f in NUMBER_FIELDS] + [(f, None) for f in NUMBER_FIELDS]
    + [(f, float("nan")) for f in NUMBER_FIELDS] + [(f, float("inf")) for f in NUMBER_FIELDS]
    + [(f, 10 ** 400) for f in NUMBER_FIELDS]
    + [("start_chainage_km", -0.001), ("total_length_m", 0.0), ("stretch_length_m", 0.0), ("width_m", 0.0),
       ("width_m", -40.0)]
    + [(f, "") for f in TEXT_FIELDS] + [(f, "   ") for f in TEXT_FIELDS] + [(f, "\t\n") for f in TEXT_FIELDS]
    + [(f, 5) for f in TEXT_FIELDS] + [(f, None) for f in TEXT_FIELDS] + [(f, b"R-001") for f in TEXT_FIELDS]
)


@pytest.mark.parametrize(("field", "value"), BAD_ROUTE_VALUES, ids=lambda v: repr(v)[:20])
def test_bad_route_value_is_refused(handle, field, value):
    error = refused(handle, ContractError, route_values=route(**{field: value}))
    assert error.record == "route settings" and error.field == field


@pytest.mark.parametrize("field", ledger.ROUTE_FIELDS)
def test_missing_route_field_is_refused(handle, field):
    values = route()
    del values[field]
    error = refused(handle, ContractError, route_values=values)
    assert field in error.problem


def test_unknown_route_field_is_refused(handle):
    error = refused(handle, ContractError, route_values=route(route_length_m=12_000.0))
    assert "route_length_m" in error.problem


@pytest.mark.parametrize("value", [None, [], "R-001", 5], ids=["none", "list", "text", "number"])
def test_route_must_be_an_object(handle, value):
    refused(handle, ContractError, route_values=value)


def test_route_settings_fields_match_the_jobs_table():
    assert ledger.ROUTE_FIELDS == (
        "route_id", "route_name", "start_chainage_km", "total_length_m", "stretch_length_m", "width_m")


# --- C. Stretch refusals ---------------------------------------------------------------


def test_bad_stretch_record_reaches_the_caller_unchanged(handle, stretch_records):
    del stretch_records[3]["width_m"]
    error = refused(handle, ContractError, records=stretch_records)
    assert error.record.startswith("stretch record #3")


def test_stretch_that_is_not_new_is_refused(handle, stretch_records):
    stretch_records[0]["state"] = "assigned"
    error = refused(handle, ContractError, records=stretch_records)
    assert error.field == "state"


@pytest.mark.parametrize("problem", ["duplicate_id", "gap", "overlap", "not_from_zero", "empty", "not_a_list"])
def test_bad_stretch_set_is_refused(handle, stretch_records, problem):
    records = copy.deepcopy(stretch_records)
    if problem == "duplicate_id":
        records[1]["stretch_id"] = 1
    elif problem == "gap":
        records[1]["start_chainage_m"] = 501.0
    elif problem == "overlap":
        records[1]["start_chainage_m"] = 499.0
    elif problem == "not_from_zero":
        records[0]["start_chainage_m"] = 1.0
    elif problem == "empty":
        records = []
    else:
        records = {"stretches": records}
    refused(handle, StretchSetError, records=records)


# --- D. P6 cross-check -----------------------------------------------------------------


def test_tolerance_is_exactly_one_millionth_of_a_metre():
    assert ledger.LENGTH_TOLERANCE_M == Fraction(1, 1_000_000)


@pytest.mark.parametrize("boundary", [500.0000005, 499.9999995], ids=["long_by_half", "short_by_half"])
def test_full_stretch_within_tolerance_is_accepted_and_not_rounded(handle, boundary):
    records = [stretch_record(1, 0.0, boundary), stretch_record(2, boundary, 1000.0)]
    load(handle, route_values=route(total_length_m=1000.0), records=records)
    assert handle.connection.execute(
        "SELECT end_chainage_m FROM stretches WHERE stretch_id = 1").fetchone() == (boundary,)


@pytest.mark.parametrize("boundary", [500.000002, 499.999998, 500.1, 400.0], ids=["long_2um", "short_2um", "long_10cm", "short"])
def test_full_stretch_outside_tolerance_is_refused(handle, boundary):
    records = [stretch_record(1, 0.0, boundary), stretch_record(2, boundary, 1000.0)]
    error = refused(handle, StretchSetError, route_values=route(total_length_m=1000.0), records=records)
    assert "stretch_id 1" in str(error) and "0.000001" in str(error)


@pytest.mark.parametrize("length", [200.0, 499.9995, 500.0, 500.0000005], ids=["shorter", "half_mm_short", "exact", "within_tolerance_over"])
def test_last_stretch_shorter_or_within_tolerance_is_accepted(handle, length):
    end = 500.0 + length
    records = [stretch_record(1, 0.0, 500.0), stretch_record(2, 500.0, end)]
    job = load(handle, route_values=route(total_length_m=end), records=records)
    assert job.stretches[-1].end_chainage_m == end


@pytest.mark.parametrize("end", [1000.000002, 1000.5, 1500.0], ids=["over_by_2um", "over_by_half_m", "over_by_500m"])
def test_last_stretch_longer_than_tolerance_is_refused(handle, end):
    records = [stretch_record(1, 0.0, 500.0), stretch_record(2, 500.0, end)]
    error = refused(handle, StretchSetError, route_values=route(total_length_m=end), records=records)
    assert "last stretch" in str(error)


def test_last_stretch_of_zero_length_is_refused_by_the_check():
    settings = ledger.parse_route_settings(route(total_length_m=500.0))
    stretches = (Stretch(1, 0.0, 500.0, ((0.0, 0.0), (0.1, 0.0)), 40.0, StretchState.PLANNED, None, None),
                 Stretch(2, 500.0, 500.0, ((0.0, 0.0), (0.1, 0.0)), 40.0, StretchState.PLANNED, None, None))
    with pytest.raises(StretchSetError, match="last stretch"):
        ledger.check_route_against_stretches(settings, stretches)


@pytest.mark.parametrize("total", [12_000.000001, 11_999.999999, 12_000.5, 12_500.0], ids=["over_1um", "under_1um", "over_half_m", "over_500m"])
def test_route_end_must_equal_total_length_exactly(handle, total):
    error = refused(handle, StretchSetError, route_values=route(total_length_m=total))
    assert "total_length_m" in str(error)


@pytest.mark.parametrize("width", [40.0000001, 39.9999999, 40.5], ids=["over_tiny", "under_tiny", "over_half_m"])
def test_stretch_width_must_equal_route_width_exactly(handle, stretch_records, width):
    stretch_records[5]["width_m"] = width
    error = refused(handle, StretchSetError, records=stretch_records)
    assert "stretch_id 6" in str(error) and "width_m" in str(error)


def test_route_width_must_match_all_stretches(handle):
    error = refused(handle, StretchSetError, route_values=route(width_m=30.0))
    assert "width_m" in str(error)


def test_length_comparison_uses_exact_fractions():
    """S2-2: lengths are compared as exact fractions of the submitted values, never rounded."""
    start, end = 500.0, 1000.0000004  # neither value is exact in binary floating point
    assert abs(Fraction(end) - Fraction(start) - 500) <= ledger.LENGTH_TOLERANCE_M
    settings = ledger.parse_route_settings(route(total_length_m=1500.0))
    points = ((0.0, 0.0), (0.1, 0.0))
    stretches = (Stretch(1, 0.0, start, points, 40.0, StretchState.PLANNED, None, None),
                 Stretch(2, start, end, points, 40.0, StretchState.PLANNED, None, None),
                 Stretch(3, end, 1500.0, points, 40.0, StretchState.PLANNED, None, None))
    ledger.check_route_against_stretches(settings, stretches)  # full stretch 2 within tolerance: accepted
    too_long = (stretches[0], Stretch(2, start, 1000.0000011, points, 40.0, StretchState.PLANNED, None, None),
                Stretch(3, 1000.0000011, 1500.0, points, 40.0, StretchState.PLANNED, None, None))
    with pytest.raises(StretchSetError, match="stretch_id 2"):
        ledger.check_route_against_stretches(settings, too_long)


# --- E. Time (P12) and drone config refusals ------------------------------------------

BAD_TIMES = [
    "2026-12-12T10:15:30Z", "2026-12-12T10:15:30.25Z", "2026-12-12T10:15:30.2500Z",
    "2026-12-12T10:15:30.250+05:30", "2026-12-12T10:15:30.250", "2026-12-12 10:15:30.250Z",
    "2026-12-12t10:15:30.250z", "2026-12-12T10:15:30.250Z\n", " 2026-12-12T10:15:30.250Z",
    "2026-02-30T10:00:00.000Z", "2026-12-12T24:00:00.000Z", "2026-12-12T10:60:00.000Z",
    "2026-12-12T10:15:60.000Z", "2026-13-01T10:00:00.000Z", "2026-12-12T10:15:30.250Ｚ", "", "   ",
]


@pytest.mark.parametrize("value", BAD_TIMES)
def test_bad_time_is_refused_not_converted(handle, value):
    error = refused(handle, ContractError, now=value)
    assert (error.record, error.field) == ("load request", "now_utc")


@pytest.mark.parametrize("value", [None, 1_765_534_530, datetime(2026, 12, 12, 10, 15, 30)], ids=["none", "number", "datetime"])
def test_time_must_be_text(handle, value):
    refused(handle, ContractError, now=value)


@pytest.mark.parametrize("value", ["2028-02-29T23:59:59.999Z", "2026-01-01T00:00:00.000Z"], ids=["leap_day", "new_year"])
def test_valid_edge_times_are_accepted(handle, value):
    load(handle, now=value)
    assert handle.connection.execute("SELECT created_utc FROM jobs").fetchone() == (value,)


@pytest.mark.parametrize(
    "data",
    [b"", "{\"drones\": []}", bytearray(b"{}"), memoryview(b"{}"), None, [1, 2]],
    ids=["empty", "text", "bytearray", "memoryview", "none", "list"],
)
def test_bad_drone_config_content_is_refused(handle, data):
    error = refused(handle, ContractError, data=data)
    assert error.field == "drone_config_bytes"


@pytest.mark.parametrize("name", ["", "   ", None, 5, b"drones.json"], ids=["empty", "blank", "none", "number", "bytes"])
def test_bad_drone_config_name_is_refused(handle, name):
    error = refused(handle, ContractError, name=name)
    assert error.field == "drone_config_name"


# --- F. Atomicity ---------------------------------------------------------------------


class FailingConnection:
    """Passes everything to a real connection, but fails on the n-th stretch insert."""

    def __init__(self, connection, fail_on):
        self._connection = connection
        self._fail_on = fail_on
        self.stretch_inserts = 0

    def execute(self, sql, *args):
        if sql.startswith("INSERT INTO stretches"):
            self.stretch_inserts += 1
            if self.stretch_inserts == self._fail_on:
                raise RuntimeError("simulated failure part-way through the load")
        return self._connection.execute(sql, *args)


@pytest.mark.parametrize("fail_on", [1, 2, 24], ids=["first", "second", "last"])
def test_failure_part_way_saves_nothing(handle, fail_on):
    before = logical_snapshot(handle.connection)
    proxy = FailingConnection(handle.connection, fail_on)
    broken = store.StoreHandle(handle.path, proxy, True, ())
    with pytest.raises(RuntimeError, match="simulated"):
        load(broken)
    assert proxy.stretch_inserts == fail_on
    assert logical_snapshot(handle.connection) == before
    assert handle.connection.in_transaction is False
    job = load(handle)  # the next load is unaffected
    assert job.job_id == 1
    assert handle.connection.execute("SELECT min(seq), max(seq) FROM events").fetchone() == (1, 25)


def test_database_rule_refusal_is_reported_with_its_code_and_saves_nothing(handle, monkeypatch, stretch_records):
    """Bypass the Python checks to prove the schema still refuses a duplicate stretch_id (A3)."""
    stretches = validate_stretch_records(stretch_records)
    duplicate = (stretches[0], Stretch(1, *[getattr(stretches[1], f) for f in
                 ("start_chainage_m", "end_chainage_m", "centreline_points", "width_m", "state", "drone_id", "trip")]))
    monkeypatch.setattr(ledger, "validate_stretch_records", lambda records: duplicate)
    monkeypatch.setattr(ledger, "check_route_against_stretches", lambda route, stretches: None)
    error = refused(handle, DatabaseRuleError, records=stretch_records[:2])
    assert error.code == "DUPLICATE_KEY"
    assert count(handle.connection, "jobs") == 0


def test_failed_read_back_check_saves_nothing(handle, monkeypatch):
    def failing_check(connection, job_id, stretches, time_utc):
        raise StorageError("simulated read-back mismatch")

    monkeypatch.setattr(ledger, "_check_stored_job", failing_check)
    refused(handle, StorageError)
    assert count(handle.connection, "jobs") == 0


def test_read_back_check_detects_a_mismatch(handle):
    job = load(handle)
    with pytest.raises(StorageError, match="read-back"):
        ledger._check_stored_job(handle.connection, job.job_id, job.stretches[:-1], NOW)
    with pytest.raises(StorageError, match="read-back"):
        ledger._check_stored_job(handle.connection, job.job_id, job.stretches, "2026-12-12T10:15:30.251Z")


# --- G. Handle and locking ------------------------------------------------------------


def test_read_only_handle_is_refused_before_any_check(tmp_path):
    path = tmp_path / "altered.db"
    store.create_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    raw = sqlite3.connect(path)
    raw.execute("DROP TRIGGER e5_once")
    raw.commit()
    raw.close()
    read_only = store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    try:
        assert not read_only.writable
        with pytest.raises(ledger.DatabaseReadOnlyError):
            ledger.load_stretches(read_only, route=None, stretch_records=None, drone_config_name=None,
                                  drone_config_bytes=None, now_utc=None)
        assert count(read_only.connection, "jobs") == 0
    finally:
        read_only.close()


def test_locked_database_gives_a_translated_error_and_saves_nothing(tmp_path):
    path = tmp_path / "locked.db"
    writer = store.open_database(path, busy_timeout_ms=50)
    other = sqlite3.connect(path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageError) as caught:
            load(writer)
        assert not isinstance(caught.value, DatabaseRuleError)
        assert "locked" in str(caught.value)
        other.execute("ROLLBACK")
        assert count(writer.connection, "jobs") == 0
        assert load(writer).job_id == 1
    finally:
        other.close()
        writer.close()


def test_all_errors_are_brain_errors():
    for error_type in (ledger.DatabaseReadOnlyError, ContractError, StretchSetError, DatabaseRuleError, StorageError):
        assert issubclass(error_type, BrainError)


# --- H. Code guards for ledger.py -----------------------------------------------------

LEDGER_SOURCE = Path(ledger.__file__).read_text(encoding="utf-8")


def test_ledger_writes_only_jobs_stretches_and_events():
    # Stage 3 (2026-12-12): widened from "jobs and stretches" to add the one
    # events insert made by change_state. Still refuses any update or delete.
    tree = ast.parse(LEDGER_SOURCE)
    texts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    writes = [t for t in texts if any(w in t.upper() for w in ("INSERT INTO", "UPDATE ", "DELETE FROM"))]
    assert writes and all(
        t.startswith(("INSERT INTO jobs", "INSERT INTO stretches", "INSERT INTO events")) for t in writes)


def test_ledger_has_no_later_stage_functions():
    # Stage 3 (2026-12-12): change_state, get_ledger and get_events now belong
    # here; Stage 4 to 6 functions are still refused.
    names = {n.name for n in ast.walk(ast.parse(LEDGER_SOURCE)) if isinstance(n, ast.FunctionDef)}
    assert not names & {"replay", "reconcile", "approve_mission", "import_evidence", "link_window", "link_evidence"}