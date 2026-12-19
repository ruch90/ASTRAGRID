"""Stage 1c acceptance tests for F8c storage (rev 6 + errata A1-A10).

Stage 1c opens evidence, mission_windows and the six window/evidence link kinds.
Groups:
  A. Evidence row CHECKs (rev 6 + change 3)
  B. V1 / V2: one valid copy per record; duplicates point at it
  C. V3: corrections, including byte-for-byte raw_record (B-approved strengthening)
  D. Windows
  E. E6-E8: window links, relinks, unlinks
  F. E9-E11: evidence links and operator decisions
  G. Event shape for the six kinds
  H. REPLACE / IGNORE / UPSERT on the 4 unique rules opened in 1c (A2, A3)
  I. End of stage 1: no interim triggers, full trigger catalogue
"""

from __future__ import annotations

import sqlite3

import pytest

from app.brain import schema, store
from app.brain.tests.storage_helpers import (
    BUSY_TIMEOUT_MS,
    JOB_TIME,
    count,
    fetch_row,
    insert_evidence,
    insert_job,
    insert_mission,
    insert_window,
    logical_snapshot,
    raw_connect,
)

HASH_A, HASH_C, HASH_D = "a" * 64, "c" * 64, "d" * 64
REJECTED_RAW = b"\xff\xfe{\"type\": \"footage\"}\r\n"  # not valid UTF-8, Windows line ending


def refused_code(error: BaseException) -> str:
    message = str(error)
    assert message.startswith("AG:"), f"not a schema-rule refusal: {message}"
    return message[3:].split(":", 1)[0]


def next_seq(connection, job_id: int = 1) -> int:
    return connection.execute("SELECT coalesce(max(seq), 0) + 1 FROM events WHERE job_id = ?", (job_id,)).fetchone()[0]


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "brain.db"
    store.create_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    return path


@pytest.fixture
def base(db_path):
    """Job 1. Missions: 1 = drone 1 trip 1; 2 = drone 2 trip 1; 3 = drone 1 trip 2.
    Windows: 1 = drone 1; 2 = drone 2; 3 = drone 1.
    Evidence: 1 valid drone 1 (hash a); 2 rejected, no drone; 3 valid drone 2 (hash c)."""
    c = raw_connect(db_path, recursive_triggers=True)
    insert_job(c)
    insert_mission(c, drone_id=1, trip=1, mission_id=1)
    insert_mission(c, drone_id=2, trip=1, mission_id=2)
    insert_mission(c, drone_id=1, trip=2, mission_id=3)
    insert_window(c, window_id=1, drone_id=1)
    insert_window(c, window_id=2, drone_id=2)
    insert_window(c, window_id=3, drone_id=1)
    insert_evidence(c, evidence_id=1, drone_id=1, content_hash=HASH_A)
    insert_evidence(c, evidence_id=2, status="rejected", drone_id=None, content_hash=None, type_=None,
                    time_utc=None, lat=None, lon=None, raw=REJECTED_RAW, notes="drone_id missing")
    insert_evidence(c, evidence_id=3, drone_id=2, content_hash=HASH_C)
    return c


def window_event(c, kind, window, *, drone, mission=None, data_json=None):
    c.execute(
        "INSERT INTO events (job_id, seq, time_utc, kind, drone_id, mission_id, window_id, reason, data_json) "
        "VALUES (1, ?, ?, ?, ?, ?, ?, 'test', ?)",
        (next_seq(c), JOB_TIME, kind, drone, mission, window, data_json),
    )


def link(c, window, mission, drone):
    window_event(c, "window_linked", window, drone=drone, mission=mission)


def relink(c, window, mission, drone):
    window_event(c, "window_relinked_by_operator", window, drone=drone, mission=mission, data_json='{"previous": 0}')


def unlink(c, window, drone):
    window_event(c, "window_unlinked_by_operator", window, drone=drone)


def evidence_event(c, kind, evidence, *, drone, outcome, mission=None, window=None, reason="test"):
    c.execute(
        "INSERT INTO events (job_id, seq, time_utc, kind, drone_id, evidence_id, mission_id, window_id, "
        "link_outcome, reason) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (next_seq(c), JOB_TIME, kind, drone, evidence, mission, window, outcome, reason),
    )


