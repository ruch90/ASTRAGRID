import math, sqlite3, threading, time
from datetime import datetime, timezone
from pymavlink import mavutil
from app.brain.store import open_database
from app.brain import ledger

DB = "data/brain.db"
JOB_ID = 1
EVIDENCE_ID = 1
ORIGIN_LAT, ORIGIN_LON = 21.10000, 72.62500

DRONE_ENDPOINTS = {
    1: "tcp:127.0.0.1:5763",
    2: "tcp:127.0.0.1:5773",
    3: "tcp:127.0.0.1:5783",
}

def now_utc_ms() -> str:
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"

def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2 * r * math.asin(math.sqrt(a))

def load_stretches(db_path, job_id):
    con = sqlite3.connect(db_path)
    rows = con.execute(
        "SELECT stretch_id, start_chainage_m, end_chainage_m FROM stretches WHERE job_id=? ORDER BY stretch_id",
        (job_id,),
    ).fetchall()
    con.close()
    return rows

def get_confirmed_ids(db_path, job_id):
    con = sqlite3.connect(db_path)
    rows = con.execute(
        "SELECT stretch_id, state FROM ledger_state WHERE job_id=?",
        (job_id,),
    ).fetchall()
    con.close()
    return {sid for sid, st in rows if str(st).lower().endswith("confirmed")}

stretches = load_stretches(DB, JOB_ID)
lock = threading.Lock()
confirmed = get_confirmed_ids(DB, JOB_ID)
stop_event = threading.Event()

def watch_drone(drone_id, conn_str):
    while not stop_event.is_set():
        m = None
        try:
            m = mavutil.mavlink_connection(conn_str)
            hb = m.wait_heartbeat(timeout=5)
            if not hb:
                time.sleep(1)
                continue
            print(f"[Drone {drone_id}] LIVE on {conn_str}")
            m.mav.request_data_stream_send(
                m.target_system or drone_id, m.target_component or 1,
                mavutil.mavlink.MAV_DATA_STREAM_POSITION, 4, 1
            )
            last_log = 0.0
            while not stop_event.is_set():
                msg = m.recv_match(type="GLOBAL_POSITION_INT", blocking=True, timeout=2)
                now = time.time()
                if not msg:
                    continue
                lat, lon = msg.lat / 1e7, msg.lon / 1e7
                dist = haversine_m(ORIGIN_LAT, ORIGIN_LON, lat, lon)
                if now - last_log >= 2:
                    print(f"[Drone {drone_id}] dist={dist:.1f}m ({lat:.5f}, {lon:.5f})")
                    last_log = now
                for sid, start_m, end_m in stretches:
                    if start_m <= dist <= end_m:
                        with lock:
                            if sid in confirmed:
                                continue
                            handle = open_database(DB, busy_timeout_ms=5000)
                            try:
                                s = ledger.change_state(
                                    handle,
                                    job_id=JOB_ID,
                                    stretch_id=sid,
                                    to_state="confirmed",
                                    reason=f"realtime mavlink drone {drone_id}",
                                    now_utc=now_utc_ms(),
                                    mission_id=None,
                                    evidence_id=EVIDENCE_ID,
                                )
                            finally:
                                handle.close()
                            confirmed.add(sid)
                            print(f"[Drone {drone_id}] CONFIRMED stretch {sid} @ {dist:.1f}m -> {s.state}")
        except Exception as e:
            print(f"[Drone {drone_id}] reconnect ({conn_str}): {e}")
            time.sleep(2)
        finally:
            if m is not None:
                try:
                    m.close()
                except Exception:
                    pass

threads = [
    threading.Thread(target=watch_drone, args=(did, conn), daemon=True)
    for did, conn in DRONE_ENDPOINTS.items()
]
for t in threads:
    t.start()

try:
    while not stop_event.is_set():
        time.sleep(1)
except KeyboardInterrupt:
    stop_event.set()
