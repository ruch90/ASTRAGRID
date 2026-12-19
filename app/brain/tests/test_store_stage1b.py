"""Stage 1b acceptance tests for F8c storage (rev 6 + errata A1-A10).

Stage 1b opens stretches, ledger_state and missions with their full rules.
Groups (errata A6 as amended by A7-A9):
  A. S4 chain: stretch -> stretch_loaded -> planned ledger row (A9)
  B. E4 / E13: all 49 state pairs and the other state-change rules
  C. L1: direct ledger inserts
  D. L2: direct ledger updates, including the skip test (change 2)
  E. L3 still in place
  F. M1 / M4 / E5: trips, approval events (A8)
  G. REPLACE / IGNORE / UPSERT on the 5 unique rules opened in 1b (A2, A3)
  H. (removed in stage 1c: those kinds are now open, see test_store_stage1c.py)
  I. Schema state after 1b

Tests that need a broken database (an unapplied event, a stretch without a
ledger row) use a TEST COPY with named triggers dropped.
"""

from __future__ import annotations

import itertools
import sqlite3

import pytest

from app.brain import schema, store
from app.brain.tests.storage_helpers import (
    BUSY_TIMEOUT_MS,
    JOB_TIME,
    count,
    fetch_row,
    insert_job,
    insert_mission,
    insert_stretch,
    logical_snapshot,
    raw_connect,
)

LOAD_TIME = "2026-12-11T06:30:00.000Z"
CHANGE_TIME = "2026-12-11T07:00:00.000Z"

# Handbook section 9, typed independently of F8a and schema.py.
HANDBOOK_STATES = ["planned", "assigned", "in_progress", "confirmed", "not_sure", "refly_needed", "reassigned"]
HANDBOOK_ALLOWED = {
    ("planned", "assigned"), ("assigned", "in_progress"), ("in_progress", "confirmed"),
    ("in_progress", "not_sure"), ("not_sure", "confirmed"), ("not_sure", "refly_needed"),
    ("assigned", "reassigned"), ("in_progress", "reassigned"), ("reassigned", "assigned"),
    ("refly_needed", "assigned"),
}
ALL_PAIRS = list(itertools.product(HANDBOOK_STATES, repeat=2))
assert len(ALL_PAIRS) == 49 and len(HANDBOOK_ALLOWED) == 10


def refused_code(error: BaseException) -> str:
    message = str(error)
    assert message.startswith("AG:"), f"not a schema-rule refusal: {message}"
    return message[3:].split(":", 1)[0]


def next_seq(connection, job_id: int = 1) -> int:
    return connection.execute("SELECT coalesce(max(seq), 0) + 1 FROM events WHERE job_id = ?", (job_id,)).fetchone()[0]


def max_seq(connection, job_id: int = 1) -> int:
    return connection.execute("SELECT coalesce(max(seq), 0) FROM events WHERE job_id = ?", (job_id,)).fetchone()[0]


def ledger(connection, stretch_id: int = 1) -> tuple:
    return fetch_row(connection, "ledger_state", "job_id = 1 AND stretch_id = ?", (stretch_id,))


def change(connection, from_state, to_state, *, drone, trip, mission=None, stretch=1, seq=None, time=CHANGE_TIME):
    """Insert one state_change event by raw SQL."""
    connection.execute(
        "INSERT INTO events (job_id, seq, time_utc, kind, stretch_id, drone_id, from_state, to_state, "
        "trip, mission_id, reason) VALUES (1, ?, ?, 'state_change', ?, ?, ?, ?, ?, ?, 'test change')",
        (seq if seq is not None else next_seq(connection), time, stretch, drone, from_state, to_state, trip, mission),
    )


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "brain.db"
    store.create_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    return path


@pytest.fixture
def loaded(db_path):
    """Job 1; stretch 1 (planned); mission 1 = drone 1 trip 1; mission 2 = drone 2 trip 1."""
    connection = raw_connect(db_path, recursive_triggers=True)
    insert_job(connection)
    insert_stretch(connection, loaded_utc=LOAD_TIME)
    insert_mission(connection, drone_id=1, trip=1, mission_id=1)
    insert_mission(connection, drone_id=2, trip=1, mission_id=2)
    return connection