def auto_matched(c, evidence, mission, window, drone=1):
    evidence_event(c, "evidence_linked", evidence, drone=drone, outcome="matched", mission=mission, window=window)


def auto_unassigned(c, evidence, drone=1):
    evidence_event(c, "evidence_linked", evidence, drone=drone, outcome="unassigned")


def operator_assign(c, evidence, mission, drone=1, window=None, reason="operator checked the footage"):
    evidence_event(c, "evidence_assigned_by_operator", evidence, drone=drone, outcome="operator_assigned",
                   mission=mission, window=window, reason=reason)


def operator_clear(c, evidence, drone=1):
    evidence_event(c, "evidence_cleared_by_operator", evidence, drone=drone, outcome="operator_cleared")


def expect_refusal(c, action, code=None):
    """Run action; it must be refused and change nothing. Returns the error."""
    before = logical_snapshot(c)
    with pytest.raises(sqlite3.IntegrityError) as caught:
        action()
    if code is not None:
        assert refused_code(caught.value) == code
    assert logical_snapshot(c) == before
    return caught.value


# --- A. Evidence row CHECKs ----------------------------------------------------------------

REJECTED_BASE = dict(status="rejected", drone_id=None, content_hash=None, type_=None, time_utc=None,
                     lat=None, lon=None, notes="bad record")

BAD_ROWS = {
    "valid_without_type": dict(type_=None),
    "valid_without_drone": dict(drone_id=None),
    "valid_without_time": dict(time_utc=None),
    "lat_without_lon": dict(lon=None),
    "lat_out_of_range": dict(lat=91.0),
    "lon_out_of_range": dict(lon=-181.0),
    "negative_duration": dict(duration_s=-1.0),
    "negative_waypoint": dict(waypoint=-1),
    "valid_without_hash": dict(content_hash=None),
    "hash_not_lower_hex": dict(content_hash="A" * 64),
    "hash_wrong_length": dict(content_hash="a" * 63),
    "valid_with_duplicate_of": dict(content_hash=HASH_D, duplicate_of=1),
    "unknown_status": dict(status="maybe", content_hash=HASH_D),
    "unknown_raw_form": dict(raw_form="other", content_hash=HASH_D),
    "corrected_form_without_target": dict(raw_form="corrected_from_rejected", content_hash=HASH_D, notes="x"),
    "rejected_with_hash": dict(REJECTED_BASE, content_hash=HASH_D),
    "rejected_without_notes": dict(REJECTED_BASE, notes=None),
    "rejected_blank_notes": dict(REJECTED_BASE, notes="   "),
}


@pytest.mark.parametrize("bad", list(BAD_ROWS))
def test_evidence_row_rules_refuse_bad_rows(base, bad):
    expect_refusal(base, lambda: insert_evidence(base, **BAD_ROWS[bad]))


def test_rejected_record_without_contract_fields_is_accepted(base):
    insert_evidence(base, **REJECTED_BASE)
    assert count(base, "evidence") == 4


def test_valid_record_without_gps_is_accepted(base):
    insert_evidence(base, content_hash=HASH_D, lat=None, lon=None)
    assert count(base, "evidence") == 4


# --- B. V1 / V2: one valid copy; duplicates point at it ------------------------------------


def test_duplicate_pointing_at_valid_original_is_accepted(base):
    new_id = insert_evidence(base, status="duplicate", duplicate_of=1, content_hash=HASH_A)
    assert fetch_row(base, "evidence", "evidence_id = ?", (new_id,))[12] == "duplicate"


@pytest.fixture
def with_duplicate(base):
    insert_evidence(base, evidence_id=4, status="duplicate", duplicate_of=1, content_hash=HASH_A)
    return base


@pytest.mark.parametrize(
    ("target", "content_hash"),
    [(4, HASH_A), (2, HASH_A), (3, HASH_A), (99, HASH_A), (50, HASH_A)],
    ids=["target_is_a_duplicate", "target_is_rejected", "target_has_other_hash", "target_missing", "target_is_itself"],
)
def test_duplicate_with_wrong_target_is_refused(with_duplicate, target, content_hash):
    expect_refusal(
        with_duplicate,
        lambda: insert_evidence(with_duplicate, evidence_id=50, status="duplicate", duplicate_of=target,
                                content_hash=content_hash),
        "DUPLICATE_TARGET_INVALID",
    )


