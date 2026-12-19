import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pymavlink import mavutil

from app.drone.mission import (build_mission, connect, start_mission,
                               upload_mission, wait_position, watch)

# Temporary test values (not the real settings)
TAKEOFF_ALT_M = 30
STEP_NORTH_DEG = 0.00045   # about 50 m
WAYPOINT_COUNT = 3
WATCH_SECONDS = 180

drone_id = int(sys.argv[1]) if len(sys.argv) > 1 else 1
port = 5760 + 10 * (drone_id - 1) + 2   # the drone's second port

conn = connect(port)
print(f"connected to system ID {conn.target_system} on port {port}")
if conn.target_system != drone_id:
    sys.exit(f"expected drone {drone_id} but found {conn.target_system}")

conn.mav.request_data_stream_send(conn.target_system, conn.target_component,
                                  mavutil.mavlink.MAV_DATA_STREAM_ALL, 4, 1)

lat, lon = wait_position(conn)
print(f"home position {lat:.6f}, {lon:.6f}")

waypoints = [(lat + i * STEP_NORTH_DEG, lon, TAKEOFF_ALT_M)
             for i in range(1, WAYPOINT_COUNT + 1)]
items = build_mission(lat, lon, waypoints, TAKEOFF_ALT_M)

upload_mission(conn, items)
print(f"uploaded {len(items)} mission items")

start_mission(conn, simulation=True)
print("armed and in AUTO mode: the drone should fly by itself now")

watch(conn, WATCH_SECONDS)
print("done watching")
