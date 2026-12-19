
from __future__ import annotations

import json

import pytest

from app.brain import api, ledger, missions, store
from app.brain.tests.fake_data import build_stretch_records
from app.brain.tests.replay_helpers import ROUTE, T0
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS

NOW = "2026-12-12T13:00:00.000Z"
POSITION = (
    b'{"type":"position","drone_id":3,"time_utc":"2026-12-12T10:00:00.000Z",'
    b'"lat":19.0760,"lon":72.8777,"source":"live"}'
)


@pytest.fixture
def handle(tmp_path):
    opened = store.open_database(
        tmp_path / "brain.db", busy_timeout_ms=BUSY_TIMEOUT_MS
    )
    config = json.dumps({
        "settings": {},
        "drones": [{"drone_id": 1}, {"drone_id": 3}],
    }).encode()

    job_id = ledger.load_stretches(
        opened,
        route=ROUTE,
        stretch_records=build_stretch_records(),
        drone_config_name="drone_config.json",
        drone_config_bytes=config,
        now_utc=T0,
    ).job_id

    yield opened, job_id
    opened.close()


# Evidence tests

def test_valid_raw_evidence_is_imported_and_associated(handle):
    db, job_id = handle
    result = api.apply_evidence(
        db, job_id=job_id, now_utc=NOW, raw_bytes=POSITION
    )
    assert result.import_result.status == "valid"
    assert result.association_result is not None
    assert result.association_result.evidence_id == result.import_result.evidence_id


def test_duplicate_evidence_is_not_associated_again(handle):
    db, job_id = handle
    first = api.apply_evidence(
        db, job_id=job_id, now_utc=NOW, raw_bytes=POSITION
    )
    second = api.apply_evidence(
        db, job_id=job_id, now_utc=NOW, raw_bytes=POSITION
    )
    assert first.import_result.status == "valid"
    assert second.import_result.status == "duplicate"
    assert second.association_result is None


def test_rejected_evidence_is_not_associated(handle):
    db, job_id = handle
    result = api.apply_evidence(
        db, job_id=job_id, now_utc=NOW, raw_bytes=b"not json"
    )
    assert result.import_result.status == "rejected"
    assert result.association_result is None


def test_object_evidence_is_imported_and_associated(handle):
    db, job_id = handle
    record = {
        "type": "position",
        "drone_id": 3,
        "time_utc": "2026-12-12T10:00:00.000Z",
        "lat": 19.076,
        "lon": 72.8777,
        "source": "live",
    }
    result = api.apply_evidence(
        db, job_id=job_id, now_utc=NOW, record=record
    )
    assert result.import_result.status == "valid"
    assert result.association_result is not None


def test_association_failure_keeps_imported_evidence(handle, monkeypatch):
    db, job_id = handle

    def fail(*args, **kwargs):
        raise RuntimeError("simulated association failure")

    monkeypatch.setattr(api.evidence_association, "associate_evidence", fail)

    with pytest.raises(RuntimeError, match="simulated association failure"):
        api.apply_evidence(
            db, job_id=job_id, now_utc=NOW, raw_bytes=POSITION
        )

    count = db.connection.execute(
        "SELECT count(*) FROM evidence"
    ).fetchone()[0]
    assert count == 1


def test_exactly_one_input_is_required(handle):
    db, job_id = handle

    with pytest.raises(ValueError):
        api.apply_evidence(db, job_id=job_id, now_utc=NOW)

    with pytest.raises(ValueError):
        api.apply_evidence(
            db, job_id=job_id, now_utc=NOW,
            raw_bytes=POSITION, record={}
        )


# Mission planning tests

def test_plan_missions_returns_dry_run_proposal_without_writing(handle):
    db, job_id = handle
    stretch = ledger.get_ledger(db, job_id=job_id)[0]

    before = db.connection.execute(
        "SELECT count(*) FROM missions"
    ).fetchone()[0]

    result = api.plan_missions(
        db, job_id=job_id,
        allocations={1: [stretch.stretch_id]},
    )

    assert len(result) == 1
    assert result[0].drone_id == 1
    assert result[0].stretch_ids == (stretch.stretch_id,)
    assert result[0].waypoints == tuple(
        {"lat": lat, "lon": lon}
        for lat, lon in stretch.centreline_points
    )

    assert db.connection.execute(
        "SELECT count(*) FROM missions"
    ).fetchone()[0] == before


def test_plan_missions_rejects_unconfigured_drone(handle):
    db, job_id = handle
    stretch = ledger.get_ledger(db, job_id=job_id)[0]

    with pytest.raises(missions.DroneNotConfiguredError):
        api.plan_missions(
            db, job_id=job_id,
            allocations={2: [stretch.stretch_id]},
        )


def test_plan_missions_rejects_duplicate_stretch_allocation(handle):
    db, job_id = handle
    stretch = ledger.get_ledger(db, job_id=job_id)[0]

    with pytest.raises(ValueError, match="allocated more than once"):
        api.plan_missions(
            db, job_id=job_id,
            allocations={
                1: [stretch.stretch_id],
                3: [stretch.stretch_id],
            },
        )