def test_duplicate_cannot_point_into_another_job(base):
    insert_job(base, route_id="R-002")  # job 2
    insert_evidence(base, evidence_id=10, job_id=2, content_hash=HASH_D)
    expect_refusal(
        base, lambda: insert_evidence(base, status="duplicate", duplicate_of=10, content_hash=HASH_D),
        "DUPLICATE_TARGET_INVALID",
    )


def test_second_valid_copy_in_same_job_is_refused(base):
    expect_refusal(base, lambda: insert_evidence(base, content_hash=HASH_A), "DUPLICATE_KEY")


def test_same_hash_in_another_job_is_accepted(base):
    insert_job(base, route_id="R-002")
    insert_evidence(base, job_id=2, content_hash=HASH_A)
    assert count(base, "evidence") == 4


# --- C. V3: corrections, byte for byte -------------------------------------------------------


def correct(c, *, target=2, raw=REJECTED_RAW, notes="operator identified drone 1", drone=1, job_id=1,
            content_hash=HASH_D, raw_form="corrected_from_rejected", status="valid"):
    return insert_evidence(c, job_id=job_id, corrects=target, raw=raw, raw_form=raw_form, notes=notes,
                           drone_id=drone, content_hash=content_hash, status=status)


def test_correction_with_identical_bytes_is_accepted_and_usable(base):
    new_id = correct(base)
    row = base.execute(
        "SELECT validation_status, corrects_evidence_id, raw_form, raw_record, drone_id FROM evidence "
        "WHERE evidence_id = ?", (new_id,)
    ).fetchone()
    assert row == ("valid", 2, "corrected_from_rejected", REJECTED_RAW, 1)
    operator_assign(base, new_id, mission=1)  # the corrected row can now be used
    assert base.execute("SELECT count(*) FROM events WHERE evidence_id = ?", (new_id,)).fetchone()[0] == 1


@pytest.mark.parametrize(
    "different",
    [REJECTED_RAW.replace(b"\r\n", b"\n"), REJECTED_RAW[2:], REJECTED_RAW + b" ", b""],
    ids=["line_ending_changed", "byte_order_mark_removed", "trailing_space_added", "empty"],
)
def test_correction_with_different_bytes_is_refused(base, different):
    expect_refusal(base, lambda: correct(base, raw=different), "CORRECTION_BYTES_DIFFER")


def test_correction_of_a_valid_row_is_refused(base):
    expect_refusal(base, lambda: correct(base, target=1, raw=b'{"type": "position"}'), "CORRECTION_TARGET_INVALID")


def test_correction_of_another_jobs_row_is_refused(base):
    insert_job(base, route_id="R-002")
    insert_evidence(base, evidence_id=20, job_id=2, **REJECTED_BASE, raw=REJECTED_RAW)
    expect_refusal(base, lambda: correct(base, target=20), "CORRECTION_TARGET_INVALID")


def test_second_correction_of_the_same_row_is_refused(base):
    correct(base)
    expect_refusal(base, lambda: correct(base, content_hash="e" * 64), "DUPLICATE_KEY")


@pytest.mark.parametrize("notes", [None, "", "   "], ids=["no_reason", "empty_reason", "blank_reason"])
def test_correction_needs_a_reason(base, notes):
    expect_refusal(base, lambda: correct(base, notes=notes))


def test_correction_must_use_the_corrected_raw_form(base):
    expect_refusal(base, lambda: correct(base, raw_form="received_bytes"))


def test_correction_cannot_itself_be_rejected(base):
    expect_refusal(base, lambda: correct(base, status="rejected", content_hash=None, drone=None))


# --- D. Windows ------------------------------------------------------------------------------


def test_window_is_accepted(base):
    insert_window(base, drone_id=2, source="live")
    assert count(base, "mission_windows") == 4


# --- E. E6-E8: window links ---------------------------------------------------------------


def current_mission(c, window):
    return c.execute(
        "SELECT mission_id FROM events WHERE window_id = ? AND kind IN "
        "('window_linked', 'window_relinked_by_operator', 'window_unlinked_by_operator') "
        "ORDER BY seq DESC LIMIT 1", (window,)
    ).fetchone()[0]


