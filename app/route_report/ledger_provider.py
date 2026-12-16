"""Ledger adapter interface.

Person C only READS a ledger. This module never changes stretch states.

- ``LedgerProvider``      : the interface the dashboard and reports depend on.
- ``SampleLedgerProvider``: clearly-labelled DEMO data (fictional, not telemetry).
- ``BrainLedgerProvider`` : placeholder for Person B's real Brain. NOT implemented:
  the real interface has not been provided, so nothing is invented here.

Select the provider with env var ASTRAGRID_LEDGER_PROVIDER = sample (default) | brain.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

from .schemas import DroneStatus, LedgerSnapshot, LedgerStretchState, OperationalEvent
from .time_utils import format_utc_millis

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
    """Placeholder for the real Brain (Person B). Intentionally not implemented.

    To integrate: implement ``get_snapshot`` so it reads the Brain's authoritative
    ledger through whatever interface Person B provides, and maps it into
    ``LedgerSnapshot``. See docs/brain_integration.md.
    """

    name = "brain"
    is_simulated = False

    def get_snapshot(self) -> LedgerSnapshot:
        raise LedgerUnavailableError(
            "The real Brain ledger provider is not connected yet. Person B's interface "
            "has not been supplied. Set ASTRAGRID_LEDGER_PROVIDER=sample to use demo data."
        )


def get_default_provider() -> LedgerProvider:
    choice = os.environ.get("ASTRAGRID_LEDGER_PROVIDER", "sample").strip().lower()
    if choice == "brain":
        return BrainLedgerProvider()
    return SampleLedgerProvider()
