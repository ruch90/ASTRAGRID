"""Flight-window production from observed MAVLink landed-state transitions."""
from app.drone.link import DroneLink
from pymavlink import mavutil


def link():
    return DroneLink({"drone_id": 9, "port": 5760}, {"suspect_after_s": 3, "lost_after_s": 8})


def test_live_window_requires_observed_ground_air_ground_and_uses_p12_bounds():
    drone = link()
    ground = mavutil.mavlink.MAV_LANDED_STATE_ON_GROUND
    air = mavutil.mavlink.MAV_LANDED_STATE_IN_AIR
    drone.observe_landed_state(ground, "2026-12-17T10:00:00.000Z")
    drone.observe_landed_state(air, "2026-12-17T10:05:00.123Z")
    assert drone.take_closed_flight_windows() == []
    drone.observe_landed_state(ground, "2026-12-17T10:20:01.456Z")
    assert drone.take_closed_flight_windows() == [{
        "drone_id": 9,
        "started_utc": "2026-12-17T10:05:00.123Z",
        "ended_utc": "2026-12-17T10:20:01.456Z",
        "source": "live",
    }]
    assert drone.take_closed_flight_windows() == []


def test_window_is_not_fabricated_if_connection_begins_in_air_or_stops_in_air():
    drone = link()
    ground = mavutil.mavlink.MAV_LANDED_STATE_ON_GROUND
    air = mavutil.mavlink.MAV_LANDED_STATE_IN_AIR
    drone.observe_landed_state(air, "2026-12-17T10:00:00.000Z")
    drone.observe_landed_state(ground, "2026-12-17T10:20:00.000Z")
    assert drone.take_closed_flight_windows() == []
    drone.observe_landed_state(ground, "2026-12-17T10:21:00.000Z")
    drone.observe_landed_state(air, "2026-12-17T10:22:00.000Z")
    assert drone.take_closed_flight_windows() == []
