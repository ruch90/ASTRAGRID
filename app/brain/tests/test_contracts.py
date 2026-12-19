"""Tests for app/brain/contracts.py (feature F8b: stretch records).

Groups:
  1. valid records
  2. missing and unknown fields
  3. incorrect types
  4. invalid coordinates
  5. invalid values
  6. the whole set (validate_stretch_records)
"""

from __future__ import annotations

import json
import math
import random

import pytest

from app.brain.contracts import (
    STRETCH_RECORD_FIELDS,
    DRONE_UPDATE_FIELDS,
    DroneUpdate,
    parse_drone_update,
    Stretch,
    parse_stretch_record,
    validate_stretch_records,
)
from app.brain.errors import BrainError, ContractError, StretchSetError
from app.brain.states import StretchState
from app.brain.tests.fake_data import build_stretch_records

HANDBOOK_FIELDS = [
    "stretch_id",
    "start_chainage_m",
    "end_chainage_m",
    "centreline_points",
    "width_m",
    "state",
    "drone_id",
    "trip",
]


# --- 1. Valid records ----------------------------------------------------------


def test_field_names_match_the_handbook_exactly():
    assert list(STRETCH_RECORD_FIELDS) == HANDBOOK_FIELDS


def test_valid_record_becomes_a_stretch(one_record):
    stretch = parse_stretch_record(one_record)
    assert isinstance(stretch, Stretch)
    assert stretch.stretch_id == 1
    assert stretch.start_chainage_m == 0.0
    assert stretch.end_chainage_m == 500.0
    assert stretch.length_m == 500.0
    assert stretch.width_m == 40.0
    assert stretch.state is StretchState.PLANNED
    assert stretch.drone_id is None
    assert stretch.trip is None
    assert len(stretch.centreline_points) == 3
    assert stretch.centreline_points[0] == (19.076, 72.8777)


def test_whole_numbers_are_accepted_for_metre_fields(one_record):
    one_record["end_chainage_m"] = 500  # int, not float
    one_record["width_m"] = 40
    stretch = parse_stretch_record(one_record)
    assert stretch.end_chainage_m == 500.0
    assert isinstance(stretch.end_chainage_m, float)


def test_stretch_cannot_be_edited_after_creation(one_record):
    stretch = parse_stretch_record(one_record)
    with pytest.raises(AttributeError):
        stretch.state = StretchState.CONFIRMED  # type: ignore[misc]


def test_centreline_is_immutable_and_independent_of_the_input(one_record):
    stretch = parse_stretch_record(one_record)

    # Stored as a tuple of (lat, lon) tuples, so nothing inside can be edited.
    assert isinstance(stretch.centreline_points, tuple)
    assert all(isinstance(point, tuple) for point in stretch.centreline_points)
    with pytest.raises(TypeError):
        stretch.centreline_points[0] = (0.0, 0.0)  # type: ignore[index]
    with pytest.raises(TypeError):
        stretch.centreline_points[0][0] = 0.0  # type: ignore[index]

    # Changing the caller's original record afterwards must not reach the Stretch.
    original_points = stretch.centreline_points
    one_record["centreline_points"][0][0] = 0.0
    one_record["centreline_points"].append([1.0, 1.0])
    assert stretch.centreline_points == original_points
    assert stretch.centreline_points[0] == (19.076, 72.8777)
    assert len(stretch.centreline_points) == 3


def test_to_record_round_trip_gives_back_the_contract_shape(one_record):
    stretch = parse_stretch_record(one_record)
    assert stretch.to_record() == one_record
    assert list(stretch.to_record()) == HANDBOOK_FIELDS


def test_record_that_passed_through_json_is_accepted(one_record):
    """C will send JSON; lists and null must parse the same as Python values."""
    from_json = json.loads(json.dumps(one_record))
    assert parse_stretch_record(from_json) == parse_stretch_record(one_record)


@pytest.mark.parametrize("drone_id", [0, 1, 2, 3, 255])
def test_record_in_a_later_state_may_carry_drone_and_trip(one_record, drone_id):
    """A single record (e.g. read back from the ledger) may be in any valid state."""
    one_record.update(state="assigned", drone_id=drone_id, trip=1)
    stretch = parse_stretch_record(one_record)
    assert stretch.state is StretchState.ASSIGNED
    assert stretch.drone_id == drone_id
    assert stretch.trip == 1


