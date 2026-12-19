"""C-side tests for reading already-running Person A telemetry links."""
from app.route_report.server import create_app
from fastapi.testclient import TestClient


class ExistingDroneLink:
    def __init__(self, snapshot):
        self.snapshot = snapshot

    def get_readonly_snapshot(self):
        return dict(self.snapshot)


def test_dashboard_reads_live_snapshot_without_fabricating_freshness(tmp_path):
    link = ExistingDroneLink({
        "drone_id": 7,
        "health": "suspect",
        "last_heartbeat_utc": "2026-12-17T10:00:00.123Z",
        "last_gps_utc": None,
        "battery_percent": None,
        "lat": 19.2,
        "lon": 72.9,
        "alt_m": None,
    })
    client = TestClient(create_app(tmp_path / "data", drone_links=[link]))

    response = client.get("/api/dashboard")

    assert response.status_code == 200
    body = response.json()
    assert body["telemetry_source"] == "live"
    assert body["ledger"]["is_simulated"] is True
    drone = body["drones"][0]
    assert drone["drone_id"] == 7
    assert drone["comm_health"] == "suspect"
    assert drone["battery_percent"] is None and drone["altitude_m"] is None
    assert drone["last_heartbeat_utc"] == "2026-12-17T10:00:00.123Z"
    assert drone["heartbeat_age_s"] is not None
    assert drone["position_timestamp_utc"] is None
    assert drone["position_age_s"] is None
    assert drone["position_freshness"] == "unavailable"
    assert body["simulated_evidence"]


def test_dashboard_keeps_simulated_source_when_no_live_links_are_injected(tmp_path):
    client = TestClient(create_app(tmp_path / "data"))

    response = client.get("/api/dashboard")

    assert response.status_code == 200
    assert response.json()["telemetry_source"] == "simulated"
    assert response.json()["drones"]


def test_run_connection_passes_same_managed_drone_links_into_c_without_connecting(tmp_path):
    import time
    from app.drone.link import DroneLink
    from scripts.run_connection import create_web_app

    link = DroneLink(
        {"drone_id": 1, "port": 5760},
        {"suspect_after_s": 3, "lost_after_s": 8},
    )
    assert link.running is False
    app = create_web_app([link], data_dir=tmp_path / "data")
    # Seed a fixture-like A object snapshot after app construction. No link
    # thread or network connection is started; C must read this same instance.
    with link.lock:
        link.last_heartbeat = time.monotonic()
        link.last_heartbeat_utc = "2026-12-17T10:00:00.123Z"
        link.last_gps_utc = "2026-12-17T10:00:01.456Z"
        link.battery_percent = 73
        link.lat, link.lon, link.alt_m = 19.2, 72.9, 44.0
    client = TestClient(app)

    response = client.get("/api/dashboard")

    assert response.status_code == 200
    body = response.json()
    assert body["telemetry_source"] == "live"
    assert len(body["drones"]) == 1
    drone = body["drones"][0]
    assert drone["drone_id"] == 1
    assert drone["comm_health"] == "fine"
    assert drone["battery_percent"] == 73
    assert (drone["latitude"], drone["longitude"], drone["altitude_m"]) == (19.2, 72.9, 44.0)
    assert drone["last_heartbeat_utc"] == "2026-12-17T10:00:00.123Z"
    assert drone["position_timestamp_utc"] == "2026-12-17T10:00:01.456Z"
    assert link.running is False


def test_telemetry_adapter_rejects_link_without_read_only_snapshot():
    import pytest
    from app.route_report.telemetry_provider import DroneLinkTelemetryProvider

    with pytest.raises(TypeError, match="get_readonly_snapshot"):
        DroneLinkTelemetryProvider([object()])


