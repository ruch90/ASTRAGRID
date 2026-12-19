"""Stage 6a: mission approval and reading (missions.py).

  A. Valid approvals, trip numbering, the approval event and read-back
  B. B2: the job's stored drone configuration, checked strictly
  C. Request refusals (request_json version 1) store nothing
  D. Read-only handles, rollback, locking, replay
  E. Lookups
  F. Code guards

Not tested here, because the rules are still open or belong elsewhere: units
and limits of alt_m and of speed_ms beyond > 0 (not agreed), P16's 1-255
range (approved, not implemented), sending the request to A, and any window
or evidence linking (P17, P18).
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import re
import sqlite3
from pathlib import Path

import pytest

from app.brain import event_log, ledger, store
from app.brain import missions as m
from app.brain.errors import ContractError
from app.brain.storage_errors import DatabaseRuleError, StorageError
from app.brain.tests.fake_data import build_stretch_records
from app.brain.tests.replay_helpers import ROUTE, T0, T1, T2
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, CONFIG_BYTES, logical_snapshot

B = BUSY_TIMEOUT_MS


def _drone(drone_id: int) -> dict:
    return {"drone_id": drone_id, "name": f"D{drone_id}", "port": 14550 + drone_id, "flight_time_min": 20,
            "cruise_speed_ms": 8, "camera_width_m": 40, "battery_reserve_pct": 25}


def config(*drone_ids: int) -> bytes:
    """A drone configuration in A's confirmed structure."""
    return json.dumps({"settings": {"suspect_after_s": 3, "lost_after_s": 10},
                       "drones": [_drone(d) for d in drone_ids]}, indent=2).encode("utf-8")


VALID = config(1, 2, 3)
POINT = {"lat": 19.076, "lon": 72.8777}


def load_job(handle, config_bytes: bytes = VALID) -> int:
    return ledger.load_stretches(handle, route=ROUTE, stretch_records=build_stretch_records(),
                                 drone_config_name="drone_config.json", drone_config_bytes=config_bytes,
                                 now_utc=T0).job_id


@pytest.fixture
def handle(tmp_path):
    opened = store.open_database(tmp_path / "brain.db", busy_timeout_ms=B)
    load_job(opened)                 # job 1: drones 1, 2, 3
    load_job(opened)                 # job 2: drones 1, 2, 3
    load_job(opened, CONFIG_BYTES)   # job 3: the accepted test config, settings only (no "drones")
    yield opened
    opened.close()


def approve(handle, **overrides) -> m.StoredMission:
    args = {"job_id": 1, "drone_id": 3, "waypoints": [POINT], "now_utc": T1, **overrides}
    return m.approve_mission(handle, **args)


def mission_count(handle) -> int:
    return handle.connection.execute("SELECT count(*) FROM missions").fetchone()[0]


def refused(handle, error_type, call):
    before = logical_snapshot(handle.connection)
    with pytest.raises(error_type) as caught:
        call()
    assert logical_snapshot(handle.connection) == before and not handle.connection.in_transaction
    return caught.value


def approval_events(handle, mission_id: int) -> list[tuple]:
    return handle.connection.execute(
        "SELECT kind, drone_id, trip, time_utc, reason FROM events WHERE mission_id = ?", (mission_id,)).fetchall()


# --- A. Valid approvals ------------------------------------------------------------------------------------------------


def test_a_valid_approval_is_stored_exactly(handle):
    stored = approve(handle, waypoints=[{"lat": 19.076, "lon": 72.8777, "alt_m": 60.5}], speed_ms=8.5)
    expected_json = '{"drone_id":3,"waypoints":[{"lat":19.076,"lon":72.8777,"alt_m":60.5}],"speed_ms":8.5}'
    assert stored == m.StoredMission(stored.mission_id, 1, 3, 1, T1, expected_json)
    row = handle.connection.execute(
        "SELECT job_id, drone_id, trip, approved_utc, request_json FROM missions WHERE mission_id = ?",
        (stored.mission_id,)).fetchone()
    assert row == (1, 3, 1, T1, expected_json)
    assert m.get_mission(handle, job_id=1, mission_id=stored.mission_id) == stored