# --- A. S4 chain (A9) ---------------------------------------------------------------


RECURSIVE = pytest.mark.parametrize("recursive", [True, False], ids=["recursive_on", "recursive_off"])


@RECURSIVE
def test_stretch_insert_creates_one_event_and_one_planned_row(db_path, recursive):
    connection = raw_connect(db_path, recursive_triggers=recursive)
    insert_job(connection)
    insert_stretch(connection, stretch_id=7, loaded_utc=LOAD_TIME)
    events = connection.execute(
        "SELECT seq, kind, stretch_id, to_state, time_utc, data_json, drone_id, trip FROM events "
        "WHERE kind = 'stretch_loaded'"
    ).fetchall()
    assert events == [(2, "stretch_loaded", 7, "planned", LOAD_TIME, '{"stretch_id": 7}', None, None)]
    assert connection.execute("SELECT * FROM ledger_state").fetchall() == [(1, 7, "planned", None, None, 2, LOAD_TIME)]


@RECURSIVE
def test_stretch_insert_is_undone_entirely_if_e12_fails(db_path, recursive):
    connection = raw_connect(db_path, recursive_triggers=recursive)
    insert_job(connection)
    connection.execute(  # test copy: force E12's ledger insert to fail
        "CREATE TRIGGER test_force_fail BEFORE INSERT ON ledger_state "
        "BEGIN SELECT RAISE(ABORT, 'AG:TEST_FORCED: forced failure'); END"
    )
    seq_before = max_seq(connection)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        insert_stretch(connection)
    assert refused_code(caught.value) == "TEST_FORCED"
    assert count(connection, "stretches") == 0
    assert count(connection, "ledger_state") == 0
    assert max_seq(connection) == seq_before
    assert connection.execute("SELECT count(*) FROM events WHERE kind = 'stretch_loaded'").fetchone()[0] == 0


def test_second_load_of_same_stretch_is_refused(loaded):
    for kwargs in ({"stretch_id": 1, "start": 1000.0}, {"stretch_id": 5, "start": 0.0}):
        before = logical_snapshot(loaded)
        with pytest.raises(sqlite3.IntegrityError) as caught:
            insert_stretch(loaded, **kwargs)
        assert refused_code(caught.value) == "DUPLICATE_KEY"
        assert logical_snapshot(loaded) == before


def test_direct_stretch_loaded_event_is_refused(loaded):
    for stretch_id, code in ((1, "ALREADY_LOADED"), (99, "STRETCH_MISSING")):
        with pytest.raises(sqlite3.IntegrityError) as caught:
            loaded.execute(
                "INSERT INTO events (job_id, seq, time_utc, kind, stretch_id, to_state, reason, data_json) "
                "VALUES (1, ?, ?, 'stretch_loaded', ?, 'planned', 'x', '{}')",
                (next_seq(loaded), JOB_TIME, stretch_id),
            )
        assert refused_code(caught.value) == code


# --- B. E4 / E13: state changes -------------------------------------------------------

# Legal routes from planned to each state, using mission 1 (drone 1, trip 1).
ROUTES = {
    "planned": [],
    "assigned": [("planned", "assigned")],
    "in_progress": [("planned", "assigned"), ("assigned", "in_progress")],
    "confirmed": [("planned", "assigned"), ("assigned", "in_progress"), ("in_progress", "confirmed")],
    "not_sure": [("planned", "assigned"), ("assigned", "in_progress"), ("in_progress", "not_sure")],
    "refly_needed": [("planned", "assigned"), ("assigned", "in_progress"), ("in_progress", "not_sure"),
                     ("not_sure", "refly_needed")],
    "reassigned": [("planned", "assigned"), ("assigned", "reassigned")],
}


def drive_to(connection, state):
    for source, target in ROUTES[state]:
        change(connection, source, target, drone=1, trip=1, mission=1 if target == "assigned" else None)
    assert ledger(connection)[2] == state