# --- 2. Missing and unknown fields -----------------------------------------------


@pytest.mark.parametrize("field", HANDBOOK_FIELDS)
def test_each_missing_field_is_rejected(one_record, field):
    del one_record[field]
    with pytest.raises(ContractError, match=f"missing field\\(s\\): {field}"):
        parse_stretch_record(one_record)


def test_all_missing_fields_are_listed_together(one_record):
    del one_record["width_m"]
    del one_record["trip"]
    with pytest.raises(ContractError, match="missing field\\(s\\): width_m, trip"):
        parse_stretch_record(one_record)


@pytest.mark.parametrize(
    ("wrong_name", "right_name"),
    [
        ("start_chainage", "start_chainage_m"),
        ("stretchId", "stretch_id"),
        ("centerline_points", "centreline_points"),  # US spelling
    ],
)
def test_misspelt_field_name_is_rejected_not_ignored(one_record, wrong_name, right_name):
    one_record[wrong_name] = one_record.pop(right_name)
    with pytest.raises(ContractError, match="missing field"):
        parse_stretch_record(one_record)


def test_extra_field_is_rejected(one_record):
    one_record["colour"] = "grey"
    with pytest.raises(ContractError, match="unknown field\\(s\\): colour"):
        parse_stretch_record(one_record)


@pytest.mark.parametrize("not_a_record", [None, "stretch 1", 42, ["stretch_id", 1]])
def test_record_that_is_not_an_object_is_rejected(not_a_record):
    with pytest.raises(ContractError, match="must be an object"):
        parse_stretch_record(not_a_record)


# --- 3. Incorrect types -------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("stretch_id", "1"),
        ("stretch_id", 1.0),
        ("stretch_id", True),
        ("stretch_id", None),
        ("start_chainage_m", "0"),
        ("start_chainage_m", None),
        ("start_chainage_m", False),
        ("end_chainage_m", "500"),
        ("end_chainage_m", [500]),
        ("width_m", "40"),
        ("width_m", None),
        ("width_m", True),
        ("centreline_points", "19.07,72.87;19.08,72.87"),
        ("centreline_points", {"lat": 19.07, "lon": 72.87}),
        ("centreline_points", None),
        ("state", 3),
        ("state", None),
        ("drone_id", 1.5),
        ("drone_id", True),
        ("drone_id", ["drone-1"]),
        ("drone_id", "2"),  # a number written as text
        ("drone_id", "drone-2"),  # a readable name, not the MAVLink system ID
        ("drone_id", ""),
        ("trip", "1"),
        ("trip", 1.0),
        ("trip", True),
    ],
)
def test_wrong_type_is_rejected(one_record, field, bad_value):
    one_record[field] = bad_value
    with pytest.raises(ContractError) as caught:
        parse_stretch_record(one_record)
    assert caught.value.field == field


# --- 4. Invalid coordinates -------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_point", "expected"),
    [
        ([91.0, 72.8777], "latitude must be between -90 and 90"),
        ([-90.5, 72.8777], "latitude must be between -90 and 90"),
        ([19.07, 180.1], "longitude must be between -180 and 180"),
        ([19.07, -181.0], "longitude must be between -180 and 180"),
        ([math.nan, 72.8777], "finite number"),
        ([19.07, math.inf], "finite number"),
        (["19.07", 72.8777], "must be a number"),
        ([19.07, None], "must be a number"),
        ([19.07], "must be a \\[latitude, longitude\\] pair"),
        ([19.07, 72.87, 10.0], "must be a \\[latitude, longitude\\] pair"),
        ("19.07,72.87", "must be a \\[latitude, longitude\\] pair"),
        ({"lat": 19.07, "lon": 72.87}, "must be a \\[latitude, longitude\\] pair"),
        (range(2), "must be a \\[latitude, longitude\\] pair"),
        (bytearray([19, 72]), "must be a \\[latitude, longitude\\] pair"),
    ],
)
def test_invalid_point_is_rejected(one_record, bad_point, expected):
    one_record["centreline_points"][1] = bad_point
    with pytest.raises(ContractError, match=expected) as caught:
        parse_stretch_record(one_record)
    assert caught.value.field.startswith("centreline_points[1]")


