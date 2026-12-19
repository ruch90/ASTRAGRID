"""Data shapes used by Person C's module.

IMPORTANT
- ``StretchRecord`` is the agreed C-to-B contract: EXACTLY eight fields.
- ``RouteConfig`` is the agreed route-level configuration.
- Everything under "Ledger DTOs" is Person C's *own adapter format* for reading
  a ledger. It is NOT Person B's schema. The real Brain provider must map the
  Brain's data into these shapes (see ledger_provider.py).
"""
from __future__ import annotations

from typing import Annotated, Literal, Optional, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator

from .time_utils import validate_utc_millis

DroneId = Annotated[StrictInt, Field(ge=1, le=255)]
TripNumber = Annotated[StrictInt, Field(ge=1)]

# --------------------------------------------------------------------------
# Agreed contracts
# --------------------------------------------------------------------------
StretchState = Literal[
    "planned",
    "assigned",
    "in_progress",
    "confirmed",
    "not_sure",
    "refly_needed",
    "reassigned",
]
STRETCH_STATES: tuple[str, ...] = get_args(StretchState)
OperationalEventType = Literal[
    "job_created",
    "stretch_loaded",
    "state_change",
    "mission_approved",
    "window_linked",
    "window_relinked_by_operator",
    "window_unlinked_by_operator",
    "evidence_linked",
    "evidence_assigned_by_operator",
    "evidence_cleared_by_operator",
]
OPERATIONAL_EVENT_TYPES: tuple[str, ...] = get_args(OperationalEventType)

STRETCH_RECORD_FIELDS: tuple[str, ...] = (
    "stretch_id",
    "start_chainage_m",
    "end_chainage_m",
    "centreline_points",
    "width_m",
    "state",
    "drone_id",
    "trip",
)


class RouteConfig(BaseModel):
    """Route-level configuration (agreed contract)."""

    route_id: StrictStr
    route_name: str
    start_chainage_km: float  # actual railway kilometre marker of internal 0.0 m
    total_length_m: float
    stretch_length_m: float
    width_m: float  # TOTAL corridor width, centred on the centreline

    @field_validator("route_id")
    @classmethod
    def route_id_must_be_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("route_id must be a non-blank string.")
        return value


class StretchRecord(BaseModel):
    """C -> B stretch record. EXACTLY eight fields. Do not add fields."""

    model_config = ConfigDict(extra="forbid")

    stretch_id: StrictInt
    start_chainage_m: float
    end_chainage_m: float
    centreline_points: list[list[float]]  # [[latitude, longitude], ...]
    width_m: float
    state: StretchState = "planned"
    drone_id: Optional[DroneId] = None
    trip: Optional[TripNumber] = None


# --------------------------------------------------------------------------
# Route import result (Person C internal)
# --------------------------------------------------------------------------
class ImportedRoute(BaseModel):
    import_id: str
    file_name: str
    file_size_bytes: int
    file_format: Literal["geojson", "kml"]
    route_name: str
    point_count: int
    length_m: float
    # GeoJSON order: [longitude, latitude]
    coordinates_lonlat: list[list[float]]
    # Leaflet-ready: [[south, west], [north, east]]
    bounds: list[list[float]]
    warnings: list[str] = Field(default_factory=list)
    imported_at_utc: str

    @field_validator("imported_at_utc")
    @classmethod
    def validate_imported_at(cls, value: str) -> str:
        return validate_utc_millis(value)


# --------------------------------------------------------------------------
# Ledger DTOs (Person C adapter format - NOT Person B's schema)
# --------------------------------------------------------------------------
class LedgerStretchState(BaseModel):
    stretch_id: int
    state: StretchState
    drone_id: Optional[DroneId] = None
    trip: Optional[TripNumber] = None
    evidence_refs: list[str] = Field(default_factory=list)
    updated_at_utc: Optional[str] = None

    @field_validator("updated_at_utc")
    @classmethod
    def validate_updated_at(cls, value: str | None) -> str | None:
        return validate_utc_millis(value)


class DroneStatus(BaseModel):
    drone_id: DroneId
    name: Optional[str] = None
    battery_percent: Optional[float] = None
    comm_health: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    altitude_m: Optional[float] = None
    flight_mode: Optional[str] = None
    armed: Optional[bool] = None
    last_heartbeat_utc: Optional[str] = None  # communication freshness
    position_timestamp_utc: Optional[str] = None  # GPS position freshness (separate!)

    @field_validator("last_heartbeat_utc", "position_timestamp_utc")
    @classmethod
    def validate_drone_times(cls, value: str | None) -> str | None:
        return validate_utc_millis(value)


class OperationalEvent(BaseModel):
    event_id: str
    timestamp_utc: str
    event_type: OperationalEventType
    description: str
    drone_id: Optional[DroneId] = None
    stretch_id: Optional[int] = None

    @field_validator("timestamp_utc")
    @classmethod
    def validate_event_time(cls, value: str) -> str:
        return validate_utc_millis(value)


class SimulatedEvidenceMetadata(BaseModel):
    """Offline fixture metadata; never an authoritative Brain evidence association."""

    model_config = ConfigDict(extra="forbid")

    record_id: StrictStr
    evidence_type: Literal["footage", "position", "waypoint_reached"]
    drone_id: DroneId
    source_timestamp_raw: StrictStr
    source: Literal["live", "flight_log", "video_file"]
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    waypoint: Optional[StrictInt] = None
    file: Optional[StrictStr] = None
    duration_s: Optional[float] = None
    is_simulated: Literal[True] = True


class LedgerSnapshot(BaseModel):
    source: str  # "sample", "offline_feed" or "brain"
    is_simulated: bool
    label: str
    generated_at_utc: str
    stretches: list[LedgerStretchState]
    drones: list[DroneStatus]
    events: list[OperationalEvent]
    simulated_evidence: list[SimulatedEvidenceMetadata] = Field(default_factory=list)

    @field_validator("generated_at_utc")
    @classmethod
    def validate_snapshot_time(cls, value: str) -> str:
        return validate_utc_millis(value)
