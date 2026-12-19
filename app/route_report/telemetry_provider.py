"""Person C adapter for already-owned Person A DroneLink instances.

This adapter only reads A's snapshot method. It does not construct links,
open MAVLink connections, start threads, or send vehicle messages.
"""
from __future__ import annotations

from collections.abc import Iterable

from .schemas import DroneStatus


class DroneLinkTelemetryProvider:
    """Read snapshots from DroneLinks started and owned by the host application."""

    name = "live"

    def __init__(self, links: Iterable[object]):
        self._links = tuple(links)
        for link in self._links:
            if not callable(getattr(link, "get_readonly_snapshot", None)):
                raise TypeError("Every drone link must expose get_readonly_snapshot().")

    def get_drones(self) -> list[DroneStatus]:
        result = []
        seen: set[int] = set()
        for link in self._links:
            value = link.get_readonly_snapshot()
            if not isinstance(value, dict):
                raise ValueError("DroneLink snapshot must be a mapping.")
            drone_id = value.get("drone_id")
            if drone_id in seen:
                raise ValueError(f"Duplicate drone ID in live telemetry: {drone_id!r}.")
            seen.add(drone_id)
            result.append(DroneStatus(
                drone_id=drone_id,
                name=f"Drone {drone_id}",
                battery_percent=value.get("battery_percent"),
                # A's health() reports "fine" during its startup grace period
                # before any heartbeat is received. Do not present that as a
                # confirmed communication status without a heartbeat timestamp.
                comm_health=(value.get("health")
                             if value.get("last_heartbeat_utc") is not None else None),
                latitude=value.get("lat"),
                longitude=value.get("lon"),
                altitude_m=value.get("alt_m"),
                armed=value.get("armed"),
                last_heartbeat_utc=value.get("last_heartbeat_utc"),
                position_timestamp_utc=value.get("last_gps_utc"),
            ))
        return result

    def get_managed_link(self, drone_id: int) -> object:
        """Return the already-owned link reference for a controlled sender handoff."""
        for link in self._links:
            if getattr(link, "drone_id", None) == drone_id:
                return link
        raise KeyError(drone_id)
