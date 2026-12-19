"""Isolated integration tests for Person C's boundary to Person B's public API."""
import json
import io
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from app.brain import store as brain_store
from app.brain.ledger import get_ledger, load_stretches
from app.route_report.ledger_provider import BrainLedgerProvider
from app.route_report.server import create_app


SAMPLE_ROUTE = Path(__file__).resolve().parents[1] / "sample_data" / "railway_route.geojson"
DRONE_CONFIG = Path(__file__).resolve().parents[1] / "app" / "drone" / "drone_config.json"
ROUTE_REQUEST = {
    "route_name": "Isolated Brain integration test",
    "start_chainage_km": 10.0,
    "stretch_length_m": 1000.0,
    "width_m": 30.0,
}


def _seed_job(db_path: Path) -> int:
    brain_store.create_database(db_path, busy_timeout_ms=5000)
    client = TestClient(create_app(db_path.parent / "c-data"))
    assert client.post("/api/route/upload", files={"file": ("route.geojson", SAMPLE_ROUTE.read_bytes())}).status_code == 200
    assert client.post("/api/route/stretches", json=ROUTE_REQUEST).status_code == 200
    route = client.get("/api/route").json()
    handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
    try:
        result = load_stretches(
            handle,
            route=route["config"],
            stretch_records=route["stretches"],
            drone_config_name=DRONE_CONFIG.name,
            drone_config_bytes=DRONE_CONFIG.read_bytes(),
            now_utc="2026-12-17T12:00:00.000Z",
        )
    finally:
        handle.close()
    return result.job_id


def test_brain_dashboard_provider_uses_public_read_only_apis(tmp_path, monkeypatch):
    db_path = tmp_path / "brain.sqlite3"
    job_id = _seed_job(db_path)
    real_get_ledger = get_ledger
    observed = {}

    def checked_get_ledger(handle, *, job_id):
        observed["writable"] = handle.writable
        observed["query_only"] = handle.connection.execute("PRAGMA query_only").fetchone()[0]
        try:
            handle.connection.execute("CREATE TABLE must_not_be_created (id INTEGER)")
        except Exception:
            observed["write_refused"] = True
        else:
            observed["write_refused"] = False
        return real_get_ledger(handle, job_id=job_id)

    monkeypatch.setattr("app.brain.get_ledger", checked_get_ledger)
    snapshot = BrainLedgerProvider(db_path, job_id).get_snapshot()

    assert snapshot.source == "brain" and snapshot.is_simulated is False
    assert snapshot.drones == []
    assert len(snapshot.stretches) == 7
    assert all(item.state == "planned" and item.drone_id is None and item.trip is None for item in snapshot.stretches)
    assert observed == {"writable": False, "query_only": 1, "write_refused": True}


def test_explicit_route_handoff_calls_brain_public_api_once(tmp_path, monkeypatch):
    db_path = tmp_path / "brain.sqlite3"
    brain_store.create_database(db_path, busy_timeout_ms=5000)
    data_dir = tmp_path / "c-data"
    client = TestClient(create_app(data_dir))
    assert client.post("/api/route/upload", files={"file": ("route.geojson", SAMPLE_ROUTE.read_bytes())}).status_code == 200
    assert client.post("/api/route/stretches", json=ROUTE_REQUEST).status_code == 200
    monkeypatch.setenv("ASTRAGRID_BRAIN_DB_PATH", str(db_path))
    monkeypatch.setenv("ASTRAGRID_DRONE_CONFIG_PATH", str(DRONE_CONFIG))

    response = client.post("/api/brain/load-route")

    assert response.status_code == 200, response.text
    assert response.json()["stretch_count"] == 7
    assert "every call" in response.json()["message"]
    dashboard = client.get("/api/dashboard").json()
    assert dashboard["ledger"]["source"] == "brain"
    assert dashboard["ledger"]["is_simulated"] is False
    assert len(dashboard["stretches"]) == 7
    assert dashboard["totals"]["drone_count"] == 0
    assert "drone status is persisted by Brain" in dashboard["ledger"]["label"]
    assert {event["event_type"] for event in dashboard["events"]} == {"job_created", "stretch_loaded"}
    expected_mimes = {
        "pdf": "application/pdf",
        "csv": "text/csv",
        "geojson": "application/geo+json",
        "kml": "application/vnd.google-earth.kml+xml",
    }
    for file_format, mime in expected_mimes.items():
        report = client.get(f"/api/reports/{file_format}")
        assert report.status_code == 200
        assert report.headers["content-type"].startswith(mime)
        assert "attachment; filename=" in report.headers["content-disposition"]
        if file_format == "pdf":
            assert report.content.startswith(b"%PDF-") and report.content.rstrip().endswith(b"%%EOF")
        elif file_format == "csv":
            assert "brain" in report.content.decode("utf-8-sig")
        elif file_format == "geojson":
            assert json.loads(report.content)["astragrid"]["ledger_source"] == "brain"
        else:
            assert b"Ledger: Authoritative Brain ledger" in report.content
    handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
    try:
        assert len(get_ledger(handle, job_id=response.json()["job_id"])) == 7
    finally:
        handle.close()