def test_window_link_is_accepted_once(base):
    link(base, window=1, mission=1, drone=1)
    assert current_mission(base, 1) == 1
    expect_refusal(base, lambda: link(base, window=1, mission=3, drone=1), "WINDOW_ALREADY_LINKED")


@pytest.mark.parametrize(
    ("window", "mission", "drone"),
    [(1, 1, 2), (1, 2, 1), (2, 1, 1)],
    ids=["event_drone_differs", "mission_drone_differs", "window_drone_differs"],
)
def test_window_link_drone_mismatch_is_refused(base, window, mission, drone):
    expect_refusal(base, lambda: link(base, window=window, mission=mission, drone=drone), "DRONE_MISMATCH")


def test_relink_needs_an_earlier_link(base):
    expect_refusal(base, lambda: relink(base, window=1, mission=3, drone=1), "WINDOW_NOT_LINKED")


def test_relink_to_the_same_mission_is_refused(base):
    link(base, window=1, mission=1, drone=1)
    expect_refusal(base, lambda: relink(base, window=1, mission=1, drone=1), "SAME_MISSION")


def test_relink_changes_the_current_mission(base):
    link(base, window=1, mission=1, drone=1)
    relink(base, window=1, mission=3, drone=1)
    assert current_mission(base, 1) == 3


def test_relink_to_another_drones_mission_is_refused(base):
    link(base, window=1, mission=1, drone=1)
    expect_refusal(base, lambda: relink(base, window=1, mission=2, drone=1), "DRONE_MISMATCH")


def test_unlink_and_relink_after_unlink(base):
    expect_refusal(base, lambda: unlink(base, window=1, drone=1), "WINDOW_NOT_LINKED")
    link(base, window=1, mission=1, drone=1)
    unlink(base, window=1, drone=1)
    assert current_mission(base, 1) is None
    expect_refusal(base, lambda: unlink(base, window=1, drone=1), "WINDOW_NOT_LINKED")
    relink(base, window=1, mission=1, drone=1)  # from "no mission" to mission 1 is a change
    assert current_mission(base, 1) == 1


def test_unlink_drone_mismatch_is_refused(base):
    link(base, window=1, mission=1, drone=1)
    expect_refusal(base, lambda: unlink(base, window=1, drone=2), "DRONE_MISMATCH")


# --- F. E9-E11: evidence links ----------------------------------------------------------


@pytest.fixture
def linked(base):
    link(base, window=1, mission=1, drone=1)
    link(base, window=2, mission=2, drone=2)
    return base


def latest_link(c, evidence):
    return c.execute(
        "SELECT kind, link_outcome, mission_id FROM events WHERE evidence_id = ? ORDER BY seq DESC LIMIT 1",
        (evidence,),
    ).fetchone()


def test_automatic_matched_and_unassigned_links_are_accepted(linked):
    auto_unassigned(linked, evidence=1)
    auto_matched(linked, evidence=1, mission=1, window=1)  # an automatic re-check may follow an automatic link
    assert latest_link(linked, 1) == ("evidence_linked", "matched", 1)


@pytest.fixture
def with_duplicate_evidence(linked):
    insert_evidence(linked, evidence_id=4, status="duplicate", duplicate_of=1, content_hash=HASH_A)
    # Rejected row that still names drone 1, so only the validity rule can refuse
    # (evidence 2 has no drone, so the drone rule would refuse it as well).
    insert_evidence(linked, evidence_id=5, **dict(REJECTED_BASE, drone_id=1), raw=b"bad row")
    return linked


def test_rejected_evidence_without_drone_is_also_refused(with_duplicate_evidence):
    error = expect_refusal(with_duplicate_evidence, lambda: auto_unassigned(with_duplicate_evidence, evidence=2))
    assert refused_code(error) in {"EVIDENCE_NOT_VALID", "DRONE_MISMATCH"}


