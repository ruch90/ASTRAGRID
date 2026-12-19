"""Person C's read-only adapter for the simulated A JSONL fixtures."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.route_report.ledger_provider import (
    LedgerUnavailableError,
    OfflineFeedLedgerProvider,
    SAMPLE_DATA_DIR,
)
from app.route_report.offline_feed import OfflineFeedError, read_offline_feed
from app.route_report.server import create_app


FIXTURE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


def _write_feed(root: Path, telemetry: list[dict], evidence: list[dict] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "drone_updates.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in telemetry), encoding="utf-8"
    )
    (root / "evidence_records.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in evidence or []), encoding="utf-8"
    )
    return root


def _telemetry(**overrides):
    return {
        "drone_id": 1,
        "health": "fine",
        "battery_percent": None,
        "lat": None,
        "lon": None,
        "alt_m": None,
        "time_utc": "2026-12-02T06:00:00Z",
        **overrides,
    }


def test_checked_in_fake_feed_is_read_without_modifying_fixtures():
    drones, evidence = read_offline_feed(FIXTURE_DIR)
    assert len(drones) == 3
    assert len(evidence) == 19
    assert all(row.is_simulated for row in evidence)
    # The fixture only contains time_utc; it is not promoted to either freshness field.
    assert all(row.last_heartbeat_utc is None and row.position_timestamp_utc is None for row in drones)
    assert next(row for row in drones if row.drone_id == 1).battery_percent == 88.0


def test_malformed_jsonl_is_rejected_with_file_and_line(tmp_path):
    feed = _write_feed(tmp_path / "feed", [_telemetry()])
    with (feed / "drone_updates.jsonl").open("a", encoding="utf-8") as stream:
        stream.write('{"drone_id":\n')
    with pytest.raises(OfflineFeedError, match=r"drone_updates\.jsonl:2: invalid JSON"):
        read_offline_feed(feed)


@pytest.mark.parametrize("drone_id", [0, 256, -1, "1", True])
def test_invalid_drone_ids_are_rejected(tmp_path, drone_id):
    feed = _write_feed(tmp_path / "feed", [_telemetry(drone_id=drone_id)])
    with pytest.raises(OfflineFeedError, match="drone_id must be an integer from 1 through 255"):
        read_offline_feed(feed)


@pytest.mark.parametrize("drone_id", [1, 255])
def test_drone_id_range_boundaries_are_accepted(tmp_path, drone_id):
    feed = _write_feed(tmp_path / "feed", [_telemetry(drone_id=drone_id)])
    drones, evidence = read_offline_feed(feed)
    assert [drone.drone_id for drone in drones] == [drone_id]
    assert evidence == []


@pytest.mark.parametrize("drone_id", [0, 256, -1, "1", True])
def test_invalid_evidence_drone_ids_are_rejected(tmp_path, drone_id):
    evidence = [{"type": "footage", "drone_id": drone_id,
                 "time_utc": "2026-12-02T06:00:00Z", "source": "video_file"}]
    feed = _write_feed(tmp_path / "feed", [_telemetry()], evidence)
    with pytest.raises(OfflineFeedError, match="drone_id must be an integer from 1 through 255"):
        read_offline_feed(feed)


def test_null_sensors_remain_null_and_source_time_does_not_create_freshness(tmp_path):
    feed = _write_feed(tmp_path / "feed", [_telemetry()])
    drones, _ = read_offline_feed(feed)
    drone = drones[0]
    assert (drone.battery_percent, drone.latitude, drone.longitude, drone.altitude_m) == (None,) * 4
    assert drone.last_heartbeat_utc is None
    assert drone.position_timestamp_utc is None


def test_provider_labels_fixtures_simulated_and_keeps_evidence_separate(tmp_path):
    feed = _write_feed(
        tmp_path / "feed",
        [_telemetry()],
        [{"type": "footage", "drone_id": 1, "time_utc": "2026-12-02T06:00:00Z",
          "lat": None, "file": "clip.mp4", "duration_s": 2, "source": "video_file"}],
    )
    snapshot = OfflineFeedLedgerProvider(sample_dir=SAMPLE_DATA_DIR, feed_dir=feed).get_snapshot()
    assert snapshot.source == "offline_feed" and snapshot.is_simulated
    assert "SIMULATED OFFLINE FEED" in snapshot.label
    assert len(snapshot.simulated_evidence) == 1
    assert snapshot.simulated_evidence[0].source_timestamp_raw == "2026-12-02T06:00:00Z"
    assert not any("offline-evidence" in ref for stretch in snapshot.stretches for ref in stretch.evidence_refs)


def test_dashboard_api_delivers_simulated_feed_without_freshness_inference(tmp_path):
    feed = _write_feed(
        tmp_path / "feed",
        [_telemetry()],
        [{"type": "position", "drone_id": 1, "time_utc": "2026-12-02T06:00:00Z",
          "lat": 19.1, "lon": 72.8, "source": "flight_log"}],
    )
    provider = OfflineFeedLedgerProvider(sample_dir=SAMPLE_DATA_DIR, feed_dir=feed)
    with TestClient(create_app(tmp_path / "appdata", ledger=provider)) as client:
        health = client.get("/api/health").json()
        response = client.get("/api/dashboard")
    assert health["ledger_provider"] == {"name": "offline_feed", "is_simulated": True}
    assert response.status_code == 200
    body = response.json()
    assert body["ledger"]["source"] == "offline_feed" and body["ledger"]["is_simulated"] is True
    assert "SIMULATED OFFLINE FEED" in body["ledger"]["label"]
    drone = next(item for item in body["drones"] if item["drone_id"] == 1)
    assert drone["battery_percent"] is None
    assert drone["last_heartbeat_utc"] is None and drone["position_timestamp_utc"] is None
    assert drone["heartbeat_freshness"] == "unavailable"
    assert drone["position_freshness"] == "unavailable"
    assert body["simulated_evidence"][0]["is_simulated"] is True
    assert body["simulated_evidence"][0]["source_timestamp_raw"] == "2026-12-02T06:00:00Z"
    assert body["events"]  # sample-ledger events remain distinct from evidence metadata
    assert all(not event["event_id"].startswith("offline-evidence-") for event in body["events"])


def test_invalid_feed_surfaces_as_unavailable_instead_of_partial_data(tmp_path):
    feed = _write_feed(tmp_path / "feed", [_telemetry(drone_id=0)])
    provider = OfflineFeedLedgerProvider(sample_dir=SAMPLE_DATA_DIR, feed_dir=feed)
    with pytest.raises(LedgerUnavailableError, match="Offline simulated feed is invalid"):
        provider.get_snapshot()