@pytest.mark.parametrize("points", [[], [[19.076, 72.8777]]])
def test_fewer_than_two_points_is_rejected(one_record, points):
    one_record["centreline_points"] = points
    with pytest.raises(ContractError, match="at least 2 points"):
        parse_stretch_record(one_record)


def test_range_as_the_point_collection_is_rejected_as_a_whole(one_record):
    one_record["centreline_points"] = range(3)
    with pytest.raises(ContractError, match="must be a list or tuple of") as caught:
        parse_stretch_record(one_record)
    assert caught.value.field == "centreline_points"


def test_tuple_of_tuples_parses_the_same_as_lists(one_record):
    as_tuples = dict(one_record)
    as_tuples["centreline_points"] = tuple(tuple(point) for point in one_record["centreline_points"])
    assert parse_stretch_record(as_tuples) == parse_stretch_record(one_record)


def test_coordinate_limits_themselves_are_valid(one_record):
    one_record["centreline_points"] = [[-90.0, -180.0], [90.0, 180.0]]
    assert parse_stretch_record(one_record).centreline_points == ((-90.0, -180.0), (90.0, 180.0))


# --- 5. Invalid values ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "field", "expected"),
    [
        ({"start_chainage_m": -1.0}, "start_chainage_m", "must be 0 or more"),
        ({"end_chainage_m": 0.0}, "end_chainage_m", "must be greater than start_chainage_m"),
        ({"start_chainage_m": 500.0, "end_chainage_m": 500.0}, "end_chainage_m", "greater than"),
        ({"start_chainage_m": 600.0, "end_chainage_m": 500.0}, "end_chainage_m", "greater than"),
        ({"start_chainage_m": math.nan}, "start_chainage_m", "finite number"),
        ({"end_chainage_m": math.inf}, "end_chainage_m", "finite number"),
        ({"width_m": 0.0}, "width_m", "must be greater than 0"),
        ({"width_m": -40.0}, "width_m", "must be greater than 0"),
        ({"stretch_id": 0}, "stretch_id", "must be 1 or more, got 0"),
        ({"stretch_id": -1}, "stretch_id", "must be 1 or more"),
        ({"state": "assigned", "drone_id": 1, "trip": 0}, "trip", "must be 1 or more, got 0"),
        ({"trip": -1}, "trip", "must be 1 or more"),
        ({"drone_id": -1}, "drone_id", "must be 0 or more, got -1"),
        ({"state": "done"}, "state", "Unknown ledger state 'done'"),
        ({"state": "Planned"}, "state", "Unknown ledger state 'Planned'"),
        ({"state": "not sure"}, "state", "Unknown ledger state"),
    ],
)
def test_invalid_value_is_rejected(one_record, changes, field, expected):
    one_record.update(changes)
    with pytest.raises(ContractError, match=expected) as caught:
        parse_stretch_record(one_record)
    assert caught.value.field == field


def test_lowest_allowed_ids_are_accepted(one_record):
    """Boundaries: stretch_id 1, trip 1 and drone_id 0 are the smallest valid values."""
    one_record.update(stretch_id=1, state="assigned", drone_id=0, trip=1)
    stretch = parse_stretch_record(one_record)
    assert (stretch.stretch_id, stretch.drone_id, stretch.trip) == (1, 0, 1)


def test_drone_id_text_error_explains_the_rule(one_record):
    one_record.update(state="assigned", drone_id="drone-2", trip=1)
    with pytest.raises(ContractError) as caught:
        parse_stretch_record(one_record)
    assert caught.value.problem == (
        "must be null or a whole number (MAVLink system ID), got str 'drone-2'."
    )


HUGE_INTEGER = 10**400  # what json.loads returns for a 401-digit number; too big for a float


@pytest.mark.parametrize("field", ["start_chainage_m", "end_chainage_m", "width_m"])
def test_oversized_integer_is_a_contract_error_not_a_crash(one_record, field):
    one_record[field] = HUGE_INTEGER
    with pytest.raises(ContractError, match="too large to be a valid number") as caught:
        parse_stretch_record(one_record)
    assert caught.value.field == field


@pytest.mark.parametrize(("position", "name"), [(0, "latitude"), (1, "longitude")])
def test_oversized_integer_coordinate_is_a_contract_error(one_record, position, name):
    one_record["centreline_points"][0][position] = HUGE_INTEGER
    with pytest.raises(ContractError, match="too large to be a valid number") as caught:
        parse_stretch_record(one_record)
    assert caught.value.field == f"centreline_points[0] {name}"


