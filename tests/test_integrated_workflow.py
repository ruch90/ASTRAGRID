"""One isolated A/B/C workflow using a managed DroneLink with mocked sender boundary."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time

from fastapi.testclient import TestClient
from pymavlink import mavutil

from app.brain import change_state
from app.brain import store as brain_store
from app.drone.link import DroneLink
from app.route_report.brain_runtime import BrainRuntimeBridge
from app.route_report.server import create_app
from app.route_report.time_utils import format_utc_millis
from app.route_report.ledger_provider import BrainLedgerProvider


ROOT = Path(__file__).resolve().parents[1]
ROUTE = ROOT / "sample_data" / "railway_route.geojson"
DRONE_CONFIG = ROOT / "app" / "drone" / "drone_config.json"


def stamp(value):
    return format_utc_millis(value.astimezone(timezone.utc))


def test_route_to_brain_telemetry_approved_send_window_evidence_settlement_dashboard_report(
    tmp_path, monkeypatch,
):
    db_path = tmp_path / "brain.sqlite3"
    brain_store.create_database(db_path, busy_timeout_ms=5000)
    now = datetime.now(timezone.utc)
    link = DroneLink({"drone_id": 1, "port": 5760}, {"suspect_after_s": 3, "lost_after_s": 10})
    with link.lock:
        link.running = True  # mocked managed-link state; no thread or socket is started
        link.conn = object()
        link.last_heartbeat = time.monotonic()
        link.last_heartbeat_utc = stamp(now - timedelta(seconds=1))
        link.last_gps_utc = stamp(now - timedelta(seconds=1))
        link.lat, link.lon, link.alt_m = 19.076, 72.8777, 20.0
        link.battery_percent, link.armed = 82, False
    bridge = BrainRuntimeBridge(db_path, 1)
    app = create_app(tmp_path / "c-data", drone_links=[link])
    client = TestClient(app, client=("127.0.0.1", 50000))

    assert client.post("/api/route/upload", files={"file": (ROUTE.name, ROUTE.read_bytes())}).status_code == 200
    assert client.post("/api/route/stretches", json={
        "route_name": "Integrated mocked corridor", "start_chainage_km": 12.0,
        "stretch_length_m": 1000.0, "width_m": 30.0,
    }).status_code == 200
    monkeypatch.setenv("ASTRAGRID_BRAIN_DB_PATH", str(db_path))
    monkeypatch.setenv("ASTRAGRID_DRONE_CONFIG_PATH", str(DRONE_CONFIG))
    loaded = client.post("/api/brain/load-route")
    assert loaded.status_code == 200, loaded.text
    job_id = loaded.json()["job_id"]
    bridge.job_id = job_id

    planned = client.post("/api/brain/missions/proposals", json={"allocations": {"1": [1]}})
    assert planned.status_code == 200, planned.text
    proposal = planned.json()["proposals"][0]
    approval = client.post("/api/brain/missions/approve", json={
        "drone_id": proposal["drone_id"],
        "waypoints": [{**proposal["waypoints"][0], "alt_m": 30.0}],
    })
    assert approval.status_code == 200, approval.text
    mission = approval.json()
    approved_at = mission["approved_utc"]
    handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
    try:
        change_state(handle, job_id=job_id, stretch_id=1, to_state="assigned", reason="approved plan",
                     now_utc=approved_at, mission_id=mission["mission_id"])
        change_state(handle, job_id=job_id, stretch_id=1, to_state="in_progress", reason="operator started work",
                     now_utc=approved_at)
    finally:
        handle.close()

    sent = []
    monkeypatch.setattr("app.drone.mission.upload_mission", lambda conn, items: sent.append((conn, items)))
    monkeypatch.setenv("ASTRAGRID_ALLOW_MISSION_UPLOAD", "true")
    uploaded = client.post(f"/api/brain/missions/{mission['mission_id']}/send")
    assert uploaded.status_code == 200, uploaded.text
    assert sent and sent[0][0] is link.conn

    ground, air = mavutil.mavlink.MAV_LANDED_STATE_ON_GROUND, mavutil.mavlink.MAV_LANDED_STATE_IN_AIR
    flight_start = datetime.now(timezone.utc)
    link.observe_landed_state(ground, stamp(flight_start - timedelta(seconds=2)))
    link.observe_landed_state(air, stamp(flight_start - timedelta(seconds=1)))
    link.record_waypoint_reached(1)
    link.observe_landed_state(ground, stamp(flight_start + timedelta(seconds=10)))
    assert bridge.publish_once([link]) == {"snapshots": 1, "closed_windows": 1, "evidence": 1}
    assert not link.peek_closed_flight_windows() and not link.peek_evidence()
    assert bridge.publish_once([link]) == {"snapshots": 1, "closed_windows": 0, "evidence": 0}

    brain_evidence = client.get("/api/brain/evidence")
    assert brain_evidence.status_code == 200, brain_evidence.text
    evidence = brain_evidence.json()["records"]
    assert len(evidence) == 1
    evidence_id = evidence[0]["evidence_id"]
    assert evidence[0]["association"]["recorded"]["outcome"] == "matched"
    assert evidence[0]["association"]["recorded"]["mission_id"] == mission["mission_id"]

    dashboard_before = client.get("/api/dashboard").json()
    assert dashboard_before["telemetry_source"] == "brain"
    assert dashboard_before["stretches"][0]["state"] == "in_progress"
    assert dashboard_before["drones"][0]["battery_percent"] == 82
    settled = client.post(f"/api/brain/stretches/1/settle", json={
        "evidence_id": evidence_id, "reason": "matched drone evidence reviewed",
    })
    assert settled.status_code == 200, settled.text
    dashboard_after = client.get("/api/dashboard").json()
    assert dashboard_after["stretches"][0]["state"] == "confirmed"
    report = client.get("/api/reports/csv")
    assert report.status_code == 200 and b"confirmed" in report.content


def test_link_loss_then_operator_approved_recovery_handover_updates_brain_dashboard(tmp_path, monkeypatch):
    from app.brain.missions import approve_mission

    db_path = tmp_path / "brain.sqlite3"
    brain_store.create_database(db_path, busy_timeout_ms=5000)
    monkeypatch.setenv("ASTRAGRID_BRAIN_DB_PATH", str(db_path))
    monkeypatch.setenv("ASTRAGRID_DRONE_CONFIG_PATH", str(DRONE_CONFIG))
    client = TestClient(create_app(tmp_path / "c-data"), client=("127.0.0.1", 50000))
    assert client.post("/api/route/upload", files={"file": (ROUTE.name, ROUTE.read_bytes())}).status_code == 200
    assert client.post("/api/route/stretches", json={
        "route_name": "Recovery test", "start_chainage_km": 10.0,
        "stretch_length_m": 1000.0, "width_m": 30.0,
    }).status_code == 200
    loaded = client.post("/api/brain/load-route")
    assert loaded.status_code == 200, loaded.text
    job_id = loaded.json()["job_id"]
    handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
    lost_link = DroneLink({"drone_id": 1, "port": 5760}, {"suspect_after_s": 3, "lost_after_s": 8})
    lost_link.started_at = time.monotonic() - 20
    lost_link.armed = False
    bridge = BrainRuntimeBridge(db_path, job_id)
    assert bridge.publish_once([lost_link])["snapshots"] == 1
    assert lost_link.get_readonly_snapshot()["health"] == "lost"
    first = approve_mission(handle, job_id=job_id, drone_id=1,
                            waypoints=[{"lat": 19.076, "lon": 72.8777, "alt_m": 30.0}],
                            now_utc="2026-12-17T12:01:00.000Z")
    change_state(handle, job_id=job_id, stretch_id=1, to_state="assigned", reason="original plan",
                 now_utc="2026-12-17T12:01:00.000Z", mission_id=first.mission_id)
    change_state(handle, job_id=job_id, stretch_id=1, to_state="in_progress", reason="work started",
                 now_utc="2026-12-17T12:01:00.000Z")
    replacement = approve_mission(handle, job_id=job_id, drone_id=2,
                                  waypoints=[{"lat": 19.076, "lon": 72.8777, "alt_m": 30.0}],
                                  now_utc="2026-12-17T12:02:00.000Z")
    handle.close()

    client = TestClient(create_app(tmp_path / "c-data", ledger=BrainLedgerProvider(db_path, job_id),
                                   drone_links=[lost_link]), client=("127.0.0.1", 50000))
    refused = client.post("/api/brain/stretches/1/handover", json={
        "mission_id": replacement.mission_id, "operator_approved": False, "reason": "not approved",
    })
    assert refused.status_code == 409
    accepted = client.post("/api/brain/stretches/1/handover", json={
        "mission_id": replacement.mission_id, "operator_approved": True,
        "reason": "operator approved after original drone lost and disarmed",
    })
    assert accepted.status_code == 200, accepted.text
    dashboard = client.get("/api/dashboard").json()
    assert dashboard["drones"][0]["comm_health"] == "lost"
    stretch = next(item for item in dashboard["stretches"] if item["stretch_id"] == 1)
    assert (stretch["state"], stretch["drone_id"], stretch["trip"]) == ("assigned", 2, replacement.trip)
