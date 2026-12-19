"""Brain persistence contract for A's nullable telemetry snapshots."""
import pytest

from app.brain import store
from app.brain.errors import ContractError
from app.brain.ledger import DatabaseReadOnlyError
from app.brain.telemetry import get_drone_statuses, persist_drone_snapshot
from app.brain.tests.replay_helpers import T1, new_job_db
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS

JOB_TIME = T1


@pytest.fixture
def handle(tmp_path):
    value = store.open_database(new_job_db(tmp_path / "brain.sqlite3"), busy_timeout_ms=BUSY_TIMEOUT_MS)
    yield value
    value.close()


def snapshot(**updates):
    return {
        "drone_id": 7, "health": "suspect", "armed": None, "battery_percent": None,
        "lat": 19.2, "lon": 72.9, "alt_m": None,
        "last_heartbeat_utc": "2026-12-17T10:00:00.123Z",
        "last_gps_utc": None,
        **updates,
    }


def test_persists_nullable_values_and_separate_freshness_timestamps(handle):
    stored = persist_drone_snapshot(handle, job_id=1, record=snapshot(), received_utc=JOB_TIME)
    assert stored.drone_id == 7
    assert stored.battery_percent is None and stored.alt_m is None
    assert stored.last_heartbeat_utc == "2026-12-17T10:00:00.123Z"
    assert stored.last_gps_utc is None
    assert get_drone_statuses(handle, job_id=1) == (stored,)


def test_repeated_unchanged_snapshot_is_idempotent_and_changed_snapshot_appends(handle):
    first = persist_drone_snapshot(handle, job_id=1, record=snapshot(), received_utc=JOB_TIME)
    repeated = persist_drone_snapshot(handle, job_id=1, record=snapshot(), received_utc="2026-12-17T10:00:01.000Z")
    assert repeated == first
    changed = persist_drone_snapshot(
        handle, job_id=1, record=snapshot(battery_percent=75.0),
        received_utc="2026-12-17T10:00:02.000Z",
    )
    assert changed.status_id > first.status_id
    assert get_drone_statuses(handle, job_id=1) == (changed,)
    assert handle.connection.execute("SELECT count(*) FROM drone_status").fetchone()[0] == 2


@pytest.mark.parametrize("drone_id", [0, 256, -1, True, "7"])
def test_rejects_invalid_drone_ids(handle, drone_id):
    with pytest.raises(ContractError, match="1 through 255"):
        persist_drone_snapshot(handle, job_id=1, record=snapshot(drone_id=drone_id), received_utc=JOB_TIME)


@pytest.mark.parametrize("timestamp", ["2026-12-17T10:00:00Z", "2026-12-17T10:00:00.12Z"])
def test_rejects_non_p12_non_null_heartbeat_time(handle, timestamp):
    with pytest.raises(ContractError, match="YYYY-MM-DDTHH:MM:SS.mmmZ"):
        persist_drone_snapshot(
            handle, job_id=1, record=snapshot(last_heartbeat_utc=timestamp), received_utc=JOB_TIME
        )


def test_read_only_handle_can_read_but_cannot_persist(handle):
    persist_drone_snapshot(handle, job_id=1, record=snapshot(), received_utc=JOB_TIME)
    connection = store.connect(handle.path, busy_timeout_ms=BUSY_TIMEOUT_MS, read_only=True)
    readonly = store.StoreHandle(handle.path, connection, writable=False, findings=())
    try:
        assert len(get_drone_statuses(readonly, job_id=1)) == 1
        with pytest.raises(DatabaseReadOnlyError):
            persist_drone_snapshot(readonly, job_id=1, record=snapshot(), received_utc=JOB_TIME)
    finally:
        readonly.close()