def test_exactly_one_approval_event_is_written_by_the_database(handle):
    stored = approve(handle, now_utc=T2)
    assert approval_events(handle, stored.mission_id) == [("mission_approved", 3, 1, T2, "mission approved")]


def test_trips_run_1_2_3_per_drone_and_are_independent_per_drone_and_job(handle):
    trips = [approve(handle, drone_id=3).trip for _ in range(3)]
    assert trips == [1, 2, 3]
    assert approve(handle, drone_id=1).trip == 1
    assert approve(handle, job_id=2, drone_id=3).trip == 1
    assert approve(handle, drone_id=3).trip == 4


def test_the_request_has_a_fixed_key_order_whatever_the_input_order(handle):
    stored = approve(handle, waypoints=[{"alt_m": 55, "lon": 72.5, "lat": 19}], speed_ms=6)
    assert stored.request_json == '{"drone_id":3,"waypoints":[{"lat":19,"lon":72.5,"alt_m":55}],"speed_ms":6}'


def test_optional_fields_are_omitted_when_not_given_and_waypoint_order_is_kept(handle):
    points = [{"lat": 19.1, "lon": 72.1}, {"lat": 19.0, "lon": 72.0, "alt_m": 40.0}, {"lat": 19.2, "lon": 72.2}]
    stored = approve(handle, waypoints=points)
    assert json.loads(stored.request_json) == {"drone_id": 3, "waypoints": points}
    assert "speed_ms" not in stored.request_json and "mission_id" not in stored.request_json


def test_the_request_always_names_the_missions_own_drone(handle):
    for drone in (1, 2, 3):
        stored = approve(handle, drone_id=drone)
        assert json.loads(stored.request_json)["drone_id"] == stored.drone_id == drone


@pytest.mark.parametrize("count", [1, 50])
def test_one_to_fifty_waypoints_are_accepted(handle, count):
    points = [{"lat": 19 + i / 1000, "lon": 72.0} for i in range(count)]
    assert len(json.loads(approve(handle, waypoints=points).request_json)["waypoints"]) == count


def test_coordinate_boundaries_and_tuples_are_accepted(handle):
    points = ({"lat": -90, "lon": -180}, {"lat": 90.0, "lon": 180.0}, {"lat": 0, "lon": 0, "alt_m": -5})
    stored = approve(handle, waypoints=points)
    assert json.loads(stored.request_json)["waypoints"][2] == {"lat": 0, "lon": 0, "alt_m": -5}


def test_floats_are_stored_so_that_they_read_back_exactly(handle):
    value = 0.1 + 0.2
    stored = approve(handle, waypoints=[{"lat": value, "lon": 72.0}], speed_ms=1e-9)
    decoded = json.loads(stored.request_json)
    assert decoded["waypoints"][0]["lat"] == value and decoded["speed_ms"] == 1e-9


def test_drone_rule_is_the_accepted_one_until_p16_is_implemented(tmp_path):
    """P16 (1-255) is approved, not implemented. A drone outside it is approved only if the stored config lists it."""
    opened = store.open_database(tmp_path / "p16.db", busy_timeout_ms=B)
    try:
        load_job(opened, config(0, 256))
        assert approve(opened, drone_id=0).drone_id == 0
        assert approve(opened, drone_id=256).drone_id == 256
    finally:
        opened.close()


def test_get_missions_returns_approval_order_and_filters_by_drone(handle):
    first = approve(handle, drone_id=3)
    second = approve(handle, drone_id=1)
    third = approve(handle, drone_id=3)
    other = approve(handle, job_id=2, drone_id=3)
    assert m.get_missions(handle, job_id=1) == (first, second, third)
    assert m.get_missions(handle, job_id=1, drone_id=3) == (first, third)
    assert m.get_missions(handle, job_id=1, drone_id=2) == ()
    assert m.get_missions(handle, job_id=2) == (other,)