@pytest.mark.parametrize(("from_state", "to_state"), ALL_PAIRS, ids=lambda s: s)
def test_every_one_of_the_49_transitions(loaded, from_state, to_state):
    drive_to(loaded, from_state)
    before_row, before_seq = ledger(loaded), max_seq(loaded)
    # To 'assigned': mission 2 (drone 2, trip 1), approved, a different drone. Otherwise keep drone 1 / trip 1.
    kwargs = {"drone": 2, "trip": 1, "mission": 2} if to_state == "assigned" else {"drone": 1, "trip": 1}

    if (from_state, to_state) in HANDBOOK_ALLOWED:
        change(loaded, from_state, to_state, **kwargs)
        assert ledger(loaded) == (1, 1, to_state, kwargs["drone"], kwargs["trip"], before_seq + 1, CHANGE_TIME)
    else:
        with pytest.raises(sqlite3.IntegrityError) as caught:
            change(loaded, from_state, to_state, **kwargs)
        allowed_codes = {"TRANSITION_NOT_ALLOWED"}
        if from_state == "planned":  # a planned row has no drone, so drone 1 also counts as a change
            allowed_codes.add("DRONE_TRIP_CHANGED")
        assert refused_code(caught.value) in allowed_codes
        assert ledger(loaded) == before_row
        assert max_seq(loaded) == before_seq


def test_stale_from_state_is_refused(loaded):
    drive_to(loaded, "assigned")
    with pytest.raises(sqlite3.IntegrityError) as caught:
        change(loaded, "planned", "assigned", drone=2, trip=1, mission=2)
    assert refused_code(caught.value) == "STATE_MISMATCH"


def test_change_for_stretch_never_loaded_is_refused(loaded):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        change(loaded, "planned", "assigned", drone=1, trip=1, mission=1, stretch=99)
    assert refused_code(caught.value) == "STRETCH_NOT_LOADED"


@pytest.mark.parametrize(("drone", "trip"), [(2, 1), (1, 2)], ids=["other_drone", "other_trip"])
def test_drone_or_trip_cannot_change_outside_assigned(loaded, drone, trip):
    drive_to(loaded, "assigned")
    with pytest.raises(sqlite3.IntegrityError) as caught:
        change(loaded, "assigned", "in_progress", drone=drone, trip=trip)
    assert refused_code(caught.value) == "DRONE_TRIP_CHANGED"


def test_in_progress_to_confirmed_under_other_drone_is_refused(loaded):
    drive_to(loaded, "in_progress")
    with pytest.raises(sqlite3.IntegrityError) as caught:
        change(loaded, "in_progress", "confirmed", drone=2, trip=1)
    assert refused_code(caught.value) == "DRONE_TRIP_CHANGED"


@pytest.mark.parametrize(
    ("mission", "drone", "trip"),
    [(99, 1, 1), (1, 2, 1), (1, 1, 2)],
    ids=["mission_does_not_exist", "drone_differs_from_mission", "trip_differs_from_mission"],
)
def test_assigned_needs_matching_approved_mission(loaded, mission, drone, trip):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        change(loaded, "planned", "assigned", drone=drone, trip=trip, mission=mission)
    assert refused_code(caught.value) == "MISSION_NOT_APPROVED"


