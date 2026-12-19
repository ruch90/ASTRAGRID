
"""Public orchestration API for AstraGrid Brain."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Optional

from app.brain import contracts, evidence_association, evidence_store, ledger, missions, telemetry
from app.brain.store import StoreHandle


_MISSING = object()


@dataclass(frozen=True)
class AppliedEvidence:
    import_result: evidence_store.ImportResult
    association_result: Optional[evidence_association.AssociationResult]


@dataclass(frozen=True)
class MissionProposal:
    drone_id: int
    stretch_ids: tuple[int, ...]
    waypoints: tuple[dict[str, float], ...]


def apply_evidence(
    handle: StoreHandle,
    *,
    job_id: object,
    now_utc: object,
    raw_bytes: object = _MISSING,
    record: object = _MISSING,
) -> AppliedEvidence:
    """Import evidence and associate it when the imported row is valid.

    Import and association are separate transactions. If association fails,
    the successfully imported evidence remains stored.
    """
    if (raw_bytes is _MISSING) == (record is _MISSING):
        raise ValueError("Supply exactly one of raw_bytes or record.")

    if raw_bytes is not _MISSING:
        imported = evidence_store.import_evidence(
            handle, job_id=job_id, raw_bytes=raw_bytes, now_utc=now_utc
        )
    else:
        imported = evidence_store.import_evidence_object(
            handle, job_id=job_id, record=record, now_utc=now_utc
        )

    if not imported.usable:
        return AppliedEvidence(imported, None)

    associated = evidence_association.associate_evidence(
        handle,
        job_id=job_id,
        evidence_id=imported.evidence_id,
        now_utc=now_utc,
    )
    return AppliedEvidence(imported, associated)


def plan_missions(
    handle: StoreHandle,
    *,
    job_id: object,
    allocations: object,
) -> tuple[MissionProposal, ...]:
    """Validate caller-provided allocations and return mission proposals.

    This is a dry run: it does not approve missions or change ledger states.
    """
    if not isinstance(allocations, Mapping) or not allocations:
        raise ValueError("allocations must be a non-empty mapping.")

    job = ledger._whole_number(job_id, "job_id", "mission planning")
    current_stretches = ledger.get_ledger(handle, job_id=job)
    stretches = {stretch.stretch_id: stretch for stretch in current_stretches}

    row = handle.connection.execute(
        "SELECT drone_config_bytes FROM jobs WHERE job_id = ?", (job,)
    ).fetchone()

    if row is None:
        raise ledger.JobNotFoundError(f"Job {job} does not exist.")

    configured = missions.configured_drones(row[0])
    used_stretches: set[int] = set()
    proposals: list[MissionProposal] = []

    for drone_id, stretch_ids in allocations.items():
        if (
            isinstance(drone_id, bool)
            or not isinstance(drone_id, int)
            or drone_id < 0
        ):
            raise ValueError("Every drone ID must be a whole number of 0 or more.")

        if drone_id not in configured:
            raise missions.DroneNotConfiguredError(
                f"Drone {drone_id} is not configured for job {job}."
            )

        if not isinstance(stretch_ids, (list, tuple)) or not stretch_ids:
            raise ValueError(
                f"Drone {drone_id} must have a non-empty list of stretch IDs."
            )

        checked_ids: list[int] = []
        waypoints: list[dict[str, float]] = []

        for stretch_id in stretch_ids:
            if (
                isinstance(stretch_id, bool)
                or not isinstance(stretch_id, int)
                or stretch_id < 1
            ):
                raise ValueError("Every stretch ID must be a whole number of 1 or more.")

            if stretch_id in used_stretches:
                raise ValueError(
                    f"Stretch {stretch_id} is allocated more than once."
                )

            stretch = stretches.get(stretch_id)
            if stretch is None:
                raise ValueError(
                    f"Stretch {stretch_id} does not exist in job {job}."
                )

            if stretch.state.value not in (
                "planned",
                "refly_needed",
                "reassigned",
            ):
                raise ValueError(
                    f"Stretch {stretch_id} cannot be planned from "
                    f"state {stretch.state.value}."
                )

            used_stretches.add(stretch_id)
            checked_ids.append(stretch_id)

            waypoints.extend(
                {"lat": lat, "lon": lon}
                for lat, lon in stretch.centreline_points
            )

        if not 1 <= len(waypoints) <= missions.MAX_WAYPOINTS:
            raise ValueError(
                f"Drone {drone_id} has {len(waypoints)} waypoints; "
                f"the limit is {missions.MAX_WAYPOINTS}."
            )

        proposals.append(
            MissionProposal(
                drone_id=drone_id,
                stretch_ids=tuple(checked_ids),
                waypoints=tuple(waypoints),
            )
        )

    return tuple(proposals)

def apply_drone_update(*, record: Mapping[str, object]) -> contracts.DroneUpdate:
    """Validate and return a drone update; does not persist or apply telemetry."""
    return contracts.parse_drone_update(record)


def persist_drone_update(handle: StoreHandle, *, job_id: object, record: object, received_utc: object) -> telemetry.DroneStatus:
    """Persist an A snapshot through Brain's checked, append-only telemetry store."""
    return telemetry.persist_drone_snapshot(
        handle, job_id=job_id, record=record, received_utc=received_utc
    )