def test_an_approved_mission_can_be_used_by_change_state_and_d3_is_unchanged(handle):
    stored = approve(handle, drone_id=3)
    stretch = ledger.change_state(handle, job_id=1, stretch_id=1, to_state="assigned", reason="plan approved",
                                  now_utc=T2, mission_id=stored.mission_id)
    assert (stretch.state.value, stretch.drone_id, stretch.trip) == ("assigned", 3, 1)
    ledger.change_state(handle, job_id=1, stretch_id=1, to_state="in_progress", reason="took off", now_utc=T2)
    with pytest.raises(ledger.ConfirmationRestrictedError):  # D3 (1) still blocks confirmation
        ledger.change_state(handle, job_id=1, stretch_id=1, to_state="confirmed", reason="x", now_utc=T2)


# --- B. B2: the stored drone configuration ------------------------------------------------------------------------------

BAD_CONFIGS = {
    "not_utf8": b'{"drones": [{"drone_id": 3}]}\xff',
    "byte_order_mark": b"\xef\xbb\xbf" + config(3),
    "not_json": b'{"drones": [{"drone_id": 3}]',
    "nan": b'{"drones": [{"drone_id": 3}], "settings": {"x": NaN}}',
    "infinity": b'{"drones": [{"drone_id": 3}], "settings": {"x": Infinity}}',
    "minus_infinity": b'{"drones": [{"drone_id": 3}], "settings": {"x": -Infinity}}',
    "overflowing_float": b'{"drones": [{"drone_id": 3}], "settings": {"x": 1e999}}',
    "duplicate_top_level_key": b'{"drones": [{"drone_id": 3}], "drones": [{"drone_id": 3}]}',
    "duplicate_key_in_entry": b'{"drones": [{"drone_id": 3, "drone_id": 4}]}',
    "duplicate_key_in_settings": b'{"settings": {"a": 1, "a": 2}, "drones": [{"drone_id": 3}]}',
    "top_level_list": b'[{"drone_id": 3}]',
    "no_drones": CONFIG_BYTES,
    "drones_not_a_list": b'{"drones": {"drone_id": 3}}',
    "entry_not_an_object": b'{"drones": [3]}',
    "entry_without_drone_id": b'{"drones": [{"id": 3}]}',
    "drone_id_text": b'{"drones": [{"drone_id": "3"}]}',
    "drone_id_decimal": b'{"drones": [{"drone_id": 3.0}]}',
    "drone_id_boolean": b'{"drones": [{"drone_id": true}]}',
    "drone_id_negative": b'{"drones": [{"drone_id": -3}]}',
    "drone_id_null": b'{"drones": [{"drone_id": null}]}',
    "repeated_drone_id": b'{"drones": [{"drone_id": 3}, {"drone_id": 3}]}',
}


@pytest.mark.parametrize("name", sorted(BAD_CONFIGS))
def test_an_unusable_stored_config_refuses_approval_and_stores_nothing(tmp_path, name):
    opened = store.open_database(tmp_path / "cfg.db", busy_timeout_ms=B)
    try:
        job = load_job(opened, BAD_CONFIGS[name])  # Stage 2 stores the bytes unread (P4); unchanged
        refused(opened, m.DroneConfigError, lambda: approve(opened, job_id=job))
        assert mission_count(opened) == 0
    finally:
        opened.close()


@pytest.mark.parametrize("name", sorted(BAD_CONFIGS))
def test_configured_drones_refuses_each_bad_config(name):
    with pytest.raises(m.DroneConfigError):
        m.configured_drones(BAD_CONFIGS[name])


def test_configured_drones_reads_as_confirmed_structure():
    assert m.configured_drones(VALID) == {1, 2, 3}
    assert m.configured_drones(b'{"drones": []}') == frozenset()
    assert m.configured_drones(config(3).replace(b"\n", b"\r\n")) == {3}  # line endings do not matter


def test_a_byte_order_mark_is_refused_with_that_reason():
    with pytest.raises(m.DroneConfigError, match="byte-order mark"):
        m.configured_drones(b"\xef\xbb\xbf" + config(3))