def test_error_message_names_record_field_and_problem(one_record):
    one_record["width_m"] = -5
    with pytest.raises(ContractError) as caught:
        parse_stretch_record(one_record, index=3)
    assert str(caught.value) == (
        "Invalid stretch record #3 (stretch_id 1), field 'width_m': "
        "must be greater than 0, got -5.0."
    )


def test_contract_errors_are_brain_errors():
    assert issubclass(ContractError, BrainError)
    assert issubclass(StretchSetError, BrainError)
    assert issubclass(ContractError, ValueError)


# --- 6. The whole set: validate_stretch_records ----------------------------------


def test_valid_12km_route_gives_24_stretches(stretch_records):
    stretches = validate_stretch_records(stretch_records)
    assert len(stretches) == 24
    assert [s.stretch_id for s in stretches] == list(range(1, 25))
    assert sum(s.length_m for s in stretches) == 12_000.0
    assert all(s.state is StretchState.PLANNED for s in stretches)
    assert isinstance(stretches, tuple)


def test_shorter_last_stretch_is_accepted():
    records = build_stretch_records(route_length_m=12_200.0)
    stretches = validate_stretch_records(records)
    assert len(stretches) == 25
    assert stretches[-1].length_m == 200.0
    assert sum(s.length_m for s in stretches) == 12_200.0


def test_single_stretch_route_is_accepted():
    stretches = validate_stretch_records(build_stretch_records(route_length_m=300.0))
    assert len(stretches) == 1


def test_records_in_any_order_come_back_sorted_by_chainage(stretch_records):
    shuffled = stretch_records[:]
    random.Random(7).shuffle(shuffled)
    stretches = validate_stretch_records(shuffled)
    assert [s.start_chainage_m for s in stretches] == [i * 500.0 for i in range(24)]


def test_input_list_is_not_modified(stretch_records):
    before = json.dumps(stretch_records)
    validate_stretch_records(stretch_records)
    assert json.dumps(stretch_records) == before


@pytest.mark.parametrize("not_a_list", [None, "records", {"stretch_id": 1}, 24, range(3)])
def test_set_that_is_not_a_list_is_rejected(not_a_list):
    with pytest.raises(StretchSetError, match="must be a list or tuple"):
        validate_stretch_records(not_a_list)


def test_tuple_of_records_is_accepted_like_a_list(stretch_records):
    assert validate_stretch_records(tuple(stretch_records)) == validate_stretch_records(stretch_records)


def test_empty_set_is_rejected():
    with pytest.raises(StretchSetError, match="empty"):
        validate_stretch_records([])


def test_one_bad_record_rejects_the_whole_set_and_says_which(stretch_records):
    stretch_records[5]["width_m"] = "40"
    with pytest.raises(ContractError, match="stretch record #5 \\(stretch_id 6\\)"):
        validate_stretch_records(stretch_records)


@pytest.mark.parametrize("state", ["assigned", "in_progress", "confirmed", "not_sure", "refly_needed", "reassigned"])
def test_new_job_stretches_must_be_planned(stretch_records, state):
    """Loading must never be a back door to 'confirmed' or any later state."""
    stretch_records[2]["state"] = state
    with pytest.raises(ContractError, match="must be 'planned'") as caught:
        validate_stretch_records(stretch_records)
    assert caught.value.field == "state"


def test_new_job_stretch_must_have_no_drone(stretch_records):
    stretch_records[2]["drone_id"] = 1
    with pytest.raises(ContractError, match="drone_id.*must be null"):
        validate_stretch_records(stretch_records)


def test_new_job_stretch_must_have_no_trip(stretch_records):
    stretch_records[2]["trip"] = 1
    with pytest.raises(ContractError, match="trip.*must be null"):
        validate_stretch_records(stretch_records)


def test_duplicate_stretch_id_is_rejected(stretch_records):
    stretch_records[10]["stretch_id"] = 4
    with pytest.raises(StretchSetError, match="Duplicate stretch_id\\(s\\): 4"):
        validate_stretch_records(stretch_records)