@pytest.mark.parametrize("evidence", [5, 4], ids=["rejected", "duplicate"])
@pytest.mark.parametrize("action", ["auto_unassigned", "operator_assign", "operator_clear"])
def test_only_valid_evidence_can_be_linked(with_duplicate_evidence, evidence, action):
    c = with_duplicate_evidence
    do = {
        "auto_unassigned": lambda: auto_unassigned(c, evidence=evidence),
        "operator_assign": lambda: operator_assign(c, evidence=evidence, mission=1),
        "operator_clear": lambda: operator_clear(c, evidence=evidence),
    }[action]
    expect_refusal(c, do, "EVIDENCE_NOT_VALID")


@pytest.mark.parametrize("action", ["auto_unassigned", "operator_assign", "operator_clear"])
def test_event_drone_must_be_evidence_drone(linked, action):
    do = {
        "auto_unassigned": lambda: auto_unassigned(linked, evidence=1, drone=2),
        "operator_assign": lambda: operator_assign(linked, evidence=1, mission=2, drone=2),
        "operator_clear": lambda: operator_clear(linked, evidence=1, drone=2),
    }[action]
    expect_refusal(linked, do, "DRONE_MISMATCH")


def test_matched_link_with_another_drones_window_is_refused(linked):
    expect_refusal(linked, lambda: auto_matched(linked, evidence=1, mission=2, window=2, drone=1), "DRONE_MISMATCH")


def test_matched_link_must_name_the_windows_current_mission(linked):
    relink(linked, window=1, mission=3, drone=1)
    expect_refusal(linked, lambda: auto_matched(linked, evidence=1, mission=1, window=1), "WINDOW_MISSION_MISMATCH")
    auto_matched(linked, evidence=1, mission=3, window=1)
    assert latest_link(linked, 1) == ("evidence_linked", "matched", 3)


def test_matched_link_with_unlinked_window_is_refused(linked):
    unlink(linked, window=1, drone=1)
    expect_refusal(linked, lambda: auto_matched(linked, evidence=1, mission=1, window=1), "WINDOW_MISSION_MISMATCH")


def test_matched_link_with_never_linked_window_is_refused(linked):
    expect_refusal(linked, lambda: auto_matched(linked, evidence=1, mission=1, window=3), "WINDOW_MISSION_MISMATCH")


@pytest.mark.parametrize("decision", ["assign", "clear"])
def test_automatic_link_after_operator_decision_is_refused(linked, decision):
    auto_matched(linked, evidence=1, mission=1, window=1)
    if decision == "assign":
        operator_assign(linked, evidence=1, mission=3)  # operator after automatic: accepted
    else:
        operator_clear(linked, evidence=1)
    expect_refusal(linked, lambda: auto_unassigned(linked, evidence=1), "OPERATOR_DECIDED")
    expect_refusal(linked, lambda: auto_matched(linked, evidence=1, mission=1, window=1), "OPERATOR_DECIDED")


def test_operator_can_change_their_decision(linked):
    operator_assign(linked, evidence=1, mission=1)
    operator_assign(linked, evidence=1, mission=3, reason="second look: trip 2")
    operator_clear(linked, evidence=1)
    kinds = [row[0] for row in linked.execute("SELECT kind FROM events WHERE evidence_id = 1 ORDER BY seq")]
    assert kinds == ["evidence_assigned_by_operator"] * 2 + ["evidence_cleared_by_operator"]


def test_operator_assignment_needs_no_window(linked):
    operator_assign(linked, evidence=1, mission=3)  # mission 3 has no window at all
    assert latest_link(linked, 1) == ("evidence_assigned_by_operator", "operator_assigned", 3)


def test_operator_assignment_to_another_drones_mission_is_refused(linked):
    expect_refusal(linked, lambda: operator_assign(linked, evidence=1, mission=2, drone=1), "DRONE_MISMATCH")


def test_operator_assignment_naming_another_drones_window_is_refused(linked):
    expect_refusal(linked, lambda: operator_assign(linked, evidence=1, mission=1, window=2), "DRONE_MISMATCH")


@pytest.mark.parametrize("reason", ["", "   "], ids=["empty", "blank"])
def test_operator_assignment_needs_a_reason(linked, reason):
    expect_refusal(linked, lambda: operator_assign(linked, evidence=1, mission=1, reason=reason))


# --- G. Event shape for the six kinds ----------------------------------------------------


