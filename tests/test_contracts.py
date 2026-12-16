"""Cross-cutting tests for the confirmed Person C team contracts."""
from datetime import datetime
import json

import pytest
from pydantic import ValidationError
from pyproj import Geod

from app.route_report.chainage_service import generate_stretches
from app.route_report.route_service import parse_route_file, route_length_m
from app.route_report.schemas import (
    OPERATIONAL_EVENT_TYPES,
    STRETCH_STATES,
    DroneStatus,
    OperationalEvent,
    LedgerStretchState,
    RouteConfig,
    StretchRecord,
)
from app.route_report.time_utils import format_utc_millis, parse_utc_millis

def _route(coords):
    data = json.dumps({"type": "LineString", "coordinates": coords}).encode()
    return parse_route_file("contract.geojson", data)


_geod = Geod(ellps="WGS84")
_east_end = _geod.fwd(72.8, 19.0, 90, 2250)
_ROUTES = [
    _route([[72.8, 19.0], [_east_end[0], _east_end[1]]]),
    _route([[72.8, 19.0], [72.81, 19.0], [72.81, 19.02], [72.83, 19.02]]),
]


def test_route_id_must_be_nonblank_string():
    with pytest.raises(ValidationError):
        RouteConfig(route_id="  ", route_name="R", start_chainage_km=0,
                    total_length_m=1, stretch_length_m=1, width_m=5)
    with pytest.raises(ValidationError):
        RouteConfig(route_id=42, route_name="R", start_chainage_km=0,
                    total_length_m=1, stretch_length_m=1, width_m=5)


def test_drone_ids_accept_only_mavlink_system_ids_1_through_255():
    valid = dict(stretch_id=1, start_chainage_m=0, end_chainage_m=1,
                 centreline_points=[[19.0, 72.0], [19.1, 72.1]], width_m=20)
    event = dict(event_id="e1", timestamp_utc="2026-12-11T07:30:00.000Z",
                 event_type="job_created", description="sample")
    for drone_id in (1, 255):
        assert StretchRecord(**valid, drone_id=drone_id).drone_id == drone_id
        assert LedgerStretchState(stretch_id=1, state="planned", drone_id=drone_id).drone_id == drone_id
        assert DroneStatus(drone_id=drone_id).drone_id == drone_id
        assert OperationalEvent(**event, drone_id=drone_id).drone_id == drone_id

    for drone_id in (0, 256, -1, "1", True):
        for make in (
            lambda d: StretchRecord(**valid, drone_id=d),
            lambda d: LedgerStretchState(stretch_id=1, state="planned", drone_id=d),
            lambda d: DroneStatus(drone_id=d),
            lambda d: OperationalEvent(**event, drone_id=d),
        ):
            with pytest.raises(ValidationError):
                make(drone_id)

    assert StretchRecord(**valid, drone_id=None).drone_id is None
    assert LedgerStretchState(stretch_id=1, state="planned", drone_id=None).drone_id is None
    assert OperationalEvent(**event, drone_id=None).drone_id is None


def test_trip_is_null_or_a_positive_strict_integer():
    valid = dict(stretch_id=1, start_chainage_m=0, end_chainage_m=1,
                 centreline_points=[[19.0, 72.0], [19.1, 72.1]], width_m=20)
    assert StretchRecord(**valid, trip=1).trip == 1
    assert LedgerStretchState(stretch_id=1, state="planned", trip=1).trip == 1
    assert StretchRecord(**valid, trip=None).trip is None
    assert LedgerStretchState(stretch_id=1, state="planned", trip=None).trip is None
    for trip in (0, -1, "1", True):
        for make in (
            lambda value: StretchRecord(**valid, trip=value),
            lambda value: LedgerStretchState(stretch_id=1, state="planned", trip=value),
        ):
            with pytest.raises(ValidationError):
                make(trip)


def test_drone_and_trip_ids_remain_strict_in_stretch_records():
    valid = dict(stretch_id=1, start_chainage_m=0, end_chainage_m=1,
                 centreline_points=[[19.0, 72.0], [19.1, 72.1]], width_m=20)
    for key, value in (("drone_id", "drone-7"), ("trip", "2"), ("stretch_id", True)):
        with pytest.raises(ValidationError):
            StretchRecord(**{**valid, key: value})


def test_only_the_seven_confirmed_stretch_states_are_accepted():
    base = dict(stretch_id=1, start_chainage_m=0, end_chainage_m=1,
                centreline_points=[[19.0, 72.0], [19.1, 72.1]], width_m=20)
    for state in STRETCH_STATES:
        assert StretchRecord(**base, state=state).state == state
    with pytest.raises(ValidationError):
        StretchRecord(**base, state="complete")


def test_only_the_ten_confirmed_event_names_are_accepted():
    base = dict(event_id="e1", timestamp_utc="2026-12-11T07:30:00.000Z",
                description="sample", drone_id=None, stretch_id=None)
    assert len(OPERATIONAL_EVENT_TYPES) == 10
    for event_type in OPERATIONAL_EVENT_TYPES:
        assert OperationalEvent(**base, event_type=event_type).event_type == event_type
    with pytest.raises(ValidationError):
        OperationalEvent(**base, event_type="stretch_confirmed")


def test_utc_format_requires_milliseconds_and_an_explicit_utc_marker():
    expected = "2026-12-11T07:30:00.000Z"
    assert format_utc_millis(datetime(2026, 12, 11, 7, 30, tzinfo=parse_utc_millis(expected).tzinfo)) == expected
    assert parse_utc_millis(expected).isoformat() == "2026-12-11T07:30:00+00:00"
    for value in ("2026-12-11T07:30:00Z", "2026-12-11T07:30:00.00Z",
                  "2026-12-11T07:30:00.000+00:00", "2026-12-11T07:30:00.000"):
        with pytest.raises(ValueError):
            parse_utc_millis(value)
    with pytest.raises(ValueError, match="timezone-aware"):
        format_utc_millis(datetime(2026, 12, 11, 7, 30))
    with pytest.raises(ValidationError):
        OperationalEvent(event_id="e", timestamp_utc="2026-12-11T07:30:00Z",
                         event_type="job_created", description="x")


@pytest.mark.parametrize("route", _ROUTES)
def test_p6_exact_endpoint_continuity_width_and_full_stretch_tolerance(route):
    width = 23.75
    length = 333.3
    config, stretches = generate_stretches(route, "P6 route", 51.25, length, width)
    assert stretches[0].start_chainage_m == 0.0
    assert stretches[-1].end_chainage_m == route_length_m(route.coordinates_lonlat)
    assert config.total_length_m == route_length_m(route.coordinates_lonlat)
    assert stretches[0].centreline_points[0] == [route.coordinates_lonlat[0][1], route.coordinates_lonlat[0][0]]
    assert stretches[-1].centreline_points[-1] == [route.coordinates_lonlat[-1][1], route.coordinates_lonlat[-1][0]]
    for i, stretch in enumerate(stretches):
        assert stretch.stretch_id == i + 1 and type(stretch.stretch_id) is int
        assert stretch.width_m == config.width_m == width
        if i:
            assert stretch.start_chainage_m == stretches[i - 1].end_chainage_m
        actual = stretch.end_chainage_m - stretch.start_chainage_m
        if i < len(stretches) - 1 or abs(actual - length) <= 1e-6:
            assert abs(actual - length) <= 1e-6
        assert all(len(point) == 2 for point in stretch.centreline_points)
        assert all(-90 <= point[0] <= 90 and -180 <= point[1] <= 180
                   for point in stretch.centreline_points)
