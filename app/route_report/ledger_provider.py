"""Ledger adapter interface.

Person C only READS a ledger. This module never changes stretch states.

- ``LedgerProvider``      : the interface the dashboard and reports depend on.
- ``SampleLedgerProvider``: clearly-labelled DEMO data (fictional, not telemetry).
- ``OfflineFeedLedgerProvider``: simulated telemetry/evidence fixtures plus the
  fictional sample stretch ledger.
- ``BrainLedgerProvider`` : read-only adapter for Person B's public Brain APIs.

Select with ASTRAGRID_LEDGER_PROVIDER = offline_feed (default) | sample | brain.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

from .schemas import DroneStatus, LedgerSnapshot, LedgerStretchState, OperationalEvent
from .time_utils import format_utc_millis
from .offline_feed import OfflineFeedError, read_offline_feed

SAMPLE_DATA_DIR = Path(__file__).resolve().parents[2] / "sample_data"


class LedgerUnavailableError(RuntimeError):
    """The ledger could not be read."""


class LedgerProvider(Protocol):
    name: str
    is_simulated: bool

    def get_snapshot(self) -> LedgerSnapshot: ...


def _iso(dt: datetime) -> str:
    return format_utc_millis(dt)


class SampleLedgerProvider:
    """DEMO provider. Reads sample_data/*.json; times are relative to 'now'."""

    name = "sample"
    is_simulated = True

    def __init__(self, sample_dir: Path | None = None):
        self.sample_dir = Path(sample_dir) if sample_dir else SAMPLE_DATA_DIR

    def _load(self, filename: str) -> dict:
        try:
            return json.loads((self.sample_dir / filename).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LedgerUnavailableError(f"Cannot read sample file {filename}: {exc}")

    def get_snapshot(self) -> LedgerSnapshot:
        now = datetime.now(timezone.utc)
        ledger = self._load("sample_ledger.json")
        events_doc = self._load("sample_events.json")

        stretches = []
        for s in ledger["stretches"]:
            mins = s.get("updated_minutes_ago")
            stretches.append(LedgerStretchState(
                stretch_id=s["stretch_id"], state=s["state"], drone_id=s.get("drone_id"),
                trip=s.get("trip"), evidence_refs=s.get("evidence_refs", []),
                updated_at_utc=_iso(now - timedelta(minutes=mins)) if mins is not None else None,
            ))

        drones = []
        for d in ledger["drones"]:
            hb, pos = d.get("heartbeat_seconds_ago"), d.get("position_seconds_ago")
            drones.append(DroneStatus(
                drone_id=d["drone_id"], name=d.get("name"),
                battery_percent=d.get("battery_percent"), comm_health=d.get("comm_health"),
                latitude=d.get("latitude"), longitude=d.get("longitude"),
                altitude_m=d.get("altitude_m"), flight_mode=d.get("flight_mode"),
                last_heartbeat_utc=_iso(now - timedelta(seconds=hb)) if hb is not None else None,
                position_timestamp_utc=_iso(now - timedelta(seconds=pos)) if pos is not None else None,
            ))

        events = []
        for i, e in enumerate(events_doc["events"], start=1):
            events.append(OperationalEvent(
                event_id=f"demo-event-{i:03d}",
                timestamp_utc=_iso(now - timedelta(minutes=e["minutes_ago"])),
                event_type=e["event_type"], description=e["description"],
                drone_id=e.get("drone_id"), stretch_id=e.get("stretch_id"),
            ))

        return LedgerSnapshot(
            source="sample", is_simulated=True,
            label="SAMPLE LEDGER - fictional demonstration data, not real flight data",
            generated_at_utc=_iso(now), stretches=stretches, drones=drones, events=events,
        )


class BrainLedgerProvider:
    """Read one selected Brain job through B's public APIs and a read-only handle.

    The provider never creates a database and never opens a writable connection.
    Set ASTRAGRID_BRAIN_DB_PATH and ASTRAGRID_BRAIN_JOB_ID explicitly.
    """

    name = "brain"
    is_simulated = False

    def __init__(self, db_path: str | Path | None = None, job_id: int | None = None):
        self.db_path = Path(db_path) if db_path is not None else None
        self.job_id = job_id

    def select_job(self, db_path: str | Path, job_id: int) -> None:
        """Select the job just returned by the explicit C -> B load operation."""
        self.db_path = Path(db_path)
        self.job_id = job_id

    def get_snapshot(self) -> LedgerSnapshot:
        from app.brain import get_drone_statuses, get_events, get_ledger
        from app.brain import store as brain_store

        db_path = self.db_path or (Path(os.environ["ASTRAGRID_BRAIN_DB_PATH"])
                                   if os.environ.get("ASTRAGRID_BRAIN_DB_PATH") else None)
        raw_job_id = self.job_id if self.job_id is not None else os.environ.get("ASTRAGRID_BRAIN_JOB_ID")
        if db_path is None or raw_job_id is None:
            raise LedgerUnavailableError(
                "Brain dashboard requires explicit ASTRAGRID_BRAIN_DB_PATH and "
                "ASTRAGRID_BRAIN_JOB_ID settings."
            )
        try:
            job_id = int(raw_job_id)
            if job_id < 1 or str(job_id) != str(raw_job_id):
                raise ValueError("job ID must be a positive integer")
            if not db_path.is_file():
                raise FileNotFoundError("configured Brain database does not exist")
            connection = brain_store.connect(db_path, busy_timeout_ms=5000, read_only=True)
            try:
                if connection.execute("PRAGMA application_id").fetchone()[0] != brain_store.schema.APPLICATION_ID:
                    raise ValueError("configured file is not an AstraGrid Brain database")
                if connection.execute("PRAGMA user_version").fetchone()[0] != brain_store.schema.SCHEMA_VERSION:
                    raise ValueError("configured Brain schema version is unsupported")
                findings = brain_store.check_schema(connection)
                if findings:
                    raise ValueError("Brain schema check failed: " + "; ".join(x.message for x in findings))
                if connection.execute("PRAGMA query_only").fetchone()[0] != 1:
                    raise ValueError("SQLite did not enable query_only mode")
                handle = brain_store.StoreHandle(db_path, connection, writable=False, findings=())
                try:
                    brain_stretches = get_ledger(handle, job_id=job_id)
                    brain_events = get_events(handle, job_id=job_id)
                    brain_drones = get_drone_statuses(handle, job_id=job_id)
                finally:
                    handle.close()
            except BaseException:
                connection.close()
                raise
        except Exception as exc:
            raise LedgerUnavailableError(f"Cannot read selected Brain job: {exc}") from exc

        generated = format_utc_millis(datetime.now(timezone.utc))
        try:
            stretches = [LedgerStretchState(
                stretch_id=item.stretch_id,
                state=item.state.value,
                drone_id=item.drone_id,
                trip=item.trip,
                evidence_refs=[],  # B's public Stretch DTO does not expose evidence references.
                updated_at_utc=None,  # B's public Stretch DTO does not expose row update time.
            ) for item in brain_stretches]
            events = [OperationalEvent(
                event_id=f"brain-event-{item.seq}",
                timestamp_utc=item.time_utc,
                event_type=item.kind,
                description=item.reason or item.kind.replace("_", " "),
                drone_id=item.drone_id,
                stretch_id=item.stretch_id,
            ) for item in brain_events]
            drones = [DroneStatus(
                drone_id=item.drone_id,
                name=f"Drone {item.drone_id}",
                battery_percent=item.battery_percent,
                comm_health=item.health,
                latitude=item.lat,
                longitude=item.lon,
                altitude_m=item.alt_m,
                armed=item.armed,
                last_heartbeat_utc=item.last_heartbeat_utc,
                position_timestamp_utc=item.last_gps_utc,
            ) for item in brain_drones]
        except Exception as exc:
            raise LedgerUnavailableError(
                "Brain data cannot be represented under the current Person C contracts; "
                f"no record was rewritten: {exc}"
            ) from exc
        return LedgerSnapshot(
            source="brain", is_simulated=False,
            label=f"Authoritative Brain ledger · job {job_id}; drone status is persisted by Brain",
            generated_at_utc=generated, stretches=stretches, drones=drones, events=events,
        )


class OfflineFeedLedgerProvider:
    """Compose the fictional sample stretch ledger with read-only JSONL fixtures."""

    name = "offline_feed"
    is_simulated = True

    def __init__(self, sample_dir: Path | None = None, feed_dir: Path | None = None):
        self.sample = SampleLedgerProvider(sample_dir)
        self.feed_dir = Path(feed_dir or sample_dir or SAMPLE_DATA_DIR)

    def get_snapshot(self) -> LedgerSnapshot:
        snapshot = self.sample.get_snapshot()
        try:
            drones, evidence = read_offline_feed(self.feed_dir)
        except OfflineFeedError as exc:
            raise LedgerUnavailableError(f"Offline simulated feed is invalid: {exc}") from exc
        return snapshot.model_copy(update={
            "source": self.name,
            "is_simulated": True,
            "label": (
                "SIMULATED OFFLINE FEED: drone/evidence JSONL fixtures; stretch states and events "
                "are fictional sample data. No live telemetry or Brain evidence associations."
            ),
            "drones": drones,
            "simulated_evidence": evidence,
        })


def get_default_provider() -> LedgerProvider:
    choice = os.environ.get("ASTRAGRID_LEDGER_PROVIDER", "offline_feed").strip().lower()
    if choice == "brain":
        return BrainLedgerProvider()
    if choice == "sample":
        return SampleLedgerProvider()
    if choice == "offline_feed":
        return OfflineFeedLedgerProvider()
    return SampleLedgerProvider()
