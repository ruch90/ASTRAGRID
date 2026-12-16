import time
from datetime import datetime, timezone

from app.drone.integration_contract import build_readonly_telemetry_snapshot, to_p12_utc


class LinkRelay:
    """Fault-injection relay sitting between DroneLink and a MAVLink stream."""

    def __init__(self, settings):
        self.cut_duration_s = float(settings["link_cut_s"])
        self.suspect_after_s = float(settings["suspect_after_s"])
        self.lost_after_s = float(settings["lost_after_s"])
        self.low_battery_pct = float(settings["low_battery_pct"])
        self._cut_until = {}
        self._killed = set()
        self._forced_battery = {}
        self._dead_zones = []

    def _now(self):
        return time.monotonic()

    def cut_link(self, drone_id, duration_s=None):
        seconds = self.cut_duration_s if duration_s is None else float(duration_s)
        self._cut_until[drone_id] = self._now() + seconds

    def restore_link(self, drone_id):
        self._cut_until.pop(drone_id, None)

    def kill_drone(self, drone_id):
        self._killed.add(drone_id)

    def revive_drone(self, drone_id):
        self._killed.discard(drone_id)

    def set_battery_override(self, drone_id, battery_pct):
        self._forced_battery[drone_id] = float(battery_pct)

    def clear_battery_override(self, drone_id):
        self._forced_battery.pop(drone_id, None)

    def is_cut(self, drone_id):
        until = self._cut_until.get(drone_id)
        if until is None:
            return False
        if self._now() >= until:
            del self._cut_until[drone_id]
            return False
        return True

    def set_dead_zones(self, polygons):
        """Set dead-zone polygons, each a list of (lat, lon) points."""
        self._dead_zones = [list(poly) for poly in polygons]

    def clear_dead_zones(self):
        self._dead_zones = []

    @staticmethod
    def _point_in_polygon(lat, lon, polygon):
        if lat is None or lon is None or len(polygon) < 3:
            return False
        inside = False
        j = len(polygon) - 1
        for i, (lat_i, lon_i) in enumerate(polygon):
            lat_j, lon_j = polygon[j]
            intersects = ((lon_i > lon) != (lon_j > lon)) and (
                lat < (lat_j - lat_i) * (lon - lon_i) / ((lon_j - lon_i) or 1e-12) + lat_i
            )
            if intersects:
                inside = not inside
            j = i
        return inside

    def is_in_dead_zone(self, lat, lon):
        return any(self._point_in_polygon(lat, lon, poly) for poly in self._dead_zones)

    def forward_message(self, drone_id, msg, lat=None, lon=None):
        """Return None when killed, link-cut, or inside a dead-zone polygon."""
        if drone_id in self._killed or self.is_cut(drone_id):
            return None
        if self.is_in_dead_zone(lat, lon):
            return None
        return msg

    def evaluate_health(self, drone_id, seconds_since_seen):
        if drone_id in self._killed:
            return "lost"
        if seconds_since_seen >= self.lost_after_s:
            return "lost"
        if seconds_since_seen >= self.suspect_after_s:
            return "suspect"
        return "fine"

    def build_readonly_snapshot(
        self,
        *,
        drone_id,
        health,
        last_heartbeat_utc,
        last_gps_utc,
        battery_percent=None,
        lat=None,
        lon=None,
        alt_m=None,
    ):
        effective_battery = (
            self._forced_battery.get(drone_id, battery_percent)
            if battery_percent is not None or drone_id in self._forced_battery
            else None
        )
        return build_readonly_telemetry_snapshot(
            drone_id=drone_id,
            health=health,
            last_heartbeat_utc=last_heartbeat_utc,
            last_gps_utc=last_gps_utc,
            battery_percent=effective_battery,
            lat=lat,
            lon=lon,
            alt_m=alt_m,
        )

    def build_update(
        self,
        drone_id,
        health,
        battery_pct,
        lat,
        lon,
        alt_m,
        last_heartbeat_utc=None,
        last_gps_utc=None,
    ):
        effective_battery = self._forced_battery.get(drone_id, battery_pct)
        is_low_battery = (
            effective_battery is not None and effective_battery <= self.low_battery_pct
        )
        now_p12 = to_p12_utc(datetime.now(timezone.utc), require_ms=True)
        resolved_gps_utc = (
            to_p12_utc(last_gps_utc, require_ms=True)
            if last_gps_utc is not None
            else (now_p12 if (lat is not None and lon is not None) else None)
        )
        return {
            "drone_id": drone_id,
            "time_utc": now_p12,
            "last_heartbeat_utc": (
                to_p12_utc(last_heartbeat_utc, require_ms=True)
                if last_heartbeat_utc is not None
                else now_p12
            ),
            "last_gps_utc": resolved_gps_utc,
            "health": health,
            "battery_percent": effective_battery,
            "low_battery": is_low_battery,
            "lat": lat,
            "lon": lon,
            "alt_m": alt_m,
        }