def test_the_accepted_test_config_has_no_drones_so_approval_is_refused(handle):
    error = refused(handle, m.DroneConfigError, lambda: approve(handle, job_id=3))
    assert '"drones"' in str(error)


@pytest.mark.parametrize("drone", [4, 0, 255])
def test_a_drone_not_listed_in_the_stored_config_is_refused(handle, drone):
    error = refused(handle, m.DroneNotConfiguredError, lambda: approve(handle, drone_id=drone))
    assert f"Drone {drone}" in str(error) and "1, 2, 3" in str(error)


def test_an_empty_drones_list_lists_nothing(tmp_path):
    opened = store.open_database(tmp_path / "empty.db", busy_timeout_ms=B)
    try:
        job = load_job(opened, b'{"settings": {}, "drones": []}')
        refused(opened, m.DroneNotConfiguredError, lambda: approve(opened, job_id=job))
    finally:
        opened.close()


def test_the_check_reads_the_config_stored_with_the_job_not_another_job(handle, tmp_path):
    other = load_job(handle, config(7))
    assert approve(handle, job_id=other, drone_id=7).drone_id == 7
    refused(handle, m.DroneNotConfiguredError, lambda: approve(handle, job_id=1, drone_id=7))


# --- C. Request refusals ---------------------------------------------------------------------------------------------------


def test_the_api_has_no_mission_id_or_other_request_fields():
    params = set(inspect.signature(m.approve_mission).parameters)
    assert params == {"handle", "job_id", "drone_id", "waypoints", "speed_ms", "now_utc"}


@pytest.mark.parametrize("value", [None, -1, True, 3.0, "3", 2 ** 63])
def test_an_invalid_drone_is_refused(handle, value):
    assert "drone_id" in str(refused(handle, ContractError, lambda: approve(handle, drone_id=value)))


@pytest.mark.parametrize("value", [None, POINT, "waypoints", 3, {"lat": 1}.items(), iter([POINT])])
def test_waypoints_must_be_a_list(handle, value):
    assert "waypoints" in str(refused(handle, ContractError, lambda: approve(handle, waypoints=value)))


@pytest.mark.parametrize("count", [0, 51])
def test_waypoint_count_must_be_1_to_50(handle, count):
    error = refused(handle, ContractError, lambda: approve(handle, waypoints=[POINT] * count))
    assert "1 to 50" in str(error)


@pytest.mark.parametrize(("point", "field"), [
    (["lat", "lon"], "waypoints[1]"),
    ({"lon": 72.0}, "waypoints[1].lat"),
    ({"lat": 19.0}, "waypoints[1].lon"),
    ({"lat": 19.0, "lon": 72.0, "mission_id": 4}, "waypoints[1]"),
    ({"lat": 19.0, "lon": 72.0, "alt": 50}, "waypoints[1]"),
    ({"lat": 90.0001, "lon": 72.0}, "waypoints[1].lat"),
    ({"lat": -90.5, "lon": 72.0}, "waypoints[1].lat"),
    ({"lat": 19.0, "lon": 180.25}, "waypoints[1].lon"),
    ({"lat": 19.0, "lon": -181}, "waypoints[1].lon"),
    ({"lat": True, "lon": 72.0}, "waypoints[1].lat"),
    ({"lat": "19.0", "lon": 72.0}, "waypoints[1].lat"),
    ({"lat": None, "lon": 72.0}, "waypoints[1].lat"),
    ({"lat": float("nan"), "lon": 72.0}, "waypoints[1].lat"),
    ({"lat": 19.0, "lon": float("inf")}, "waypoints[1].lon"),
    ({"lat": 19.0, "lon": 72.0, "alt_m": float("nan")}, "waypoints[1].alt_m"),
    ({"lat": 19.0, "lon": 72.0, "alt_m": float("-inf")}, "waypoints[1].alt_m"),
    ({"lat": 19.0, "lon": 72.0, "alt_m": "60"}, "waypoints[1].alt_m"),
    ({"lat": 19.0, "lon": 72.0, "alt_m": False}, "waypoints[1].alt_m"),
    ({"lat": 19.0, "lon": 72.0, "alt_m": None}, "waypoints[1].alt_m"),
])
def test_an_invalid_waypoint_is_refused(handle, point, field):
    error = refused(handle, ContractError, lambda: approve(handle, waypoints=[point]))
    assert field in str(error)