def test_gap_between_stretches_is_rejected(stretch_records):
    del stretch_records[7]  # removes 3500-4000 m
    with pytest.raises(StretchSetError, match="Gap in the route.*3500.0 m.*4000.0 m"):
        validate_stretch_records(stretch_records)


def test_overlap_between_stretches_is_rejected(stretch_records):
    stretch_records[8]["start_chainage_m"] = 3900.0  # previous ends at 4000
    with pytest.raises(StretchSetError, match="Overlap in the route"):
        validate_stretch_records(stretch_records)


def test_route_must_start_at_chainage_zero(stretch_records):
    del stretch_records[0]
    with pytest.raises(StretchSetError, match="must start at 0 m"):
        validate_stretch_records(stretch_records)


def test_tiny_floating_point_gap_is_still_a_gap(stretch_records):
    """No tolerance yet: any tolerance must come from settings (open point)."""
    stretch_records[8]["start_chainage_m"] = 4000.000001
    with pytest.raises(StretchSetError, match="Gap"):
        validate_stretch_records(stretch_records)

# --- 7. Drone update contract -------------------------------------------------


def valid_drone_update():
    return {
        "drone_id": 0,
        "health": "fine",
        "battery_percent": 85,
        "lat": 19.076,
        "lon": 72.8777,
        "alt_m": 25,
        "time_utc": "2026-12-15T12:30:45.123Z",
    }


def test_drone_update_field_names_are_exact():
    assert DRONE_UPDATE_FIELDS == (
        "drone_id", "health", "battery_percent", "lat", "lon", "alt_m", "time_utc"
    )


def test_valid_drone_update_is_parsed():
    update = parse_drone_update(valid_drone_update())
    assert isinstance(update, DroneUpdate)
    assert update.drone_id == 0
    assert update.health == "fine"
    assert update.battery_percent == 85.0
    assert update.lat == 19.076
    assert update.lon == 72.8777
    assert update.alt_m == 25.0
    assert update.time_utc == "2026-12-15T12:30:45.123Z"


def test_drone_update_is_immutable():
    update = parse_drone_update(valid_drone_update())
    with pytest.raises(AttributeError):
        update.health = "lost"  # type: ignore[misc]


@pytest.mark.parametrize("health", ["fine", "suspect", "lost"])
def test_all_documented_drone_health_values_are_accepted(health):
    record = valid_drone_update()
    record["health"] = health
    assert parse_drone_update(record).health == health


@pytest.mark.parametrize("field", list(DRONE_UPDATE_FIELDS))
def test_missing_drone_update_field_is_rejected(field):
    record = valid_drone_update()
    del record[field]
    with pytest.raises(ContractError, match="missing field"):
        parse_drone_update(record)


def test_unknown_drone_update_field_is_rejected():
    record = valid_drone_update()
    record["extra"] = "unexpected"
    with pytest.raises(ContractError, match="unknown field"):
        parse_drone_update(record)


@pytest.mark.parametrize("health", ["", "unknown", "Fine", None, 1])
def test_invalid_drone_health_is_rejected(health):
    record = valid_drone_update()
    record["health"] = health
    with pytest.raises(ContractError):
        parse_drone_update(record)


@pytest.mark.parametrize("battery", [-0.1, 100.1, True, "85", float("nan")])
def test_invalid_battery_percentage_is_rejected(battery):
    record = valid_drone_update()
    record["battery_percent"] = battery
    with pytest.raises(ContractError):
        parse_drone_update(record)


@pytest.mark.parametrize(
    ("field", "value"),
    [("lat", -90.1), ("lat", 90.1), ("lon", -180.1), ("lon", 180.1)],
)
def test_out_of_range_coordinates_are_rejected(field, value):
    record = valid_drone_update()
    record[field] = value
    with pytest.raises(ContractError):
        parse_drone_update(record)


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-12-15T12:30:45Z",
        "2026-12-15T12:30:45.12Z",
        "2026-12-15T12:30:45.123+00:00",
        "2026-02-30T12:30:45.123Z",
        None,
    ],
)
def test_invalid_drone_timestamp_is_rejected(timestamp):
    record = valid_drone_update()
    record["time_utc"] = timestamp
    with pytest.raises(ContractError):
        parse_drone_update(record)


def test_non_object_drone_update_is_rejected():
    with pytest.raises(ContractError):
        parse_drone_update(["not", "an", "object"])