def test_brain_read_provider_refuses_missing_database(tmp_path):
    from app.route_report.ledger_provider import LedgerUnavailableError

    try:
        BrainLedgerProvider(tmp_path / "missing.sqlite3", 1).get_snapshot()
    except LedgerUnavailableError as exc:
        assert "does not exist" in str(exc)
    else:
        raise AssertionError("Missing database was not refused")
    assert not (tmp_path / "missing.sqlite3").exists()


def test_only_brain_approved_complete_mission_reaches_mocked_a_sender(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from app.brain.missions import approve_mission
    from app.route_report.time_utils import format_utc_millis

    db_path = tmp_path / "brain.sqlite3"
    job_id = _seed_job(db_path)
    handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
    try:
        approved = approve_mission(
            handle, job_id=job_id, drone_id=1,
            waypoints=[{"lat": 19.3, "lon": 72.8, "alt_m": 30.0}],
            now_utc="2026-12-17T09:00:00.000Z",
        )
        incomplete = approve_mission(
            handle, job_id=job_id, drone_id=1,
            waypoints=[{"lat": 19.4, "lon": 72.9}],
            now_utc="2026-12-17T09:01:00.000Z",
        )
    finally:
        handle.close()

    class ManagedLink:
        from threading import RLock
        drone_id = 1
        running = True
        conn = object()
        connection_io_lock = RLock()

        def get_readonly_snapshot(self):
            now = format_utc_millis(datetime.now(timezone.utc))
            return {"drone_id": 1, "health": "fine", "armed": False,
                    "last_heartbeat_utc": now, "last_gps_utc": now,
                    "battery_percent": 80, "lat": 19.2, "lon": 72.7, "alt_m": 20.0}

    sent = []
    lock_held = []
    monkeypatch.setattr("app.drone.mission.upload_mission", lambda conn, items: (
        sent.append((conn, items)), lock_held.append(ManagedLink.connection_io_lock._is_owned())))
    monkeypatch.setenv("ASTRAGRID_BRAIN_DB_PATH", str(db_path))
    monkeypatch.setenv("ASTRAGRID_BRAIN_JOB_ID", str(job_id))
    monkeypatch.setenv("ASTRAGRID_ALLOW_MISSION_UPLOAD", "true")
    client = TestClient(create_app(tmp_path / "c-data", ledger=BrainLedgerProvider(db_path, job_id),
                                   drone_links=[ManagedLink()]), client=("127.0.0.1", 50000))

    unapproved = client.post("/api/brain/missions/999/send")
    assert unapproved.status_code == 409
    assert sent == []
    incomplete_response = client.post(f"/api/brain/missions/{incomplete.mission_id}/send")
    assert incomplete_response.status_code == 409
    assert "explicit finite altitude" in incomplete_response.json()["detail"]["message"]
    assert sent == []

    response = client.post(f"/api/brain/missions/{approved.mission_id}/send")
    assert response.status_code == 200, response.text
    assert response.json()["operator_authentication"] == "not_configured"
    assert response.json()["mission_upload"] == "accepted_by_drone"
    assert response.json()["trip"] == approved.trip == 1
    assert len(sent) == 1 and sent[0][0] is ManagedLink.conn
    assert lock_held == [True]
    assert sent[0][1][0]["lat"] == 19.2 and sent[0][1][0]["lon"] == 72.7
    assert sent[0][1][2]["lat"] == 19.3 and sent[0][1][2]["alt_m"] == 30.0


def test_sensitive_brain_actions_reject_non_loopback_clients(tmp_path, monkeypatch):
    client = TestClient(create_app(tmp_path / "remote-c-data"), client=("192.0.2.44", 50000))
    monkeypatch.setenv("ASTRAGRID_ALLOW_MISSION_UPLOAD", "true")
    responses = (
        client.post("/api/brain/missions/approve", json={"drone_id": 1, "waypoints": []}),
        client.post("/api/brain/missions/1/send"),
        client.post("/api/brain/stretches/1/settle", json={"evidence_id": 1, "reason": "test"}),
        client.post("/api/brain/stretches/1/handover", json={
            "mission_id": 1, "operator_approved": True, "reason": "test",
        }),
    )
    assert [response.status_code for response in responses] == [403, 403, 403, 403]
    assert all(response.json()["detail"]["code"] == "loopback_only" for response in responses)


def test_metadata_complete_media_uses_brain_evidence_api_and_b_owns_association(tmp_path, monkeypatch):
    db_path = tmp_path / "brain.sqlite3"
    brain_store.create_database(db_path, busy_timeout_ms=5000)
    client = TestClient(create_app(tmp_path / "c-data"))
    assert client.post("/api/route/upload", files={"file": ("route.geojson", SAMPLE_ROUTE.read_bytes())}).status_code == 200
    assert client.post("/api/route/stretches", json=ROUTE_REQUEST).status_code == 200
    monkeypatch.setenv("ASTRAGRID_BRAIN_DB_PATH", str(db_path))
    monkeypatch.setenv("ASTRAGRID_DRONE_CONFIG_PATH", str(DRONE_CONFIG))
    assert client.post("/api/brain/load-route").status_code == 200

    metadata = {
        "capture_timestamp_utc": "2026-12-17T07:30:00.123Z",
        "capture_time_raw": "2026:12:17 13:00:00",
        "timestamp_basis": "exif_with_offset",
        "latitude": None, "longitude": None, "camera_model": "Test camera",
        "width": 8, "height": 8, "warnings": [],
    }
    monkeypatch.setattr("app.route_report.media_service.read_photo_metadata", lambda _path: dict(metadata))
    image = io.BytesIO()
    Image.new("RGB", (8, 8), (50, 80, 100)).save(image, "JPEG")
    uploaded = client.post("/api/evidence/import", files={
        "files": ("site.jpg", image.getvalue(), "image/jpeg")
    }, data={"drone_id": "17"})
    local_id = uploaded.json()["accepted"][0]["evidence_id"]

    observed_read_handle = {}
    from app.brain import evidence_store
    real_get_evidence = evidence_store.get_evidence

    def checked_get_evidence(handle, *, job_id, evidence_id):
        observed_read_handle["writable"] = handle.writable
        observed_read_handle["query_only"] = handle.connection.execute("PRAGMA query_only").fetchone()[0]
        try:
            handle.connection.execute("CREATE TABLE c_must_not_write (id INTEGER)")
        except Exception:
            observed_read_handle["write_refused"] = True
        else:
            observed_read_handle["write_refused"] = False
        return real_get_evidence(handle, job_id=job_id, evidence_id=evidence_id)

    monkeypatch.setattr(evidence_store, "get_evidence", checked_get_evidence)
    forwarded = client.post(f"/api/brain/evidence/{local_id}")

    assert forwarded.status_code == 200, forwarded.text
    result = forwarded.json()
    assert result["status"] == "valid" and result["usable"] is True
    assert result["association"]["status"] == "not_eligible"
    assert "not associated" in result["association"]["reason"]
    assert result["readback_error"] is None
    assert result["authoritative_record"]["evidence_id"] == result["brain_evidence_id"]
    assert result["authoritative_record"]["validation_status"] == "valid"
    assert result["authoritative_record"]["association"]["recorded"] is None
    assert result["authoritative_record"]["association"]["computed"] is None
    assert observed_read_handle == {"writable": False, "query_only": 1, "write_refused": True}

    local = next(row for row in client.get("/api/evidence").json()["records"]
                 if row["evidence_id"] == local_id)
    assert local["brain_evidence_id"] == result["brain_evidence_id"]
    authoritative = client.get(f"/api/brain/evidence/{local_id}")
    assert authoritative.status_code == 200, authoritative.text
    authoritative_record = authoritative.json()["authoritative_record"]
    assert authoritative_record["file"] == local["stored_filename"]
    assert authoritative_record["drone_id"] == 17
    assert authoritative_record["time_utc"] == metadata["capture_timestamp_utc"]
    assert authoritative_record["association"]["recorded"] is None
    monkeypatch.undo()
    brain_list = client.get("/api/brain/evidence")
    assert brain_list.status_code == 200, brain_list.text
    assert brain_list.json()["source"] == "brain"
    assert any(item["evidence_id"] == result["brain_evidence_id"]
               for item in brain_list.json()["records"])
    handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
    try:
        from app.brain.evidence_store import get_evidence

        stored = get_evidence(handle, job_id=1, evidence_id=result["brain_evidence_id"])
        record = json.loads(stored.raw_record)
        assert record["drone_id"] == 17
        assert record["time_utc"] == metadata["capture_timestamp_utc"]
        assert record["camera_time_raw"] == metadata["capture_time_raw"]
        assert record["source"] == "photo_file" and record["type"] == "footage"
        # Re-open with B's query-only API and confirm the C read endpoint did not
        # create its attempted write table in the authoritative database.
        assert handle.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='c_must_not_write'"
        ).fetchone() is None
    finally:
        handle.close()
