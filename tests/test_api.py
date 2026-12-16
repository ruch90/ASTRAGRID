"""API tests (FastAPI TestClient, temporary data folder, sample ledger)."""
import io
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.route_report.ledger_provider import BrainLedgerProvider
from app.route_report.schemas import STRETCH_RECORD_FIELDS
from app.route_report.server import create_app

SAMPLE = Path(__file__).resolve().parents[1] / "sample_data"
CFG = {"route_name": "Test", "start_chainage_km": 10.5, "stretch_length_m": 1000, "width_m": 25}


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path))


def upload(client, name="r.geojson", data=None):
    data = data if data is not None else (SAMPLE / "railway_route.geojson").read_bytes()
    return client.post("/api/route/upload", files={"file": (name, data)})


def test_health(client):
    j = client.get("/api/health").json()
    assert j["status"] == "ok" and j["ledger_provider"] == {"name": "sample", "is_simulated": True}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", j["time_utc"])


def test_upload_then_generate_stretches(client):
    r = upload(client)
    assert r.status_code == 200
    j = r.json()
    assert j["imported"]["point_count"] == 26 and j["config"] is None
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", j["imported"]["imported_at_utc"])
    g = client.post("/api/route/stretches", json=CFG)
    assert g.status_code == 200
    body = g.json()
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", body["generated_at_utc"])
    assert len(body["stretches"]) == 7 and body["config"]["start_chainage_km"] == 10.5
    assert tuple(body["stretches"][0].keys()) == STRETCH_RECORD_FIELDS
    assert len(body["stretch_table"]) == 7 and len(body["corridor"]["features"]) == 7
    pure = client.get("/api/route/stretches").json()
    assert all(tuple(s.keys()) == STRETCH_RECORD_FIELDS for s in pure)


def test_validation_errors(client):
    bad = upload(client, "bad.geojson", b"{oops")
    assert bad.status_code == 400 and bad.json()["detail"]["code"] == "invalid_route"
    assert upload(client, "a.txt", b"x").status_code == 400
    assert client.post("/api/route/stretches", json=CFG).status_code == 409  # no route yet
    upload(client)
    zero = client.post("/api/route/stretches", json={**CFG, "stretch_length_m": 0})
    assert zero.status_code == 400 and "greater than 0" in zero.json()["detail"]["message"]
    assert client.post("/api/route/stretches", json={"route_name": "x"}).status_code == 422


def test_dashboard_sample_data(client):
    empty = client.get("/api/dashboard").json()
    assert empty["route"] is None and empty["totals"]["total_stretches"] == 0
    assert client.post("/api/demo/load").status_code == 200
    d = client.get("/api/dashboard").json()
    assert d["ledger"]["is_simulated"] is True and "SAMPLE" in d["ledger"]["label"]
    assert d["totals"]["confirmed_m"] == 2500.0 and d["totals"]["drone_count"] == 3
    assert {s["state"] for s in d["stretches"]} == {"planned", "assigned", "in_progress", "confirmed",
                                                    "not_sure", "refly_needed", "reassigned"}
    by_id = {x["drone_id"]: x for x in d["drones"]}
    d1, d2, d3 = by_id[1], by_id[2], by_id[3]
    assert d1["heartbeat_freshness"] == "live" and d1["position_freshness"] == "current"
    # fresh heartbeat but old GPS position must NOT look current
    assert d2["heartbeat_freshness"] == "live" and d2["position_freshness"] == "stale"
    # nulls stay null, never zero
    assert d3["battery_percent"] is None and d3["latitude"] is None and d3["altitude_m"] is None
    assert d3["heartbeat_freshness"] == "unavailable" and d3["position_freshness"] == "unavailable"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", d["events"][0]["timestamp_utc"])


def test_websocket_sends_snapshot(client):
    client.post("/api/demo/load")
    with client.websocket_connect("/ws/dashboard") as ws:
        msg = ws.receive_json()
        assert msg["totals"]["total_stretches"] == 13


@pytest.mark.parametrize("fmt,mime,start", [("pdf", "application/pdf", b"%PDF-"),
                                            ("csv", "text/csv", b"\xef\xbb\xbfstretch_id"),
                                            ("geojson", "application/geo+json", b"{"),
                                            ("kml", "application/vnd.google-earth.kml+xml", b"<?xml")])
def test_report_download(client, fmt, mime, start):
    assert client.get(f"/api/reports/{fmt}").status_code == 409  # nothing generated yet
    client.post("/api/demo/load")
    r = client.get(f"/api/reports/{fmt}")
    assert r.status_code == 200 and r.headers["content-type"].startswith(mime)
    assert "attachment" in r.headers["content-disposition"] and r.content.startswith(start)
    assert client.get("/api/reports/exe").status_code == 404


def test_evidence_import_and_list(client):
    b = io.BytesIO()
    Image.new("RGB", (8, 8)).save(b, "JPEG")
    r = client.post("/api/evidence/import", files=[("files", ("DRONE01_a.jpg", b.getvalue())),
                                                    ("files", ("bad.pdf", b"%PDF"))],
                    data={"drone_id": "42"})
    j = r.json()
    assert r.status_code == 200 and len(j["accepted"]) == 1 and len(j["rejected"]) == 1
    assert j["accepted"][0]["drone_id"] == 42
    only_bad = client.post("/api/evidence/import", files=[("files", ("bad.pdf", b"%PDF"))])
    assert only_bad.status_code == 400 and only_bad.json()["detail"]["code"] == "invalid_media"
    assert len(client.get("/api/evidence").json()["records"]) == 1


@pytest.mark.parametrize("drone_id", ["0", "256", "-1"])
def test_evidence_import_rejects_drone_ids_outside_mavlink_range(client, drone_id):
    b = io.BytesIO()
    Image.new("RGB", (8, 8)).save(b, "JPEG")
    response = client.post(
        "/api/evidence/import",
        files=[("files", ("valid.jpg", b.getvalue(), "image/jpeg"))],
        data={"drone_id": drone_id},
    )
    assert response.status_code == 422


@pytest.mark.parametrize("drone_id", ["1", "255"])
def test_evidence_import_accepts_drone_id_range_boundaries(client, drone_id):
    b = io.BytesIO()
    Image.new("RGB", (8, 8)).save(b, "JPEG")
    response = client.post(
        "/api/evidence/import",
        files=[("files", ("valid.jpg", b.getvalue(), "image/jpeg"))],
        data={"drone_id": drone_id},
    )
    assert response.status_code == 200
    assert response.json()["accepted"][0]["drone_id"] == int(drone_id)


def test_state_persists_between_server_restarts(tmp_path):
    c1 = TestClient(create_app(tmp_path))
    c1.post("/api/demo/load")
    c2 = TestClient(create_app(tmp_path))
    assert len(c2.get("/api/route").json()["stretches"]) == 13


def test_brain_provider_not_connected_gives_clear_error(tmp_path):
    c = TestClient(create_app(tmp_path, ledger=BrainLedgerProvider()))
    r = c.get("/api/dashboard")
    assert r.status_code == 503 and r.json()["detail"]["code"] == "ledger_unavailable"
    assert c.get("/api/health").status_code == 200