def test_the_position_of_a_bad_waypoint_is_reported(handle):
    error = refused(handle, ContractError, lambda: approve(handle, waypoints=[POINT, POINT, {"lat": 19}]))
    assert "waypoints[3].lon" in str(error)


@pytest.mark.parametrize("value", [0, 0.0, -0.0, -1, -1e-9, float("nan"), float("inf"), True, "8", [8]])
def test_speed_must_be_a_positive_finite_number(handle, value):
    assert "speed_ms" in str(refused(handle, ContractError, lambda: approve(handle, speed_ms=value)))


@pytest.mark.parametrize("value", [None, "2026-12-12T10:00:00Z", "2026-12-12T10:00:00.000+00:00", "2026-02-30T10:00:00.000Z"])
def test_now_utc_must_be_p12(handle, value):
    assert "now_utc" in str(refused(handle, ContractError, lambda: approve(handle, now_utc=value)))


@pytest.mark.parametrize(("value", "error"), [(0, ContractError), (True, ContractError), ("1", ContractError),
                                              (9, ledger.JobNotFoundError)])
def test_job_id_is_checked(handle, value, error):
    refused(handle, error, lambda: approve(handle, job_id=value))


def test_input_checks_run_before_any_transaction(handle, monkeypatch):
    def must_not_run(*args, **kwargs):
        raise AssertionError("transaction opened for an invalid request")
    monkeypatch.setattr(m, "transaction", must_not_run)
    for bad in ({"drone_id": None}, {"waypoints": []}, {"waypoints": [{"lat": 99, "lon": 0}]}, {"speed_ms": 0},
                {"now_utc": "x"}, {"job_id": 0}):
        with pytest.raises(ContractError):
            approve(handle, **bad)


# --- D. Read-only, rollback, locking, replay ---------------------------------------------------------------------------------


def test_read_only_handles_refuse_approval_but_allow_reads(tmp_path):
    path = tmp_path / "ro.db"
    writable = store.open_database(path, busy_timeout_ms=B)
    load_job(writable)
    stored = approve(writable)
    writable.close()
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE INDEX test_extra ON jobs (route_id)")  # SCHEMA_ALTERED: opens read-only
    conn.commit()
    conn.close()
    read_only = store.open_database(path, busy_timeout_ms=B)
    try:
        assert not read_only.writable
        with pytest.raises(ledger.DatabaseReadOnlyError):
            approve(read_only)
        assert m.get_mission(read_only, job_id=1, mission_id=stored.mission_id) == stored
        assert m.get_missions(read_only, job_id=1) == (stored,)
    finally:
        read_only.close()


def test_a_failed_read_back_saves_nothing(handle, monkeypatch):
    real_read = m._read

    def wrong(connection, job, mission_id):
        found = real_read(connection, job, mission_id)
        return None if found is None else dataclasses.replace(found, request_json="{}")
    monkeypatch.setattr(m, "_read", wrong)
    assert "read-back" in str(refused(handle, StorageError, lambda: approve(handle)))


def test_a_missing_approval_event_is_detected_and_saves_nothing(handle, monkeypatch):
    monkeypatch.setattr(m, "MISSION_APPROVED", "no_such_kind")
    assert "approval event" in str(refused(handle, StorageError, lambda: approve(handle)))


