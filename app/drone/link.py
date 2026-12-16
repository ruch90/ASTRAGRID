import threading
import time
from datetime import datetime, timezone

from pymavlink import mavutil

from app.drone.integration_contract import build_readonly_telemetry_snapshot, to_p12_utc


def _now_p12_utc() -> str:
    return to_p12_utc(datetime.now(timezone.utc), require_ms=True)


class DroneLink:
    """Listens to one drone and reports its health, position and battery."""

    def __init__(self, drone, settings):
        self.drone_id = drone["drone_id"]
        self.port = drone["port"]
        self.suspect_after = settings["suspect_after_s"]
        self.lost_after = settings["lost_after_s"]
        self.lock = threading.Lock()
        self.started_at = time.monotonic()
        self.last_heartbeat = None
        self.last_heartbeat_utc = None
        self.last_gps_utc = None
        self.gps_fix_type = None
        self.lat = None
        self.lon = None
        self.alt_m = None
        self.battery_percent = None
        self.running = False
        self.conn = None
        self.threads = []
        self.evidence = []

    def start(self):
        self.running = True
        self.threads = [
            threading.Thread(target=self._heartbeat_loop, daemon=True),
            threading.Thread(target=self._read_loop, daemon=True),
        ]
        for thread in self.threads:
            thread.start()

    def stop(self):
        self.running = False
        for thread in self.threads:
            thread.join(timeout=3)

    def _heartbeat_loop(self):
        while self.running:
            conn = self.conn
            if conn is not None:
                try:
                    conn.mav.heartbeat_send(
                        mavutil.mavlink.MAV_TYPE_GCS,
                        mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
                except Exception:
                    pass
            time.sleep(1)

    def _connect(self):
        try:
            conn = mavutil.mavlink_connection(f"tcp:127.0.0.1:{self.port}")
            if conn.wait_heartbeat(timeout=5) is None:
                conn.close()
                return None
            conn.mav.request_data_stream_send(
                conn.target_system, conn.target_component,
                mavutil.mavlink.MAV_DATA_STREAM_ALL, 4, 1)
            return conn
        except Exception:
            return None

    def _has_valid_gps_fix(self, lat_raw, lon_raw) -> bool:
        """
        Require non-(0, 0) coordinates and, when GPS_RAW_INT fix_type has been
        observed for this link, require fix_type >= 3 (3D fix or better).
        """
        if lat_raw == 0 and lon_raw == 0:
            return False
        if self.gps_fix_type is not None and self.gps_fix_type < 3:
            return False
        return True

    def _read_loop(self):
        while self.running:
            conn = self._connect()
            if conn is None:
                time.sleep(2)
                continue
            self.conn = conn
            quiet_since = time.monotonic()
            while self.running:
                msg = conn.recv_match(blocking=False)
                if msg is None:
                    time.sleep(0.1)
                    if time.monotonic() - quiet_since > 3:
                        break
                    continue
                quiet_since = time.monotonic()
                if msg.get_srcSystem() != self.drone_id:
                    continue
                kind = msg.get_type()
                if kind == "MISSION_ITEM_REACHED":
                    self.record_waypoint_reached(msg.seq)
                    continue
                with self.lock:
                    if kind == "HEARTBEAT" and msg.type != mavutil.mavlink.MAV_TYPE_GCS:
                        self.last_heartbeat = time.monotonic()
                        self.last_heartbeat_utc = _now_p12_utc()
                    elif kind == "GPS_RAW_INT":
                        fix_type = getattr(msg, "fix_type", None)
                        if fix_type is not None:
                            self.gps_fix_type = int(fix_type)
                    elif kind == "GLOBAL_POSITION_INT":
                        if self._has_valid_gps_fix(msg.lat, msg.lon):
                            self.lat = round(msg.lat / 1e7, 6)
                            self.lon = round(msg.lon / 1e7, 6)
                            self.alt_m = round(msg.relative_alt / 1000, 1)
                            # Reception timestamp in DroneLink (no onboard GPS epoch field in GLOBAL_POSITION_INT).
                            self.last_gps_utc = _now_p12_utc()
                    elif kind == "SYS_STATUS" and msg.battery_remaining >= 0:
                        self.battery_percent = msg.battery_remaining
            self.conn = None
            try:
                conn.close()
            except Exception:
                pass
            time.sleep(1)

    def record_waypoint_reached(self, seq):
        """Evidence: the drone itself reported reaching a mission item."""
        with self.lock:
            self.evidence.append({
                "type": "waypoint_reached",
                "drone_id": self.drone_id,
                "time_utc": _now_p12_utc(),
                "lat": self.lat,
                "lon": self.lon,
                "waypoint": seq,
                "source": "live",
            })

    def take_evidence(self):
        """Hand over the new evidence records and clear the list."""
        with self.lock:
            records, self.evidence = self.evidence, []
        return records

    def health(self):
        with self.lock:
            since = self.last_heartbeat if self.last_heartbeat is not None else self.started_at
        silent = time.monotonic() - since
        if silent >= self.lost_after:
            return "lost"
        if silent >= self.suspect_after:
            return "suspect"
        return "fine"

    def get_readonly_snapshot(self):
        """Read-only telemetry snapshot for Person C with separate heartbeat and GPS timestamps."""
        health = self.health()
        with self.lock:
            return build_readonly_telemetry_snapshot(
                drone_id=self.drone_id,
                health=health,
                last_heartbeat_utc=self.last_heartbeat_utc,
                last_gps_utc=self.last_gps_utc,
                battery_percent=self.battery_percent,
                lat=self.lat,
                lon=self.lon,
                alt_m=self.alt_m,
            )

    def update(self):
        """One drone update in the agreed contract shape."""
        health = self.health()
        with self.lock:
            return {
                "drone_id": self.drone_id,
                "health": health,
                "last_heartbeat_utc": self.last_heartbeat_utc,
                "last_gps_utc": self.last_gps_utc,
                "battery_percent": self.battery_percent,
                "lat": self.lat,
                "lon": self.lon,
                "alt_m": self.alt_m,
                "time_utc": _now_p12_utc(),
            }