def test_same_managed_link_persists_to_brain_and_c_reads_brain_status_and_closed_window(tmp_path):
    import time
    from app.brain import store as brain_store
    from app.brain.tests.replay_helpers import new_job_db
    from app.brain.windows import get_windows
    from app.drone.link import DroneLink
    from app.route_report.brain_runtime import BrainRuntimeBridge
    from app.route_report.ledger_provider import BrainLedgerProvider
    from pymavlink import mavutil

    db_path = new_job_db(tmp_path / "brain.sqlite3")
    link = DroneLink({"drone_id": 1, "port": 5760}, {"suspect_after_s": 3, "lost_after_s": 8})
    with link.lock:
        link.last_heartbeat = time.monotonic()
        link.last_heartbeat_utc = "2026-12-17T10:14:59.000Z"
        link.last_gps_utc = "2026-12-17T10:14:58.000Z"
        link.battery_percent = 73
        link.lat, link.lon, link.alt_m = 19.2, 72.9, 44.0
        link.armed = False
    ground = mavutil.mavlink.MAV_LANDED_STATE_ON_GROUND
    air = mavutil.mavlink.MAV_LANDED_STATE_IN_AIR
    link.observe_landed_state(ground, "2026-12-17T10:00:00.000Z")
    link.observe_landed_state(air, "2026-12-17T10:05:00.123Z")
    link.observe_landed_state(ground, "2026-12-17T10:15:01.456Z")
    link.evidence.append({"type": "waypoint_reached", "drone_id": 1,
                          "time_utc": "2026-12-17T10:10:00.000Z", "waypoint": 1, "source": "live"})
    bridge = BrainRuntimeBridge(db_path, 1)
    app = create_app(tmp_path / "c-data", ledger=BrainLedgerProvider(db_path, 1),
                     drone_links=[link], telemetry_publisher=bridge)

    with TestClient(app) as client:
        deadline = time.monotonic() + 3
        while bridge.publish_count == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert bridge.publish_count > 0
        dashboard = client.get("/api/dashboard").json()

    assert dashboard["telemetry_source"] == "brain"
    drone = dashboard["drones"][0]
    assert drone["drone_id"] == 1 and drone["battery_percent"] == 73
    assert drone["last_heartbeat_utc"] == "2026-12-17T10:14:59.000Z"
    assert drone["position_timestamp_utc"] == "2026-12-17T10:14:58.000Z"
    assert drone["armed"] is False
    assert link.running is False

    handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
    try:
        stored_windows = get_windows(handle, job_id=1, drone_id=1)
        assert len(stored_windows) == 1
        assert (stored_windows[0].started_utc, stored_windows[0].ended_utc, stored_windows[0].source) == (
            "2026-12-17T10:05:00.123Z", "2026-12-17T10:15:01.456Z", "live")
        from app.brain.evidence_store import get_evidence_for_job
        evidence = get_evidence_for_job(handle, job_id=1)
        assert len(evidence) == 1
        assert evidence[0].type == "waypoint_reached" and evidence[0].drone_id == 1
        assert not link.peek_evidence()
    finally:
        handle.close()


def test_route_load_attaches_managed_links_when_job_id_was_not_known_at_startup(tmp_path, monkeypatch):
    import time
    from pathlib import Path
    from app.brain import store as brain_store
    from app.drone.link import DroneLink
    from app.route_report.server import create_app

    root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "brain.sqlite3"
    brain_store.create_database(db_path, busy_timeout_ms=5000)
    monkeypatch.setenv("ASTRAGRID_BRAIN_DB_PATH", str(db_path))
    monkeypatch.setenv("ASTRAGRID_DRONE_CONFIG_PATH", str(root / "app" / "drone" / "drone_config.json"))
    link = DroneLink({"drone_id": 1, "port": 5760}, {"suspect_after_s": 3, "lost_after_s": 8})
    with link.lock:
        link.last_heartbeat = time.monotonic()
        link.last_heartbeat_utc = "2026-12-17T10:00:00.000Z"
        link.last_gps_utc = "2026-12-17T10:00:00.000Z"
        link.lat, link.lon, link.alt_m = 19.1, 72.8, 12.0
    route_file = root / "sample_data" / "railway_route.geojson"
    app = create_app(tmp_path / "c-data", drone_links=[link])
    with TestClient(app) as client:
        assert client.post("/api/route/upload", files={"file": (route_file.name, route_file.read_bytes())}).status_code == 200
        assert client.post("/api/route/stretches", json={
            "route_name": "Publisher attachment test", "start_chainage_km": 2.0,
            "stretch_length_m": 1000.0, "width_m": 30.0,
        }).status_code == 200
        loaded = client.post("/api/brain/load-route")
        assert loaded.status_code == 200, loaded.text
        deadline = time.monotonic() + 3
        dashboard = client.get("/api/dashboard").json()
        while dashboard["telemetry_source"] != "brain" and time.monotonic() < deadline:
            time.sleep(0.02)
            dashboard = client.get("/api/dashboard").json()
        assert dashboard["telemetry_source"] == "brain"
        assert dashboard["drones"][0]["drone_id"] == 1
        assert dashboard["drones"][0]["latitude"] == 19.1
