import math, sqlite3, time
from datetime import datetime, timezone
from pymavlink import mavutil

DB = "data/brain.db"
HOME = (21.100000, 72.625000)
MASK = 0b1111111111111000

def dist_m(lat, lon):
    r = 6371000.0
    p1, p2 = math.radians(HOME[0]), math.radians(lat)
    a = math.sin(math.radians(lat - HOME[0])/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(math.radians(lon - HOME[1])/2)**2
    return 2 * r * math.asin(math.sqrt(a))

print("Connecting to udp:127.0.0.1:14551...")
m = mavutil.mavlink_connection("udp:127.0.0.1:14551", timeout=2, source_system=255)
hb = m.wait_heartbeat(timeout=15)
if not hb:
    raise SystemExit("ERROR: No HEARTBEAT received on udp:127.0.0.1:14551")

sid, cid = m.target_system or 1, m.target_component or 1
print(f"Connected to Drone {sid} (comp {cid})")
m.mav.command_long_send(
    sid, cid,
    mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
    0, 33, 200000, 0, 0, 0, 0, 0
)
m.mav.request_data_stream_send(sid, cid, mavutil.mavlink.MAV_DATA_STREAM_POSITION, 5, 1)


m.mav.set_mode_send(sid, mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, 4)
m.mav.command_long_send(sid, cid, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 1, 21196, 0, 0, 0, 0, 0)
time.sleep(1.5)
m.mav.command_long_send(sid, cid, mavutil.mavlink.MAV_CMD_NAV_TAKEOFF, 0, 0, 0, 0, 0, 0, 0, 30)
print("GUIDED + ARM + TAKEOFF sent")

con = sqlite3.connect(DB, timeout=10)
now = lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

already_confirmed = con.execute(
    "SELECT COUNT(*) FROM ledger_state WHERE job_id=1 AND state='confirmed'"
).fetchone()[0]
confirmed_so_far = already_confirmed
print(f"DB currently has {already_confirmed} confirmed stretches")

waypoints = [(21.1000 + i*0.004, 72.6250 + i*0.005, 30) for i in range(1, 25)]

try:
    for idx, (lat, lon, alt) in enumerate(waypoints, 1):
        for step in range(10):
            m.mav.set_position_target_global_int_send(
                0, sid, cid, mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT,
                MASK, int(lat*1e7), int(lon*1e7), alt, 0, 0, 0, 0, 0, 0, 0, 0
            )
            g = m.recv_match(type="GLOBAL_POSITION_INT", blocking=True, timeout=0.5)
            if g and (g.lat != 0 or g.lon != 0):
                lat_now, lon_now = g.lat / 1e7, g.lon / 1e7
                rel_alt = g.relative_alt / 1000.0
                d = dist_m(lat_now, lon_now)
                if step == 0:
                    print(f"WP {idx}: pos=({lat_now:.5f}, {lon_now:.5f}) alt={rel_alt:.1f}m dist={d:.0f}m")
                buckets = int(d // 250)
                while confirmed_so_far < buckets:
                    row = con.execute(
                        "SELECT stretch_id FROM ledger_state WHERE job_id=1 AND state!='confirmed' ORDER BY stretch_id LIMIT 1"
                    ).fetchone()
                    if not row:
                        break
                    sid_stretch = row[0]
                    cur = con.execute(
                        "SELECT state, drone_id, trip FROM ledger_state WHERE job_id=1 AND stretch_id=?",
                        (sid_stretch,),
                    ).fetchone()
                    if not cur or cur[0] not in ("in_progress", "not_sure"):
                        print(f"SKIP stretch {sid_stretch}: state={cur[0] if cur else None}")
                        confirmed_so_far += 1
                        continue
                    cur_state, cur_drone, cur_trip = cur
                    next_seq = con.execute(
                        "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE job_id=1"
                    ).fetchone()[0]
                    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                    con.execute(
                        """INSERT INTO events
                           (job_id, seq, time_utc, kind, stretch_id, from_state, to_state, drone_id, trip, reason)
                           VALUES (1, ?, ?, 'state_change', ?, ?, 'confirmed', ?, ?, 'fly_and_confirm')""",
                        (next_seq, now_utc, sid_stretch, cur_state, cur_drone, cur_trip),
                    )
                    con.commit()
                    confirmed_so_far += 1
                    print(f"CONFIRMED stretch {sid_stretch} @ {d:.0f}m")
            else:
                print(f"WP {idx} step {step}: no GLOBAL_POSITION_INT yet")
            time.sleep(0.3)
finally:
    con.close()
    m.close()