def test_a_database_rule_refusal_rolls_back_and_is_translated(handle, monkeypatch):
    """If the trip number were ever wrong, the accepted M1 trigger refuses and nothing is kept."""
    real_execute = handle.connection.execute

    class Wrapped:
        def __init__(self, connection):
            self._c = connection

        def execute(self, sql, *args):
            if sql.startswith("SELECT coalesce(max(trip), 0) + 1"):
                sql = sql.replace("+ 1", "+ 2")
            return real_execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._c, name)
    approve(handle)
    wrapped = Wrapped(handle.connection)
    monkeypatch.setattr(m, "transaction", lambda connection: store.transaction(wrapped))
    error = refused(handle, DatabaseRuleError, lambda: approve(handle))
    assert error.code == "TRIP_NOT_NEXT"  # the accepted M1 trigger


def test_a_locked_database_gives_a_translated_error_and_saves_nothing(tmp_path):
    path = tmp_path / "locked.db"
    setup = store.open_database(path, busy_timeout_ms=B)
    load_job(setup)
    setup.close()
    writer_handle = store.open_database(path, busy_timeout_ms=50)
    other = sqlite3.connect(str(path), isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageError) as caught:
            approve(writer_handle)
        assert "locked" in str(caught.value) and not isinstance(caught.value, DatabaseRuleError)
        assert not writer_handle.connection.in_transaction
        other.execute("ROLLBACK")
        assert mission_count(writer_handle) == 0
        assert approve(writer_handle).trip == 1
    finally:
        other.close()
        writer_handle.close()


def test_replay_and_opening_checks_are_clean_after_approvals(tmp_path):
    path = tmp_path / "replay.db"
    writable = store.open_database(path, busy_timeout_ms=B)
    try:
        load_job(writable)
        for drone in (3, 3, 1):
            approve(writable, drone_id=drone)
    finally:
        writable.close()
    report = event_log.reconcile_job(path, job_id=1, busy_timeout_ms=B)
    assert report.findings == () and report.history_complete
    checked = event_log.open_checked_database(path, busy_timeout_ms=B)
    try:
        assert checked.handle.writable and checked.handle.findings == ()
    finally:
        checked.handle.close()


# --- E. Lookups ----------------------------------------------------------------------------------------------------------------


def test_lookups(handle):
    stored = approve(handle)
    with pytest.raises(ledger.MissionNotFoundError):
        m.get_mission(handle, job_id=1, mission_id=stored.mission_id + 1)
    with pytest.raises(ledger.MissionNotFoundError):
        m.get_mission(handle, job_id=2, mission_id=stored.mission_id)  # another job's mission is not visible
    with pytest.raises(ledger.JobNotFoundError):
        m.get_mission(handle, job_id=9, mission_id=1)
    with pytest.raises(ledger.JobNotFoundError):
        m.get_missions(handle, job_id=9)
    for call in (lambda: m.get_mission(handle, job_id=1, mission_id="1"),
                 lambda: m.get_missions(handle, job_id=1, drone_id="3")):
        with pytest.raises(ContractError):
            call()


# --- F. Code guards ---------------------------------------------------------------------------------------------------------------

BRAIN_DIR = Path(m.__file__).parent


def _strings(path: Path) -> list[str]:
    return [n.value for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def test_only_missions_inserts_missions():
    insert = re.compile(r"\bINSERT\s+(OR\s+\w+\s+)?INTO\s+missions\b", re.IGNORECASE)
    writers = sorted({p.name for p in BRAIN_DIR.glob("*.py") for s in _strings(p) if insert.search(s)})
    assert writers == ["missions.py"]


def test_missions_writes_only_the_missions_table():
    text = " ".join(_strings(BRAIN_DIR / "missions.py"))
    writes = re.findall(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+(\w+)", text, re.IGNORECASE)
    assert set(writes) == {"missions"}


def test_missions_does_not_open_the_database_itself():
    tree = ast.parse((BRAIN_DIR / "missions.py").read_text(encoding="utf-8"))
    called = {getattr(n.func, "attr", getattr(n.func, "id", None)) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not called & {"open_database", "connect", "open_checked_database"}


def test_the_waypoint_maximum_is_the_agreed_value():
    assert m.MAX_WAYPOINTS == 50 and m.WAYPOINT_KEYS == ("lat", "lon", "alt_m")
