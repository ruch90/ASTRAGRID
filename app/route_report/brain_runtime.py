"""C-owned adapters that deliver A snapshots and closed windows to Brain APIs."""
from __future__ import annotations

import os
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from app.brain import apply_evidence, import_window, link_window, persist_drone_update
from app.brain import store as brain_store
from app.brain import get_mission
from app.route_report.time_utils import format_utc_millis


class BrainRuntimeBridge:
    """Publish already-managed A links through B's checked public functions."""

    def __init__(self, db_path: str | Path, job_id: int, *, busy_timeout_ms: int = 5000):
        self.db_path = Path(db_path)
        self.job_id = job_id
        self.busy_timeout_ms = busy_timeout_ms
        self.last_error: str | None = None
        self.publish_count = 0
        self._published_window_keys: set[tuple] = set()

    @classmethod
    def from_environment(cls) -> "BrainRuntimeBridge | None":
        path = os.environ.get("ASTRAGRID_BRAIN_DB_PATH")
        raw_job = os.environ.get("ASTRAGRID_BRAIN_JOB_ID")
        if not path or not raw_job or not raw_job.isdecimal() or int(raw_job) < 1:
            return None
        if not Path(path).is_file():
            return None
        return cls(path, int(raw_job))

    def publish_once(self, links: Iterable[object]) -> dict[str, int]:
        """Persist current snapshots and drain only genuinely closed A flight windows."""
        if not self.db_path.is_file():
            raise FileNotFoundError("configured Brain database does not exist")
        handle = brain_store.open_database(self.db_path, busy_timeout_ms=self.busy_timeout_ms)
        if not handle.writable or handle.findings:
            details = "; ".join(item.message for item in handle.findings) or "Brain database is read-only"
            handle.close()
            raise RuntimeError(details)
        snapshots = windows = evidence_count = 0
        try:
            received = format_utc_millis(datetime.now(timezone.utc))
            for link in links:
                snapshot = link.get_readonly_snapshot()
                # During A's startup grace, "fine" without an observed
                # heartbeat is not trustworthy. Preserve A's later suspect
                # or lost state, which comes from A's own timeout logic.
                record = {key: snapshot.get(key) for key in (
                    "drone_id", "health", "armed", "battery_percent", "lat", "lon", "alt_m",
                    "last_heartbeat_utc", "last_gps_utc",
                )}
                if record["last_heartbeat_utc"] is None and record["health"] == "fine":
                    record["health"] = None
                persist_drone_update(handle, job_id=self.job_id, record=record, received_utc=received)
                snapshots += 1
                peek_windows = getattr(link, "peek_closed_flight_windows", None)
                pending_windows = peek_windows() if callable(peek_windows) else ()
                for window in pending_windows:
                    key = (self.job_id, window["drone_id"], window["started_utc"],
                           window["ended_utc"], window["source"])
                    if key in self._published_window_keys:
                        continue
                    stored = import_window(
                        handle, job_id=self.job_id, drone_id=window["drone_id"],
                        started_utc=window["started_utc"], ended_utc=window["ended_utc"],
                        source=window["source"], now_utc=received,
                    )
                    link_window(handle, job_id=self.job_id, window_id=stored.window_id, now_utc=received)
                    self._published_window_keys.add(key)
                    windows += 1
                ack_windows = getattr(link, "acknowledge_closed_flight_windows", None)
                if pending_windows and callable(ack_windows) and not ack_windows(pending_windows):
                    raise RuntimeError("A flight-window queue changed before Brain intake acknowledgement")
                peek_evidence = getattr(link, "peek_evidence", None)
                if callable(peek_evidence):
                    pending_evidence = peek_evidence()
                    handled = []
                    for item in pending_evidence:
                        result = apply_evidence(handle, job_id=self.job_id, record=item, now_utc=received)
                        if result.import_result.status not in ("valid", "duplicate"):
                            raise RuntimeError(f"Brain rejected A evidence record: {result.import_result.reason}")
                        handled.append(item)
                        evidence_count += 1
                    ack_evidence = getattr(link, "acknowledge_evidence", None)
                    if handled and callable(ack_evidence) and not ack_evidence(handled):
                        raise RuntimeError("A evidence queue changed before Brain intake acknowledgement")
        finally:
            handle.close()
        self.last_error = None
        self.publish_count += 1
        return {"snapshots": snapshots, "closed_windows": windows, "evidence": evidence_count}

    def send_approved_mission(self, *, mission_id: int, link: object, sender=None) -> dict:
        """Hand a Brain-approved, complete mission to A's existing sender.

        Upload only: this never arms the vehicle or switches it to AUTO. The
        approval event is checked by B's get_mission(); the home position must
        be a fresh GPS snapshot from the same already-managed A link.
        """
        from app.brain import get_mission
        from app.drone.mission import build_mission, upload_mission
        from app.route_report.dashboard_service import COMM_LIVE_S, POSITION_CURRENT_S
        from app.route_report.time_utils import parse_utc_millis

        handle = brain_store.connect(self.db_path, busy_timeout_ms=self.busy_timeout_ms, read_only=True)
        try:
            if handle.execute("PRAGMA application_id").fetchone()[0] != brain_store.schema.APPLICATION_ID:
                raise ValueError("configured file is not an AstraGrid Brain database")
            if handle.execute("PRAGMA user_version").fetchone()[0] != brain_store.schema.SCHEMA_VERSION:
                raise ValueError("Brain schema version is unsupported")
            findings = brain_store.check_schema(handle)
            if findings:
                raise ValueError("Brain schema check failed: " + "; ".join(x.message for x in findings))
            if handle.execute("PRAGMA query_only").fetchone()[0] != 1:
                raise ValueError("SQLite did not enable query_only mode")
            readonly = brain_store.StoreHandle(self.db_path, handle, writable=False, findings=())
            try:
                approved = get_mission(readonly, job_id=self.job_id, mission_id=mission_id)
            finally:
                readonly.close()
        except BaseException:
            handle.close()
            raise

        request = json.loads(approved.request_json)
        if request.get("drone_id") != approved.drone_id:
            raise ValueError("approved mission drone ID does not match its stored request")
        if request.get("speed_ms") is not None:
            raise ValueError("A's current sender has no approved speed_ms interface")
        points = request.get("waypoints")
        if not isinstance(points, list) or not points:
            raise ValueError("approved mission has no waypoints")
        altitudes = [point.get("alt_m") for point in points if isinstance(point, dict)]
        if len(altitudes) != len(points) or any(
            isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            for value in altitudes
        ):
            raise ValueError("approved mission must contain an explicit finite altitude for every waypoint")
        if any(float(value) != float(altitudes[0]) for value in altitudes[1:]):
            raise ValueError("A's current sender has no separate takeoff-altitude contract for varying waypoint heights")

        if getattr(link, "drone_id", None) != approved.drone_id:
            raise ValueError("managed A link does not belong to the approved mission drone")
        io_lock = getattr(link, "connection_io_lock", None)
        if io_lock is None or not callable(getattr(io_lock, "__enter__", None)):
            raise RuntimeError("managed A link does not expose the shared connection I/O lock")
        with io_lock:
            connection = getattr(link, "conn", None)
            if not getattr(link, "running", False) or connection is None:
                raise RuntimeError("the approved mission's managed A connection is unavailable")
            snapshot = link.get_readonly_snapshot()
            if snapshot.get("drone_id") != approved.drone_id:
                raise ValueError("A snapshot drone ID does not match the approved mission")
            if snapshot.get("lat") is None or snapshot.get("lon") is None:
                raise ValueError("A has no known GPS position for the mission home")
            now = datetime.now(timezone.utc)
            for key, limit in (("last_heartbeat_utc", COMM_LIVE_S), ("last_gps_utc", POSITION_CURRENT_S)):
                value = snapshot.get(key)
                if value is None:
                    raise ValueError(f"A has no {key} for the approved mission handoff")
                instant = parse_utc_millis(value)
                age = (now - instant).total_seconds()
                if age < -1 or age > limit:
                    raise ValueError(f"A {key} is outside the existing freshness limit ({limit}s)")

            waypoints = [(point["lat"], point["lon"], point["alt_m"]) for point in points]
            items = build_mission(snapshot["lat"], snapshot["lon"], waypoints, altitudes[0])
            (sender or upload_mission)(connection, items)
        return {"mission_id": approved.mission_id, "drone_id": approved.drone_id,
                "trip": approved.trip, "uploaded_items": len(items), "approved_utc": approved.approved_utc}