@dataclass(frozen=True)
class HandoverProposal:
    job_id: int
    stretch_id: int
    current_drone_id: int
    proposed_drone_id: int
    current_state: str
    eligible_for_ledger_transition: bool
    approved: bool
    reason: str


def propose_handover(
    handle: StoreHandle,
    *,
    job_id: object,
    stretch_id: object,
    new_drone_id: object,
) -> HandoverProposal:
    """Return a read-only handover assessment; never changes ledger state."""
    job = ledger._whole_number(job_id, "job_id", "handover proposal")
    stretch_key = ledger._whole_number(
        stretch_id, "stretch_id", "handover proposal"
    )
    drone = ledger._whole_number(
        new_drone_id, "new_drone_id", "handover proposal"
    )

    if stretch_key < 1:
        raise ValueError("stretch_id must be 1 or more.")

    stretches = {
        item.stretch_id: item
        for item in ledger.get_ledger(handle, job_id=job)
    }
    stretch = stretches.get(stretch_key)
    if stretch is None:
        raise ValueError(f"Stretch {stretch_key} does not exist in job {job}.")

    row = handle.connection.execute(
        "SELECT drone_config_bytes FROM jobs WHERE job_id = ?", (job,)
    ).fetchone()
    if row is None:
        raise ledger.JobNotFoundError(f"Job {job} does not exist.")

    configured = missions.configured_drones(row[0])
    if drone not in configured:
        raise missions.DroneNotConfiguredError(
            f"Drone {drone} is not configured for job {job}."
        )

    current_drone = stretch.drone_id
    if current_drone is None:
        raise ValueError(
            f"Stretch {stretch_key} has no currently assigned drone."
        )
    if drone == current_drone:
        raise ValueError("The proposed drone must differ from the current drone.")

    state = stretch.state.value
    eligible = state in ("assigned", "in_progress")
    status = handle.connection.execute(
        "SELECT health, armed FROM drone_status WHERE job_id = ? AND drone_id = ? "
        "ORDER BY status_id DESC LIMIT 1", (job, current_drone),
    ).fetchone()

    if not eligible:
        reason = (
            f"State {state!r} cannot transition to reassigned under "
            "the current ledger rules."
        )
    else:
        if status != ("lost", 0):
            reason = ("Handover is blocked until Brain has a persisted lost-health snapshot and a known disarmed "
                      "status for the original drone; explicit operator approval is also required.")
        else:
            reason = ("Original drone is reported lost and disarmed in Brain; explicit operator approval and an "
                      "approved replacement mission are required.")

    return HandoverProposal(
        job_id=job,
        stretch_id=stretch_key,
        current_drone_id=current_drone,
        proposed_drone_id=drone,
        current_state=state,
        eligible_for_ledger_transition=eligible,
        approved=False,
        reason=reason,
    )