def test_assigned_refused_when_mission_has_no_approval_event(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute("DROP TRIGGER m_approved_event")  # test copy: mission without approval
    insert_job(connection)
    insert_stretch(connection)
    insert_mission(connection, mission_id=1)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        change(connection, "planned", "assigned", drone=1, trip=1, mission=1)
    assert refused_code(caught.value) == "MISSION_NOT_APPROVED"


def test_reassigned_work_must_go_to_a_different_drone(loaded):
    drive_to(loaded, "reassigned")
    insert_mission(loaded, drone_id=1, trip=2, mission_id=3)  # drone 1 again, new trip
    with pytest.raises(sqlite3.IntegrityError) as caught:
        change(loaded, "reassigned", "assigned", drone=1, trip=2, mission=3)
    assert refused_code(caught.value) == "SAME_DRONE_REASSIGNED"
    change(loaded, "reassigned", "assigned", drone=2, trip=1, mission=2)  # a different drone is fine
    assert ledger(loaded)[2:5] == ("assigned", 2, 1)


def test_state_change_is_undone_entirely_if_e13_fails(loaded):
    loaded.execute(
        "CREATE TRIGGER test_force_fail BEFORE UPDATE ON ledger_state "
        "BEGIN SELECT RAISE(ABORT, 'AG:TEST_FORCED: forced failure'); END"
    )
    before_row, before_seq = ledger(loaded), max_seq(loaded)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        change(loaded, "planned", "assigned", drone=1, trip=1, mission=1)
    assert refused_code(caught.value) == "TEST_FORCED"
    assert ledger(loaded) == before_row
    assert max_seq(loaded) == before_seq


# --- C. L1: direct ledger inserts -----------------------------------------------------


def test_direct_ledger_insert_for_loaded_stretch_is_refused(loaded):
    row = ledger(loaded)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        loaded.execute("INSERT INTO ledger_state VALUES (?, ?, ?, ?, ?, ?, ?)", row)
    assert refused_code(caught.value) == "DUPLICATE_KEY"
    assert ledger(loaded) == row


@pytest.fixture
def stretch_without_row(db_path):
    """TEST COPY: E12 dropped, so stretch 1 has its load event (seq 2) but no ledger row."""
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute("DROP TRIGGER e_create_ledger_row")
    insert_job(connection)
    insert_stretch(connection, loaded_utc=LOAD_TIME)
    assert count(connection, "ledger_state") == 0
    return connection


@pytest.mark.parametrize(
    "values",
    [
        (1, 1, "assigned", 1, 1, 2, LOAD_TIME),       # not planned
        (1, 1, "planned", None, None, 1, LOAD_TIME),  # last_seq points at job_created
        (1, 1, "planned", None, None, 2, JOB_TIME),   # updated_utc differs from the event
    ],
    ids=["state_not_planned", "wrong_event", "wrong_time"],
)
def test_direct_ledger_insert_differing_from_e12_is_refused(stretch_without_row, values):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        stretch_without_row.execute("INSERT INTO ledger_state VALUES (?, ?, ?, ?, ?, ?, ?)", values)
    assert refused_code(caught.value) == "LEDGER_INSERT_INVALID"
    assert count(stretch_without_row, "ledger_state") == 0


def test_direct_ledger_insert_identical_to_e12_result_is_accepted(stretch_without_row):
    """L1 guarantees content, not origin (rev 5 fix 7): E12's exact result is accepted."""
    stretch_without_row.execute(
        "INSERT INTO ledger_state VALUES (1, 1, 'planned', NULL, NULL, 2, ?)", (LOAD_TIME,)
    )
    assert count(stretch_without_row, "ledger_state") == 1


# --- D. L2: direct ledger updates (change 2) -------------------------------------------


@pytest.fixture
def unapplied(db_path):
    """TEST COPY: E13 dropped, so state changes stay unapplied; E4's two checks that
    compare against the (now stale) ledger row, from_state and drone/trip
    continuity, are dropped too so the second unapplied event can be written.

    Stretch 1 ledger row: planned, last_seq 2. Unapplied events:
    seq 5 planned -> assigned (drone 1, trip 1, mission 1);
    seq 6 assigned -> in_progress (drone 1, trip 1).
    """
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute("DROP TRIGGER e_apply_state_change")
    connection.execute("DROP TRIGGER e4_from_state")
    connection.execute("DROP TRIGGER e4_continuity")
    insert_job(connection)
    insert_stretch(connection, loaded_utc=LOAD_TIME)           # seq 2
    insert_mission(connection, drone_id=1, trip=1, mission_id=1)  # seq 3
    insert_mission(connection, drone_id=2, trip=1, mission_id=2)  # seq 4
    change(connection, "planned", "assigned", drone=1, trip=1, mission=1, seq=5)
    change(connection, "assigned", "in_progress", drone=1, trip=1, seq=6)
    assert ledger(connection) == (1, 1, "planned", None, None, 2, LOAD_TIME)
    return connection


def _apply(connection, state, drone, trip, last_seq, stretch=1, time=CHANGE_TIME):
    connection.execute(
        "UPDATE ledger_state SET state = ?, drone_id = ?, trip = ?, last_seq = ?, updated_utc = ? "
        "WHERE job_id = 1 AND stretch_id = ?",
        (state, drone, trip, last_seq, time, stretch),
    )


def test_update_cannot_skip_an_unapplied_event(unapplied):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        _apply(unapplied, "in_progress", 1, 1, 6)  # skip seq 5
    assert refused_code(caught.value) == "LEDGER_UPDATE_INVALID"
    assert ledger(unapplied)[2] == "planned"
    _apply(unapplied, "assigned", 1, 1, 5)   # the next event first
    _apply(unapplied, "in_progress", 1, 1, 6)  # then the one after
    assert ledger(unapplied) == (1, 1, "in_progress", 1, 1, 6, CHANGE_TIME)


def test_update_cannot_reapply_the_current_event(unapplied):
    _apply(unapplied, "assigned", 1, 1, 5)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        _apply(unapplied, "assigned", 1, 1, 5)
    assert refused_code(caught.value) == "LEDGER_UPDATE_INVALID"


def test_update_citing_another_stretchs_event_is_refused(unapplied):
    insert_stretch(unapplied, stretch_id=2, start=500.0)  # seq 7 (its own load)
    change(unapplied, "planned", "assigned", drone=2, trip=1, mission=2, stretch=2, seq=8)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        _apply(unapplied, "assigned", 2, 1, 8)  # stretch 1 citing stretch 2's event
    assert refused_code(caught.value) == "LEDGER_UPDATE_INVALID"


def test_update_citing_a_non_state_change_event_is_refused(unapplied):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        _apply(unapplied, "assigned", 1, 1, 3)  # seq 3 is mission_approved
    assert refused_code(caught.value) == "LEDGER_UPDATE_INVALID"


@pytest.mark.parametrize(("drone", "trip", "time"), [(2, 1, CHANGE_TIME), (1, 2, CHANGE_TIME), (1, 1, JOB_TIME)],
                         ids=["drone_differs", "trip_differs", "time_differs"])
def test_update_differing_from_the_event_is_refused(unapplied, drone, trip, time):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        _apply(unapplied, "assigned", drone, trip, 5, time=time)
    assert refused_code(caught.value) == "LEDGER_UPDATE_INVALID"


def test_update_changing_the_key_is_refused(unapplied):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        unapplied.execute("UPDATE ledger_state SET stretch_id = 2")
    assert refused_code(caught.value) == "LEDGER_UPDATE_INVALID"


def test_direct_update_without_any_event_is_refused(loaded):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        _apply(loaded, "assigned", 1, 1, 3)
    assert refused_code(caught.value) == "LEDGER_UPDATE_INVALID"


# --- E. L3 still in place --------------------------------------------------------------


def test_ledger_delete_still_refused(loaded):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        loaded.execute("DELETE FROM ledger_state")
    assert refused_code(caught.value) == "NO_DELETE"
    assert count(loaded, "ledger_state") == 1


# --- F. M1 / M4 / E5: missions --------------------------------------------------------


def _missions(connection):
    return connection.execute("SELECT drone_id, trip FROM missions ORDER BY drone_id, trip").fetchall()


def test_trips_run_1_2_3_per_drone_independently(loaded):
    insert_mission(loaded, drone_id=1, trip=2)
    insert_mission(loaded, drone_id=1, trip=3)
    insert_mission(loaded, drone_id=2, trip=2)
    assert _missions(loaded) == [(1, 1), (1, 2), (1, 3), (2, 1), (2, 2)]


def test_skipped_trip_number_is_refused(loaded):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        insert_mission(loaded, drone_id=1, trip=3)
    assert refused_code(caught.value) == "TRIP_NOT_NEXT"


def test_first_trip_of_a_new_drone_must_be_1(loaded):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        insert_mission(loaded, drone_id=3, trip=2)
    assert refused_code(caught.value) == "TRIP_NOT_NEXT"
    insert_mission(loaded, drone_id=3, trip=1)


def test_each_mission_gets_exactly_one_approval_event(loaded):
    mission_id = insert_mission(loaded, drone_id=1, trip=2, approved_utc=CHANGE_TIME)
    approvals = loaded.execute(
        "SELECT drone_id, trip, mission_id, time_utc, reason FROM events "
        "WHERE kind = 'mission_approved' AND mission_id = ?", (mission_id,)
    ).fetchall()
    assert approvals == [(1, 2, mission_id, CHANGE_TIME, "mission approved")]


@RECURSIVE
def test_mission_insert_undone_if_approval_fails_and_trip_is_reusable(db_path, recursive):
    connection = raw_connect(db_path, recursive_triggers=recursive)
    insert_job(connection)
    connection.execute(
        "CREATE TRIGGER test_force_fail BEFORE INSERT ON events WHEN NEW.kind = 'mission_approved' "
        "BEGIN SELECT RAISE(ABORT, 'AG:TEST_FORCED: forced failure'); END"
    )
    seq_before = max_seq(connection)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        insert_mission(connection, drone_id=1, trip=1)
    assert refused_code(caught.value) == "TEST_FORCED"
    assert count(connection, "missions") == 0
    assert max_seq(connection) == seq_before
    connection.execute("DROP TRIGGER test_force_fail")
    insert_mission(connection, drone_id=1, trip=1)  # the same trip number is still free
    assert _missions(connection) == [(1, 1)]


def test_second_approval_of_a_mission_is_refused(loaded):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        loaded.execute(
            "INSERT INTO events (job_id, seq, time_utc, kind, drone_id, trip, mission_id, reason) "
            "VALUES (1, ?, ?, 'mission_approved', 1, 1, 1, 'again')", (next_seq(loaded), JOB_TIME),
        )
    assert refused_code(caught.value) == "ALREADY_APPROVED"


def test_approval_must_match_its_mission(db_path):
    connection = raw_connect(db_path, recursive_triggers=True)
    connection.execute("DROP TRIGGER m_approved_event")  # test copy: mission without approval
    insert_job(connection)
    insert_mission(connection, drone_id=1, trip=1, mission_id=1)
    approve = (
        "INSERT INTO events (job_id, seq, time_utc, kind, drone_id, trip, mission_id, reason) "
        "VALUES (1, ?, ?, 'mission_approved', ?, ?, 1, 'approve')"
    )
    with pytest.raises(sqlite3.IntegrityError) as caught:
        connection.execute(approve, (next_seq(connection), JOB_TIME, 1, 2))  # wrong trip
    assert refused_code(caught.value) == "MISSION_MISMATCH"
    connection.execute(approve, (next_seq(connection), JOB_TIME, 1, 1))
    with pytest.raises(sqlite3.IntegrityError) as caught:
        connection.execute(approve, (next_seq(connection), JOB_TIME, 1, 1))
    assert refused_code(caught.value) == "ALREADY_APPROVED"


# --- G. REPLACE / IGNORE / UPSERT on the 5 unique rules opened in 1b (A2, A3, A7) ----

CONFLICT_FORMS = {
    "insert_or_replace": ("INSERT OR REPLACE", lambda target, update: ""),
    "replace_into": ("REPLACE", lambda target, update: ""),
    "insert_or_ignore": ("INSERT OR IGNORE", lambda target, update: ""),
    "on_conflict_do_nothing": ("INSERT", lambda target, update: f"ON CONFLICT ({target}) DO NOTHING"),
    "on_conflict_do_update": ("INSERT", lambda target, update: f"ON CONFLICT ({target}) DO UPDATE SET {update}"),
}


def _ledger_attempt(connection, verb, suffix):
    row = ledger(connection)  # identical values, so only the key rule is broken
    connection.execute(f"{verb} INTO ledger_state VALUES (?, ?, ?, ?, ?, ?, ?) {suffix}", row)


UNIQUE_RULES = {
    # name: (attempt, conflict target, update clause, (table, row selector), allowed codes)
    "stretches.(job_id, stretch_id)": (
        lambda c, verb, suffix: insert_stretch(c, stretch_id=1, start=1000.0, width_m=1.0, verb=verb, suffix=suffix),
        "job_id, stretch_id", "width_m = 1.0", ("stretches", "stretch_id = 1"), {"DUPLICATE_KEY"},
    ),
    "stretches.(job_id, start_chainage_m)": (
        lambda c, verb, suffix: insert_stretch(c, stretch_id=5, start=0.0, width_m=1.0, verb=verb, suffix=suffix),
        "job_id, start_chainage_m", "width_m = 1.0", ("stretches", "start_chainage_m = 0.0"), {"DUPLICATE_KEY"},
    ),
    "ledger_state.(job_id, stretch_id)": (
        _ledger_attempt,
        "job_id, stretch_id", "state = 'confirmed'", ("ledger_state", "stretch_id = 1"), {"DUPLICATE_KEY"},
    ),
    "missions.mission_id": (
        lambda c, verb, suffix: insert_mission(c, mission_id=1, drone_id=1, trip=2, verb=verb, suffix=suffix),
        "mission_id", "trip = 9", ("missions", "mission_id = 1"), {"DUPLICATE_KEY"},
    ),
    "missions.(job_id, drone_id, trip)": (
        lambda c, verb, suffix: insert_mission(c, drone_id=1, trip=1, verb=verb, suffix=suffix),
        "job_id, drone_id, trip", "approved_utc = 'attacker'", ("missions", "drone_id = 1 AND trip = 1"),
        # A repeated trip also breaks the next-trip rule; either refusal is correct.
        {"DUPLICATE_KEY", "TRIP_NOT_NEXT"},
    ),
}


@RECURSIVE
@pytest.mark.parametrize("form", list(CONFLICT_FORMS))
@pytest.mark.parametrize("rule", list(UNIQUE_RULES))
def test_conflicting_insert_is_refused_and_original_row_kept(db_path, rule, form, recursive):
    setup = raw_connect(db_path, recursive_triggers=True)
    insert_job(setup)
    insert_stretch(setup, loaded_utc=LOAD_TIME)
    insert_mission(setup, drone_id=1, trip=1, mission_id=1)
    setup.close()

    attempt, target, update, (table, where), codes = UNIQUE_RULES[rule]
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


def test_conflict_matrix_size():
    assert len(UNIQUE_RULES) * len(CONFLICT_FORMS) * 2 == 50


# --- H. (removed in stage 1c) --------------------------------------------------------
# The "stage 1c kinds still closed" checks were removed when stage 1c opened those
# kinds with their full rules (E6-E11), tested in test_store_stage1c.py.


# --- I. Schema state after 1b ------------------------------------------------------------


def test_stage_1b_database_opens_cleanly(tmp_path):
    handle = store.open_database(tmp_path / "brain.db", busy_timeout_ms=BUSY_TIMEOUT_MS)
    assert handle.writable and handle.findings == ()
    handle.close()


def test_stage_1b_trigger_set():
    added = {
        "s_key", "s_loaded_event", "e_load_stretch_exists", "e_load_once", "e_create_ledger_row",
        "e4_loaded", "e4_from_state", "e4_pair", "e4_continuity", "e4_mission", "e4_new_drone",
        "e_apply_state_change", "l_key", "l_insert_rules", "l_update_rules",
        "m_key", "m_trip_next", "m_approved_event", "e5_match", "e5_once",
    }
    assert added <= set(schema.TRIGGERS)
    for removed in ("interim_stretches_insert", "interim_missions_insert",
                    "interim_ledger_insert", "interim_ledger_update"):
        assert removed not in schema.TRIGGERS
    remaining_interim = {name for name in schema.TRIGGERS if name.startswith("interim_")}
    assert remaining_interim == set()  # stage 1c removed the last three (A7)


def test_generated_pair_list_matches_the_handbook():
    assert set(schema.ALLOWED_STATE_PAIRS) == HANDBOOK_ALLOWED