def _raw_event(c, **cols):
    values = {"job_id": 1, "seq": next_seq(c), "time_utc": JOB_TIME, "reason": "shape test", **cols}
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    c.execute(f"INSERT INTO events ({names}) VALUES ({marks})", tuple(values.values()))


SHAPE_VIOLATIONS = {
    "window_linked_without_window": dict(kind="window_linked", drone_id=1, mission_id=1),
    "relink_without_data_json": dict(kind="window_relinked_by_operator", drone_id=1, mission_id=3, window_id=1),
    "unlink_with_mission": dict(kind="window_unlinked_by_operator", drone_id=1, mission_id=1, window_id=1),
    "matched_without_window": dict(kind="evidence_linked", drone_id=1, evidence_id=1, mission_id=1,
                                   link_outcome="matched"),
    "unassigned_with_mission": dict(kind="evidence_linked", drone_id=1, evidence_id=1, mission_id=1,
                                    link_outcome="unassigned"),
    "assign_with_wrong_outcome": dict(kind="evidence_assigned_by_operator", drone_id=1, evidence_id=1,
                                      mission_id=1, link_outcome="matched"),
    "clear_with_mission": dict(kind="evidence_cleared_by_operator", drone_id=1, evidence_id=1, mission_id=1,
                               link_outcome="operator_cleared"),
    "link_with_stretch": dict(kind="evidence_linked", drone_id=1, evidence_id=1, link_outcome="unassigned",
                              stretch_id=1),
}


@pytest.mark.parametrize("case", list(SHAPE_VIOLATIONS))
def test_event_shape_is_enforced_for_link_kinds(linked, case):
    expect_refusal(linked, lambda: _raw_event(linked, **SHAPE_VIOLATIONS[case]))


# --- H. REPLACE / IGNORE / UPSERT on the 4 unique rules opened in 1c --------------------------

CONFLICT_FORMS = {
    "insert_or_replace": ("INSERT OR REPLACE", lambda target, update: ""),
    "replace_into": ("REPLACE", lambda target, update: ""),
    "insert_or_ignore": ("INSERT OR IGNORE", lambda target, update: ""),
    "on_conflict_do_nothing": ("INSERT", lambda target, update: f"ON CONFLICT {target} DO NOTHING"),
    "on_conflict_do_update": ("INSERT", lambda target, update: f"ON CONFLICT {target} DO UPDATE SET {update}"),
}

UNIQUE_RULES = {
    # name: (attempt, conflict target, update clause, (table, row selector))
    "evidence.evidence_id": (
        lambda c, verb, suffix: insert_evidence(c, evidence_id=1, content_hash=HASH_D, verb=verb, suffix=suffix),
        "(evidence_id)", "file = 'attacker'", ("evidence", "evidence_id = 1"),
    ),
    "evidence.one_valid_per_hash": (
        lambda c, verb, suffix: insert_evidence(c, content_hash=HASH_A, verb=verb, suffix=suffix),
        "(job_id, content_hash) WHERE validation_status = 'valid'", "file = 'attacker'",
        ("evidence", "evidence_id = 1"),
    ),
    "evidence.one_correction_per_rejected_row": (
        lambda c, verb, suffix: insert_evidence(c, corrects=2, raw=REJECTED_RAW, raw_form="corrected_from_rejected",
                                                notes="second correction", content_hash="e" * 64,
                                                verb=verb, suffix=suffix),
        "(job_id, corrects_evidence_id) WHERE corrects_evidence_id IS NOT NULL", "file = 'attacker'",
        ("evidence", "corrects_evidence_id = 2"),
    ),
    "mission_windows.window_id": (
        lambda c, verb, suffix: insert_window(c, window_id=1, drone_id=2, source="live", verb=verb, suffix=suffix),
        "(window_id)", "source = 'attacker'", ("mission_windows", "window_id = 1"),
    ),
}


