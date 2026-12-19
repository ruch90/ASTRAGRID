"""Builds dashboard numbers from stretches (Person C geometry) + ledger (authority).

States always come from the ledger. If the ledger has no record for a stretch,
it is shown as "planned" and flagged ``ledger_has_record = False``.
Nothing here changes a ledger state.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from .chainage_service import format_km, km_marker
from .schemas import STRETCH_STATES, DroneStatus, LedgerSnapshot, RouteConfig, StretchRecord
from .time_utils import format_utc_millis, parse_utc_millis

# Freshness thresholds in seconds (assumptions - confirm with Person A).
COMM_LIVE_S = 10
COMM_DELAYED_S = 60
POSITION_CURRENT_S = 15
POSITION_AGING_S = 120


def parse_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return parse_utc_millis(ts)
    except ValueError:
        return None


def age_seconds(ts: str | None, now: datetime) -> float | None:
    dt = parse_utc(ts)
    return None if dt is None else max(0.0, (now - dt).total_seconds())


def comm_freshness(age: float | None) -> str:
    if age is None:
        return "unavailable"
    return "live" if age <= COMM_LIVE_S else "delayed" if age <= COMM_DELAYED_S else "lost"


def position_freshness(age: float | None) -> str:
    if age is None:
        return "unavailable"
    return "current" if age <= POSITION_CURRENT_S else "aging" if age <= POSITION_AGING_S else "stale"


def merge_stretches(config: RouteConfig, stretches: list[StretchRecord],
                    ledger: LedgerSnapshot) -> list[dict]:
    by_id = {s.stretch_id: s for s in ledger.stretches}
    rows = []
    for s in stretches:
        L = by_id.get(s.stretch_id)
        sk = km_marker(config.start_chainage_km, s.start_chainage_m)
        ek = km_marker(config.start_chainage_km, s.end_chainage_m)
        rows.append({
            "stretch_id": s.stretch_id,
            "start_chainage_m": s.start_chainage_m,
            "end_chainage_m": s.end_chainage_m,
            "length_m": round(s.end_chainage_m - s.start_chainage_m, 3),
            "start_km": sk, "end_km": ek,
            "start_km_label": format_km(sk), "end_km_label": format_km(ek),
            "state": L.state if L else "planned",
            "drone_id": L.drone_id if L else None,
            "trip": L.trip if L else None,
            "evidence_refs": list(L.evidence_refs) if L else [],
            "updated_at_utc": L.updated_at_utc if L else None,
            "ledger_has_record": L is not None,
        })
    return rows


def compute_totals(rows: list[dict], total_route_m: float, drone_count: int) -> dict:
    by_state = {st: {"count": 0, "length_m": 0.0} for st in STRETCH_STATES}
    parts: dict[str, list[float]] = {st: [] for st in STRETCH_STATES}
    for r in rows:
        by_state[r["state"]]["count"] += 1
        parts[r["state"]].append(r["length_m"])
    for st in STRETCH_STATES:
        by_state[st]["length_m"] = round(math.fsum(parts[st]), 3)
    confirmed = by_state["confirmed"]["length_m"]
    return {
        "total_route_m": round(total_route_m, 3),
        "confirmed_m": confirmed,
        "planned_m": by_state["planned"]["length_m"],
        "not_sure_m": by_state["not_sure"]["length_m"],
        "refly_m": by_state["refly_needed"]["length_m"],
        "total_stretches": len(rows),
        "drone_count": drone_count,
        "progress_percent": round(confirmed / total_route_m * 100, 1) if total_route_m else 0.0,
        "by_state": by_state,
    }


def drone_view(d: DroneStatus, now: datetime) -> dict:
    hb = age_seconds(d.last_heartbeat_utc, now)
    pos = age_seconds(d.position_timestamp_utc, now)
    out = d.model_dump()
    out.update({
        "heartbeat_age_s": hb, "heartbeat_freshness": comm_freshness(hb),
        "position_age_s": pos, "position_freshness": position_freshness(pos),
    })
    return out


def build_snapshot(imported, config: RouteConfig | None, stretches: list[StretchRecord] | None,
                   ledger: LedgerSnapshot, generated_at_utc: str | None) -> dict:
    now = datetime.now(timezone.utc)
    rows = merge_stretches(config, stretches, ledger) if config and stretches else []
    total_m = config.total_length_m if config else (imported.length_m if imported else 0.0)
    ids = {r["stretch_id"] for r in rows}
    unmatched = sorted(s.stretch_id for s in ledger.stretches if s.stretch_id not in ids) if rows else []
    events = sorted(ledger.events, key=lambda e: e.timestamp_utc, reverse=True)
    return {
        "server_time_utc": format_utc_millis(now),
        "ledger": {
            "source": ledger.source, "is_simulated": ledger.is_simulated,
            "label": ledger.label, "generated_at_utc": ledger.generated_at_utc,
            "unmatched_stretch_ids": unmatched,
        },
        "route": ({**config.model_dump(), "generated_at_utc": generated_at_utc} if config else None),
        "imported_route": (
            {"route_name": imported.route_name, "length_m": imported.length_m,
             "point_count": imported.point_count, "file_name": imported.file_name}
            if imported else None),
        "totals": compute_totals(rows, total_m, len(ledger.drones)),
        "stretches": rows,
        "drones": [drone_view(d, now) for d in ledger.drones],
        "events": [e.model_dump() for e in events],
        # Kept distinct from ledger events/references: these are offline fixture rows only.
        "simulated_evidence": [e.model_dump() for e in ledger.simulated_evidence],
    }
