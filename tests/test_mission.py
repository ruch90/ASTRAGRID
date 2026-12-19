from pymavlink import mavutil

from app.drone.mission import build_mission

mav = mavutil.mavlink


def test_mission_has_home_takeoff_waypoints_and_return():
    items = build_mission(-35.0, 149.0, [(-35.001, 149.0, 30), (-35.002, 149.0, 30)], 30)
    assert len(items) == 5
    assert items[0]["command"] == mav.MAV_CMD_NAV_WAYPOINT
    assert items[1]["command"] == mav.MAV_CMD_NAV_TAKEOFF
    assert items[-1]["command"] == mav.MAV_CMD_NAV_RETURN_TO_LAUNCH


def test_waypoints_keep_their_position_and_height():
    items = build_mission(-35.0, 149.0, [(-35.001, 149.0005, 25)], 30)
    wp = items[2]
    assert (wp["lat"], wp["lon"], wp["alt_m"]) == (-35.001, 149.0005, 25)