@pytest.mark.parametrize("recursive", [True, False], ids=["recursive_on", "recursive_off"])
@pytest.mark.parametrize("form", list(CONFLICT_FORMS))
@pytest.mark.parametrize("rule", list(UNIQUE_RULES))
def test_conflicting_insert_is_refused_and_original_row_kept(db_path, rule, form, recursive):
    setup = raw_connect(db_path, recursive_triggers=True)
    insert_job(setup)
    insert_mission(setup, drone_id=1, trip=1, mission_id=1)
    insert_window(setup, window_id=1, drone_id=1)
    insert_evidence(setup, evidence_id=1, content_hash=HASH_A)
    insert_evidence(setup, evidence_id=2, **REJECTED_BASE, raw=REJECTED_RAW)
    insert_evidence(setup, evidence_id=3, corrects=2, raw=REJECTED_RAW, raw_form="corrected_from_rejected",
                    notes="first correction", content_hash=HASH_C)
    setup.close()

    attempt, target, update, (table, where) = UNIQUE_RULES[rule]
    connection = raw_connect(db_path, recursive_triggers=recursive)
    original = fetch_row(connection, table, where)
    assert original is not None
    rows_before = count(connection, table)
    snapshot_before = logical_snapshot(connection)

    verb, suffix_for = CONFLICT_FORMS[form]
    with pytest.raises(sqlite3.IntegrityError) as caught:
        attempt(connection, verb, suffix_for(target, update))

    assert refused_code(caught.value) == "DUPLICATE_KEY"
    assert fetch_row(connection, table, where) == original
    assert count(connection, table) == rows_before
    assert logical_snapshot(connection) == snapshot_before


def test_conflict_matrix_size_and_total_unique_rules():
    assert len(UNIQUE_RULES) * len(CONFLICT_FORMS) * 2 == 40
    # 3 rules in stage 1a + 5 in 1b + 4 here = the 12 unique rules of errata A2.
    assert 3 + 5 + len(UNIQUE_RULES) == 12


# --- I. End of stage 1 -----------------------------------------------------------------------

REV6_CATALOGUE_PLUS_J4_S4_M4 = {
    # common protections (change 1) and L3
    "j_no_update", "j_no_delete", "s_no_update", "s_no_delete", "e_no_update", "e_no_delete",
    "v_no_update", "v_no_delete", "m_no_update", "m_no_delete", "w_no_update", "w_no_delete", "l_no_delete",
    # key checks (A2)
    "j_key", "s_key", "e_key", "l_key", "v_key", "m_key", "w_key",
    # events: E1, E2, E3, E4, E5, E6-E11, E12, E13
    "e_seq_next", "e_first_event", "e_load_stretch_exists", "e_load_once",
    "e4_loaded", "e4_from_state", "e4_pair", "e4_continuity", "e4_mission", "e4_new_drone",
    "e5_match", "e5_once", "e6_once", "e6_drones", "e7_linked_before", "e7_new_mission", "e7_drones",
    "e8_linked", "e8_drones", "e9_11_valid", "e9_11_drone", "e9_operator", "e9_matched_drones",
    "e9_window_mission", "e10_drones", "e_create_ledger_row", "e_apply_state_change",
    # ledger L1, L2; missions M1; evidence V2, V3 (+ byte rule)
    "l_insert_rules", "l_update_rules", "m_trip_next", "v_duplicate_target", "v_correction_target",
    "v_correction_bytes",
    # generated-history triggers J4, S4, M4 (A1, A9, A8)
    "j_created_event", "s_loaded_event", "m_approved_event",
}


def test_no_interim_triggers_remain_and_trigger_set_is_complete():
    assert [name for name in schema.TRIGGERS if name.startswith("interim_")] == []
    assert not any("NOT_YET_ENABLED" in sql for sql in schema.TRIGGERS.values())
    assert set(schema.TRIGGERS) == REV6_CATALOGUE_PLUS_J4_S4_M4 | {"d_key", "d_no_update", "d_no_delete"}


def test_fresh_stage_1c_database_opens_writable_and_clean(tmp_path):
    handle = store.open_database(tmp_path / "brain.db", busy_timeout_ms=BUSY_TIMEOUT_MS)
    assert handle.writable and handle.findings == ()
    assert store.full_integrity_check(handle.connection) == ["ok"]
    handle.close()


def test_populated_database_passes_the_opening_checks(base):
    """A database filled through the normal rules opens writable with no findings."""
    path = base.execute("PRAGMA database_list").fetchone()[2]
    base.close()
    handle = store.open_database(path, busy_timeout_ms=BUSY_TIMEOUT_MS)
    assert handle.writable and handle.findings == ()
    handle.close()
