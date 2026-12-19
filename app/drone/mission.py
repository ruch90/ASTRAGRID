import os

os.environ.setdefault("MAVLINK20", "1")  # must be set before pymavlink is imported

import time

from pymavlink import mavutil

mav = mavutil.mavlink


def build_mission(home_lat, home_lon, waypoints, takeoff_alt_m):
    """Mission items in ArduPilot order: home, takeoff, waypoints, return to launch."""
    items = [
        {"command": mav.MAV_CMD_NAV_WAYPOINT, "frame": mav.MAV_FRAME_GLOBAL,
         "lat": home_lat, "lon": home_lon, "alt_m": 0.0},
        {"command": mav.MAV_CMD_NAV_TAKEOFF, "frame": mav.MAV_FRAME_GLOBAL_RELATIVE_ALT,
         "lat": 0.0, "lon": 0.0, "alt_m": takeoff_alt_m},
    ]
    for lat, lon, alt in waypoints:
        items.append({"command": mav.MAV_CMD_NAV_WAYPOINT,
                      "frame": mav.MAV_FRAME_GLOBAL_RELATIVE_ALT,
                      "lat": lat, "lon": lon, "alt_m": alt})
    items.append({"command": mav.MAV_CMD_NAV_RETURN_TO_LAUNCH,
                  "frame": mav.MAV_FRAME_GLOBAL_RELATIVE_ALT,
                  "lat": 0.0, "lon": 0.0, "alt_m": 0.0})
    return items


def connect(port, timeout_s=15):
    conn = mavutil.mavlink_connection(f"tcp:127.0.0.1:{port}")
    if conn.wait_heartbeat(timeout=timeout_s) is None:
        raise RuntimeError(f"no heartbeat on port {port}")
    return conn


def wait_position(conn, timeout_s=15):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        msg = conn.recv_match(type="GLOBAL_POSITION_INT", blocking=True, timeout=1)
        if msg and msg.get_srcSystem() == conn.target_system and (msg.lat or msg.lon):
            return msg.lat / 1e7, msg.lon / 1e7
    raise RuntimeError("no GPS position from the drone")


def upload_mission(conn, items, timeout_s=10):
    conn.mav.mission_count_send(conn.target_system, conn.target_component,
                                len(items), mav.MAV_MISSION_TYPE_MISSION)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        msg = conn.recv_match(type=["MISSION_REQUEST_INT", "MISSION_REQUEST", "MISSION_ACK"],
                              blocking=True, timeout=1)
        if msg is None:
            continue
        if msg.get_type() == "MISSION_ACK":
            if msg.type == mav.MAV_MISSION_ACCEPTED:
                return
            raise RuntimeError(f"the drone rejected the mission (code {msg.type})")
        item = items[msg.seq]
        conn.mav.mission_item_int_send(
            conn.target_system, conn.target_component, msg.seq,
            item["frame"], item["command"], 0, 1, 0, 0, 0, 0,
            int(item["lat"] * 1e7), int(item["lon"] * 1e7), item["alt_m"],
            mav.MAV_MISSION_TYPE_MISSION)
        deadline = time.monotonic() + timeout_s
    raise RuntimeError("mission upload timed out")


def set_mode(conn, name, timeout_s=8):
    mode_id = conn.mode_mapping()[name]
    conn.set_mode(mode_id)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        hb = conn.recv_match(type="HEARTBEAT", blocking=True, timeout=1)
        if hb and hb.get_srcSystem() == conn.target_system and hb.custom_mode == mode_id:
            return
    raise RuntimeError(f"could not switch to {name} mode")


def arm(conn, timeout_s=90):
    """Try to arm until the drone accepts (it refuses until its position estimate is ready)."""
    deadline = time.monotonic() + timeout_s
    last_try = 0.0
    last_text = ""
    while time.monotonic() < deadline:
        if time.monotonic() - last_try >= 3:
            conn.arducopter_arm()
            last_try = time.monotonic()
        msg = conn.recv_match(type=["HEARTBEAT", "STATUSTEXT"], blocking=True, timeout=1)
        if msg is None or msg.get_srcSystem() != conn.target_system:
            continue
        if msg.get_type() == "STATUSTEXT":
            if msg.text != last_text:
                print("drone says:", msg.text)
                last_text = msg.text
        elif msg.base_mode & mav.MAV_MODE_FLAG_SAFETY_ARMED:
            return
    raise RuntimeError("the drone did not arm")


def set_param(conn, name, value, timeout_s=5):
    conn.param_set_send(name, value)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        msg = conn.recv_match(type="PARAM_VALUE", blocking=True, timeout=1)
        if msg and str(msg.param_id).rstrip("\x00") == name and int(msg.param_value) == int(value):
            return
    raise RuntimeError(f"could not set {name}")


def start_mission(conn, simulation=False):
    if simulation:
        # Simulator only: let AUTO take off without a pilot raising the throttle.
        set_param(conn, "AUTO_OPTIONS", 3)
    set_mode(conn, "GUIDED")
    arm(conn)
    set_mode(conn, "AUTO")


def watch(conn, seconds):
    """Print waypoint-reached events and the position while the mission runs."""
    end = time.monotonic() + seconds
    last_beat = 0.0
    last_print = 0.0
    while time.monotonic() < end:
        if time.monotonic() - last_beat >= 1:
            conn.mav.heartbeat_send(mav.MAV_TYPE_GCS, mav.MAV_AUTOPILOT_INVALID, 0, 0, 0)
            last_beat = time.monotonic()
        msg = conn.recv_match(type=["MISSION_ITEM_REACHED", "GLOBAL_POSITION_INT", "STATUSTEXT"],
                              blocking=True, timeout=1)
        if msg is None or msg.get_srcSystem() != conn.target_system:
            continue
        kind = msg.get_type()
        if kind == "MISSION_ITEM_REACHED":
            print(f"REACHED mission item {msg.seq}")
        elif kind == "STATUSTEXT":
            print("drone says:", msg.text)
        elif time.monotonic() - last_print >= 2:
            print(f"position {msg.lat / 1e7:.6f}, {msg.lon / 1e7:.6f}, height {msg.relative_alt / 1000:.1f} m")
            last_print = time.monotonic()