def test_plan_missions_rejects_unknown_stretch(handle):
    db, job_id = handle

    with pytest.raises(ValueError, match="does not exist"):
        api.plan_missions(
            db, job_id=job_id,
            allocations={1: [999999]},
        )


# Drone update tests

def test_valid_drone_update_is_validated_and_returned():
    record = {
        "drone_id": 3,
        "health": "fine",
        "battery_percent": 85,
        "lat": 19.076,
        "lon": 72.8777,
        "alt_m": 100,
        "time_utc": "2026-12-12T10:00:00.000Z",
    }

    result = api.apply_drone_update(record=record)

    assert result.drone_id == 3
    assert result.health == "fine"
    assert result.battery_percent == 85.0
    assert result.lat == 19.076


def test_invalid_drone_update_is_rejected():
    record = {
        "drone_id": 3,
        "health": "unknown",
        "battery_percent": 85,
        "lat": 19.076,
        "lon": 72.8777,
        "alt_m": 100,
        "time_utc": "2026-12-12T10:00:00.000Z",
    }

    with pytest.raises(ValueError):
        api.apply_drone_update(record=record)

# Handover proposal tests

def assign_handover_stretch(db, job_id, *, not_sure=False):
    mission = missions.approve_mission(
        db, job_id=job_id, drone_id=1,
        waypoints=[{"lat": 19.0, "lon": 72.0}],
        now_utc=NOW,
    )
    ledger.change_state(
        db, job_id=job_id, stretch_id=1, to_state="assigned",
        reason="test assignment", now_utc=NOW,
        mission_id=mission.mission_id,
    )
    if not_sure:
        ledger.change_state(
            db, job_id=job_id, stretch_id=1, to_state="in_progress",
            reason="test takeoff", now_utc=NOW,
        )
        ledger.change_state(
            db, job_id=job_id, stretch_id=1, to_state="not_sure",
            reason="test uncertainty", now_utc=NOW,
        )
    return ledger.get_ledger(db, job_id=job_id)[0]


def test_handover_proposal_is_blocked_and_does_not_write(handle):
    db, job_id = handle
    stretch = assign_handover_stretch(db, job_id)

    before_events = db.connection.execute(
        "SELECT count(*) FROM events WHERE job_id = ?", (job_id,)
    ).fetchone()[0]
    before_ledger = ledger.get_ledger(db, job_id=job_id)

    result = api.propose_handover(
        db, job_id=job_id, stretch_id=stretch.stretch_id, new_drone_id=3,
    )

    assert result.current_drone_id == 1
    assert result.proposed_drone_id == 3
    assert result.eligible_for_ledger_transition is True
    assert result.approved is False
    assert "persisted lost-health snapshot" in result.reason
    assert ledger.get_ledger(db, job_id=job_id) == before_ledger
    assert db.connection.execute(
        "SELECT count(*) FROM events WHERE job_id = ?", (job_id,)
    ).fetchone()[0] == before_events


def test_handover_proposal_rejects_unconfigured_drone(handle):
    db, job_id = handle
    stretch = assign_handover_stretch(db, job_id)

    with pytest.raises(missions.DroneNotConfiguredError):
        api.propose_handover(
            db, job_id=job_id, stretch_id=stretch.stretch_id, new_drone_id=2,
        )


def test_handover_proposal_rejects_same_drone(handle):
    db, job_id = handle
    stretch = assign_handover_stretch(db, job_id)

    with pytest.raises(ValueError, match="must differ"):
        api.propose_handover(
            db, job_id=job_id, stretch_id=stretch.stretch_id, new_drone_id=1,
        )


def test_handover_proposal_marks_not_sure_ineligible(handle):
    db, job_id = handle
    stretch = assign_handover_stretch(db, job_id, not_sure=True)

    result = api.propose_handover(
        db, job_id=job_id, stretch_id=stretch.stretch_id, new_drone_id=3,
    )

    assert result.current_state == "not_sure"
    assert result.eligible_for_ledger_transition is False
    assert result.approved is False

def test_plan_missions_rejects_empty_allocations(handle):
    db, job_id = handle
    with pytest.raises(ValueError, match="non-empty mapping"):
        api.plan_missions(db, job_id=job_id, allocations={})


def test_plan_missions_rejects_boolean_drone_id(handle):
    db, job_id = handle
    with pytest.raises(ValueError, match="drone ID"):
        api.plan_missions(db, job_id=job_id, allocations={True: [1]})


def test_plan_missions_rejects_empty_stretch_list(handle):
    db, job_id = handle
    with pytest.raises(ValueError, match="non-empty list"):
        api.plan_missions(db, job_id=job_id, allocations={1: []})


def test_plan_missions_rejects_boolean_stretch_id(handle):
    db, job_id = handle
    with pytest.raises(ValueError, match="stretch ID"):
        api.plan_missions(db, job_id=job_id, allocations={1: [True]})
