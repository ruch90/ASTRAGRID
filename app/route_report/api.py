"""HTTP + WebSocket endpoints for Person C's module.

``create_router(ctx)`` returns an APIRouter. server.py mounts it in a standalone
dev app; the shared AstraGrid app can ``include_router`` it instead (no second
FastAPI app is required).
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from fastapi import (APIRouter, File, Form, HTTPException, Request, Response, UploadFile,
                     WebSocket, WebSocketDisconnect)
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from . import __version__
from .chainage_service import (StretchConfigError, corridor_geojson, generate_stretches,
                               stretch_table)
from .dashboard_service import build_snapshot, drone_view
from .ledger_provider import (SAMPLE_DATA_DIR, BrainLedgerProvider, LedgerProvider,
                              LedgerUnavailableError)
from .media_service import MediaService, MediaValidationError, ffprobe_available
from .report_service import (build_report_data, make_csv, make_geojson, make_kml, make_pdf,
                             report_filename)
from .route_service import MAX_ROUTE_FILE_BYTES, RouteImportError, parse_route_file
from .store import RouteStore
from .time_utils import format_utc_millis, validate_utc_millis

DEMO_DEFAULTS = {"route_name": "DEMO - Fictional Rail Corridor", "start_chainage_km": 123.4,
                 "stretch_length_m": 500.0, "width_m": 30.0}
SNAPSHOT_INTERVAL_S = 3


@dataclass
class Context:
    store: RouteStore
    media: MediaService
    ledger: LedgerProvider
    telemetry: object | None = None
    telemetry_publisher: object | None = None


class StretchRequest(BaseModel):
    route_name: str
    start_chainage_km: float
    stretch_length_m: float
    width_m: float


class SettlementRequest(BaseModel):
    evidence_id: int
    reason: str


class HandoverApprovalRequest(BaseModel):
    mission_id: int
    operator_approved: bool
    reason: str


class MissionPlanRequest(BaseModel):
    allocations: dict[int, list[int]]


class MissionApprovalRequest(BaseModel):
    drone_id: int
    waypoints: list[dict[str, object]]
    speed_ms: float | None = None


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _require_loopback_operator(request: Request) -> None:
    """Limit sensitive operator-like actions to direct loopback requests.

    This is a network-surface guard, not authentication: any local process can
    still make these requests, and a local reverse proxy must not expose them.
    """
    client = request.client
    try:
        address = ipaddress.ip_address(client.host) if client is not None else None
    except ValueError:
        address = None
    if address is None or not address.is_loopback:
        raise _err(403, "loopback_only", "This action accepts loopback requests only; no user authentication is configured.")


def _brain_selection(ctx: Context) -> tuple[Path, int]:
    """Resolve the explicitly selected Brain database and job without creating either."""
    db_value = os.environ.get("ASTRAGRID_BRAIN_DB_PATH")
    if isinstance(ctx.ledger, BrainLedgerProvider) and ctx.ledger.db_path is not None:
        db_value = str(ctx.ledger.db_path)
    if not db_value or not Path(db_value).is_file():
        raise _err(503, "brain_database_missing", "Set ASTRAGRID_BRAIN_DB_PATH to an existing Brain database.")
    raw_job = os.environ.get("ASTRAGRID_BRAIN_JOB_ID")
    if isinstance(ctx.ledger, BrainLedgerProvider) and ctx.ledger.job_id is not None:
        raw_job = str(ctx.ledger.job_id)
    if raw_job is None or not raw_job.isdecimal() or int(raw_job) < 1:
        raise _err(503, "brain_job_not_selected", "A valid Brain job ID is required.")
    return Path(db_value), int(raw_job)


def _read_brain_evidence(ctx: Context, *, job_id: int, evidence_id: int) -> dict:
    """Read one authoritative Brain evidence row and associations using B's query API."""
    from app.brain import store as brain_store
    from app.brain.evidence_association import computed_association, recorded_association
    from app.brain.evidence_store import get_evidence

    db_path, _ = _brain_selection(ctx)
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
            row = get_evidence(handle, job_id=job_id, evidence_id=evidence_id)
            recorded = recorded_association(handle, job_id=job_id, evidence_id=evidence_id)
            computed = computed_association(handle, job_id=job_id, evidence_id=evidence_id)
        finally:
            handle.close()
    except BaseException:
        connection.close()
        raise

    return _brain_evidence_payload(row, recorded, computed)


def _brain_evidence_payload(row, recorded, computed) -> dict:
    def association_dict(value):
        if value is None:
            return None
        result = dict(value.__dict__)
        if "covering" in result:
            result["covering"] = [list(item) for item in result["covering"]]
        return result

    return {
        "evidence_id": row.evidence_id,
        "job_id": row.job_id,
        "type": row.type,
        "drone_id": row.drone_id,
        "time_utc": row.time_utc,
        "lat": str(row.lat) if isinstance(row.lat, Decimal) else None,
        "lon": str(row.lon) if isinstance(row.lon, Decimal) else None,
        "waypoint": row.waypoint,
        "file": row.file,
        "duration_s": str(row.duration_s) if isinstance(row.duration_s, Decimal) else None,
        "source": row.source,
        "camera_time_raw": row.camera_time_raw,
        "imported_utc": row.imported_utc,
        "validation_status": row.validation_status,
        "validation_notes": row.validation_notes,
        "content_hash": row.content_hash,
        "duplicate_of": row.duplicate_of,
        "corrects_evidence_id": row.corrects_evidence_id,
        "association": {
            "recorded": association_dict(recorded),
            "computed": association_dict(computed),
        },
    }


def _read_brain_evidence_for_job(ctx: Context, *, job_id: int) -> list[dict]:
    """Read the selected job's Brain evidence and current associations, query-only."""
    from app.brain import get_evidence_for_job
    from app.brain import store as brain_store
    from app.brain.evidence_association import computed_association, recorded_association

    db_path, _ = _brain_selection(ctx)
    connection = brain_store.connect(db_path, busy_timeout_ms=5000, read_only=True)
    try:
        if connection.execute("PRAGMA application_id").fetchone()[0] != brain_store.schema.APPLICATION_ID:
            raise ValueError("configured file is not an AstraGrid Brain database")
        if connection.execute("PRAGMA user_version").fetchone()[0] != brain_store.schema.SCHEMA_VERSION:
            raise ValueError("Brain schema version is unsupported")
        findings = brain_store.check_schema(connection)
        if findings:
            raise ValueError("Brain schema check failed: " + "; ".join(x.message for x in findings))
        if connection.execute("PRAGMA query_only").fetchone()[0] != 1:
            raise ValueError("SQLite did not enable query_only mode")
        handle = brain_store.StoreHandle(db_path, connection, writable=False, findings=())
        try:
            records = get_evidence_for_job(handle, job_id=job_id)
            return [_brain_evidence_payload(
                row,
                recorded_association(handle, job_id=job_id, evidence_id=row.evidence_id),
                computed_association(handle, job_id=job_id, evidence_id=row.evidence_id),
            ) for row in records]
        finally:
            handle.close()
    except BaseException:
        connection.close()
        raise


def create_router(ctx: Context) -> APIRouter:
    r = APIRouter()

    def snapshot() -> dict:
        try:
            ledger = ctx.ledger.get_snapshot()
        except LedgerUnavailableError as exc:
            raise _err(503, "ledger_unavailable", str(exc))
        s = ctx.store
        result = build_snapshot(s.imported, s.config, s.stretches, ledger, s.generated_at_utc)
        if ctx.telemetry is not None and not (ledger.source == "brain" and ledger.drones):
            try:
                result["drones"] = [drone_view(drone, datetime.now(timezone.utc))
                                     for drone in ctx.telemetry.get_drones()]
                result["totals"]["drone_count"] = len(result["drones"])
            except Exception as exc:
                raise _err(503, "telemetry_unavailable", f"Cannot read Person A telemetry snapshot: {exc}")
            result["telemetry_source"] = "live"
        elif ledger.source == "brain" and ledger.drones:
            result["telemetry_source"] = "brain"
        else:
            result["telemetry_source"] = "simulated" if ledger.is_simulated else "unavailable"
        return result

    def route_payload() -> dict:
        s = ctx.store
        imported = None
        if s.imported:
            imported = s.imported.model_dump()
        return {
            "imported": imported,
            "config": s.config.model_dump() if s.config else None,
            "stretches": [x.model_dump() for x in s.stretches],  # exact 8-field contract
            "stretch_table": stretch_table(s.config, s.stretches) if s.config else [],
            "corridor": s.corridor,
            "generated_at_utc": s.generated_at_utc,
        }

    def do_generate(req: StretchRequest) -> dict:
        if not ctx.store.imported:
            raise _err(409, "no_route", "Import a route file first.")
        try:
            cfg, stretches = generate_stretches(ctx.store.imported, req.route_name,
                                                req.start_chainage_km, req.stretch_length_m, req.width_m)
        except StretchConfigError as exc:
            raise _err(400, "invalid_stretch_config", str(exc))
        ctx.store.set_generated(cfg, stretches, corridor_geojson(stretches, cfg.width_m))
        return route_payload()

    @r.get("/api/health")
    def health():
        return {"status": "ok", "service": "astragrid-route-report", "version": __version__,
                "time_utc": format_utc_millis(datetime.now(timezone.utc)),
                "ledger_provider": {"name": ctx.ledger.name, "is_simulated": ctx.ledger.is_simulated},
                "brain_telemetry_persistence": {
                    "enabled": ctx.telemetry_publisher is not None,
                    "last_error": getattr(ctx.telemetry_publisher, "last_error", None),
                },
                "ffprobe_available": ffprobe_available()}

    # ---- F1
    @r.post("/api/route/upload")
    async def upload_route(file: UploadFile = File(...)):
        data = await file.read(MAX_ROUTE_FILE_BYTES + 1)
        try:
            route = parse_route_file(file.filename or "", data)
        except RouteImportError as exc:
            raise _err(400, "invalid_route", str(exc))
        ctx.store.set_imported(route, data)
        return route_payload()

    # ---- F2
    @r.post("/api/route/stretches")
    def create_stretches(req: StretchRequest):
        return do_generate(req)

    @r.get("/api/route")
    def get_route():
        return route_payload()

    @r.get("/api/route/stretches")
    def get_stretch_records():
        """Pure C-to-B contract: exactly eight fields per stretch."""
        return [x.model_dump() for x in ctx.store.stretches]

    @r.post("/api/brain/load-route")
    def load_route_into_brain():
        """Explicitly create one Brain job from the current C route.

        Brain's public load_stretches() contract creates a new job on each call;
        this endpoint is deliberately never invoked automatically during route generation.
        """
        from app.brain import load_stretches
        from app.brain import store as brain_store

        s = ctx.store
        if not s.config or not s.stretches:
            raise _err(409, "no_stretches", "Generate route stretches before loading a Brain job.")
        db_value = os.environ.get("ASTRAGRID_BRAIN_DB_PATH")
        if not db_value:
            raise _err(503, "brain_not_configured", "Set ASTRAGRID_BRAIN_DB_PATH to an existing Brain database.")
        db_path = Path(db_value)
        if not db_path.is_file():
            raise _err(503, "brain_database_missing", "Configured Brain database must already exist; this endpoint will not create it.")
        config_value = os.environ.get("ASTRAGRID_DRONE_CONFIG_PATH")
        if not config_value:
            raise _err(503, "drone_config_not_configured", "Set ASTRAGRID_DRONE_CONFIG_PATH to the drone config approved for this Brain job.")
        config_path = Path(config_value)
        try:
            config_bytes = config_path.read_bytes()
        except OSError as exc:
            raise _err(503, "drone_config_unavailable", f"Cannot read configured drone configuration: {exc}")
        try:
            handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
            try:
                if not handle.writable or handle.findings:
                    details = "; ".join(item.message for item in handle.findings) or "database is read-only"
                    raise _err(503, "brain_database_unavailable", details)
                loaded = load_stretches(
                    handle,
                    route=s.config.model_dump(),
                    stretch_records=[item.model_dump() for item in s.stretches],
                    drone_config_name=config_path.name,
                    drone_config_bytes=config_bytes,
                    now_utc=format_utc_millis(datetime.now(timezone.utc)),
                )
            finally:
                handle.close()
        except HTTPException:
            raise
        except Exception as exc:
            raise _err(422, "brain_route_rejected", str(exc))
        if isinstance(ctx.ledger, BrainLedgerProvider):
            ctx.ledger.select_job(db_path, loaded.job_id)
        else:
            ctx.ledger = BrainLedgerProvider(db_path, loaded.job_id)
        if ctx.telemetry is not None:
            # The route load creates the job ID. Attach the existing A links
            # to that exact job for background persistence; no second link
            # manager or database owner is created.
            from .brain_runtime import BrainRuntimeBridge
            ctx.telemetry_publisher = BrainRuntimeBridge(db_path, loaded.job_id)
        return {
            "job_id": loaded.job_id,
            "route_id": loaded.route.route_id,
            "stretch_count": len(loaded.stretches),
            "state": "loaded",
            "message": "Brain creates a new job for every call to this endpoint.",
        }

    @r.post("/api/demo/load")
    def load_demo():
        """Loads the bundled FICTIONAL demo route and demo evidence metadata."""
        path = Path(SAMPLE_DATA_DIR) / "railway_route.geojson"
        data = path.read_bytes()
        ctx.store.set_imported(parse_route_file(path.name, data), data)
        do_generate(StretchRequest(**DEMO_DEFAULTS))
        samples = json.loads((Path(SAMPLE_DATA_DIR) / "sample_evidence.json").read_text("utf-8"))
        ctx.media.replace_sample_records(samples["records"])
        return route_payload()

    # ---- F11
    @r.get("/api/dashboard")
    def dashboard():
        return snapshot()

    @r.websocket("/ws/dashboard")
    async def dashboard_ws(ws: WebSocket):
        await ws.accept()
        try:
            while True:
                try:
                    await ws.send_json(snapshot())
                except HTTPException as exc:
                    await ws.send_json({"error": exc.detail})
                try:  # wait for a client "refresh" message or the interval
                    await asyncio.wait_for(ws.receive_text(), timeout=SNAPSHOT_INTERVAL_S)
                except asyncio.TimeoutError:
                    pass
        except WebSocketDisconnect:
            return

    # ---- F16
    @r.post("/api/evidence/import")
    async def import_evidence(
        files: list[UploadFile] = File(...),
        drone_id: int | None = Form(None, ge=1, le=255),
    ):
        accepted, rejected = [], []
        for f in files:
            try:
                # File I/O, image decoding, and ffprobe are blocking operations.
                accepted.append(await run_in_threadpool(
                    ctx.media.import_stream, f.filename or "", f.file, drone_id))
            except MediaValidationError as exc:
                rejected.append({"filename": f.filename, "error": str(exc)})
        if not accepted and rejected:
            raise HTTPException(status_code=400, detail={
                "code": "invalid_media", "message": rejected[0]["error"], "rejected": rejected})
        return {"accepted": accepted, "rejected": rejected}

    @r.get("/api/evidence")
    def list_evidence():
        return {"records": ctx.media.list_records()}

    @r.post("/api/brain/evidence/{evidence_id}")
    def import_evidence_to_brain(evidence_id: str):
        """Submit one metadata-complete local media record through Brain's API.

        Brain owns ingestion validation and any association decision. Media lacking
        a known UTC capture time or drone ID remains local and is not guessed here.
        """
        from app.brain import apply_evidence
        from app.brain import store as brain_store

        local = next((item for item in ctx.media.list_records()
                      if item.get("evidence_id") == evidence_id), None)
        if local is None:
            raise _err(404, "evidence_not_found", "No local evidence record has that ID.")
        if local.get("is_sample") or local.get("evidence_source") != "operator_upload":
            raise _err(409, "evidence_not_real", "Only an operator-uploaded original can be submitted to Brain.")
        drone_id = local.get("drone_id")
        if type(drone_id) is not int or not 1 <= drone_id <= 255:
            raise _err(409, "evidence_drone_unknown", "Evidence has no valid integer drone ID; it remains local.")
        capture_time = local.get("capture_timestamp_utc")
        try:
            capture_time = validate_utc_millis(capture_time)
        except (TypeError, ValueError) as exc:
            raise _err(409, "evidence_time_unknown", f"Evidence has no verified P12 UTC capture time; it remains local. {exc}")

        db_path_value = os.environ.get("ASTRAGRID_BRAIN_DB_PATH")
        if isinstance(ctx.ledger, BrainLedgerProvider) and ctx.ledger.db_path is not None:
            db_path_value = str(ctx.ledger.db_path)
        if not db_path_value or not Path(db_path_value).is_file():
            raise _err(503, "brain_database_missing", "Set ASTRAGRID_BRAIN_DB_PATH to an existing Brain database.")
        job_value = os.environ.get("ASTRAGRID_BRAIN_JOB_ID")
        if isinstance(ctx.ledger, BrainLedgerProvider) and ctx.ledger.job_id is not None:
            job_value = str(ctx.ledger.job_id)
        try:
            if job_value is None or not job_value.isdecimal() or int(job_value) < 1:
                raise ValueError("job ID must be a positive integer")
            job_id = int(job_value)
        except ValueError as exc:
            raise _err(503, "brain_job_not_selected", f"A valid Brain job ID is required. {exc}")

        media_type = local.get("evidence_type")
        if media_type not in ("photo", "video"):
            raise _err(409, "evidence_type_invalid", "Local evidence type cannot be mapped to Brain footage.")
        record = {
            "type": "footage",
            "drone_id": drone_id,
            "time_utc": capture_time,
            "lat": local.get("latitude"),
            "lon": local.get("longitude"),
            "waypoint": None,
            "file": local.get("stored_filename"),
            "duration_s": local.get("duration_s") if media_type == "video" else None,
            "source": "video_file" if media_type == "video" else "photo_file",
            "camera_time_raw": local.get("capture_time_raw"),
        }
        try:
            handle = brain_store.open_database(db_path_value, busy_timeout_ms=5000)
            try:
                if not handle.writable or handle.findings:
                    raise _err(503, "brain_database_unavailable", "Brain database checks require a read-only repair before evidence import.")
                result = apply_evidence(
                    handle, job_id=job_id, record=record,
                    now_utc=format_utc_millis(datetime.now(timezone.utc)),
                )
            finally:
                handle.close()
        except HTTPException:
            raise
        except Exception as exc:
            raise _err(422, "brain_evidence_rejected", str(exc))
        brain_id = result.import_result.evidence_id
        try:
            ctx.media.set_brain_evidence_id(evidence_id, brain_id)
        except KeyError:
            # The Brain intake already succeeded; do not hide that success if
            # the local intake index changed between lookup and cross-reference.
            pass
        try:
            authoritative_record = _read_brain_evidence(ctx, job_id=job_id, evidence_id=brain_id)
            readback_error = None
        except Exception as exc:
            authoritative_record = None
            readback_error = str(exc)
        return {
            "local_evidence_id": evidence_id,
            "brain_evidence_id": brain_id,
            "status": result.import_result.status,
            "usable": result.import_result.usable,
            "authoritative_record": authoritative_record,
            "readback_error": readback_error,
            "association": (
                {"status": result.association_result.status,
                 "outcome": result.association_result.computed.outcome
                 if result.association_result.computed else None,
                 "reason": result.association_result.computed.reason
                 if result.association_result.computed else result.association_result.note}
                if result.association_result else None
            ),
        }

    @r.get("/api/brain/evidence/{evidence_id}")
    def read_brain_evidence(evidence_id: str):
        """Read the Brain record linked to a local upload; never queries C's media as authority."""
        local = next((item for item in ctx.media.list_records()
                      if item.get("evidence_id") == evidence_id), None)
        if local is None:
            raise _err(404, "evidence_not_found", "No local evidence record has that ID.")
        brain_id = local.get("brain_evidence_id")
        if type(brain_id) is not int or brain_id < 1:
            raise _err(404, "brain_evidence_not_linked", "This local upload has no Brain evidence record.")
        try:
            db_path, job_id = _brain_selection(ctx)
            record = _read_brain_evidence(ctx, job_id=job_id, evidence_id=brain_id)
        except HTTPException:
            raise
        except Exception as exc:
            raise _err(503, "brain_evidence_unavailable", f"Cannot read authoritative Brain evidence: {exc}")
        return {"local_evidence_id": evidence_id, "brain_database": db_path.name,
                "brain_evidence_id": brain_id, "authoritative_record": record}

    @r.get("/api/brain/evidence")
    def list_brain_evidence():
        """Read all evidence arrivals for the selected Brain job through B's read APIs."""
        try:
            db_path, job_id = _brain_selection(ctx)
            records = _read_brain_evidence_for_job(ctx, job_id=job_id)
        except HTTPException:
            raise
        except Exception as exc:
            raise _err(503, "brain_evidence_unavailable", f"Cannot read authoritative Brain evidence: {exc}")
        return {"source": "brain", "job_id": job_id, "brain_database": db_path.name,
                "records": records}

    @r.post("/api/brain/missions/proposals")
    def plan_brain_missions(req: MissionPlanRequest):
        """Return Person B's dry-run mission proposals through a query-only Brain handle."""
        from app.brain import plan_missions
        from app.brain import store as brain_store
        try:
            db_path, job_id = _brain_selection(ctx)
            connection = brain_store.connect(db_path, busy_timeout_ms=5000, read_only=True)
            try:
                if connection.execute("PRAGMA application_id").fetchone()[0] != brain_store.schema.APPLICATION_ID:
                    raise ValueError("configured file is not an AstraGrid Brain database")
                if connection.execute("PRAGMA user_version").fetchone()[0] != brain_store.schema.SCHEMA_VERSION:
                    raise ValueError("Brain schema version is unsupported")
                findings = brain_store.check_schema(connection)
                if findings or connection.execute("PRAGMA query_only").fetchone()[0] != 1:
                    raise ValueError("Brain read-only schema checks failed")
                handle = brain_store.StoreHandle(db_path, connection, writable=False, findings=())
                try:
                    proposals = plan_missions(handle, job_id=job_id, allocations=req.allocations)
                finally:
                    handle.close()
            except BaseException:
                connection.close()
                raise
        except HTTPException:
            raise
        except Exception as exc:
            raise _err(409, "brain_mission_plan_rejected", str(exc))
        return {"source": "brain", "job_id": job_id, "proposals": [
            {"drone_id": item.drone_id, "stretch_ids": list(item.stretch_ids),
             "waypoints": list(item.waypoints)} for item in proposals
        ]}

    @r.post("/api/brain/missions/approve")
    def approve_brain_mission(req: MissionApprovalRequest, request: Request):
        """Relay a loopback approval request to Brain; this app has no user authentication."""
        _require_loopback_operator(request)
        from app.brain.missions import approve_mission
        from app.brain import store as brain_store
        try:
            db_path, job_id = _brain_selection(ctx)
            handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
            try:
                if not handle.writable or handle.findings:
                    raise ValueError("Brain database failed its write-open checks")
                result = approve_mission(handle, job_id=job_id, drone_id=req.drone_id,
                                         waypoints=req.waypoints, speed_ms=req.speed_ms,
                                         now_utc=format_utc_millis(datetime.now(timezone.utc)))
            finally:
                handle.close()
        except HTTPException:
            raise
        except Exception as exc:
            raise _err(409, "brain_mission_approval_rejected", str(exc))
        return {"source": "brain", "operator_authentication": "not_configured",
                "mission_id": result.mission_id, "drone_id": result.drone_id,
                "trip": result.trip, "approved_utc": result.approved_utc,
                "request": json.loads(result.request_json)}

    @r.post("/api/brain/missions/{mission_id}/send")
    def send_brain_approved_mission(mission_id: str, request: Request):
        """Loopback-only upload request for a verified Brain-approved mission.

        Disabled unless explicitly enabled; this endpoint never arms a drone or
        starts AUTO mode. Loopback is not an authenticated operator identity.
        """
        _require_loopback_operator(request)
        if os.environ.get("ASTRAGRID_ALLOW_MISSION_UPLOAD", "").strip().lower() != "true":
            raise _err(403, "mission_upload_disabled", "Mission upload is disabled; explicitly enable it for the configured simulator.")
        if ctx.telemetry is None or not callable(getattr(ctx.telemetry, "get_managed_link", None)):
            raise _err(503, "managed_drone_unavailable", "No managed Person A links are attached to this server.")
        if not mission_id.isdecimal() or int(mission_id) < 1:
            raise _err(422, "invalid_mission_id", "Mission ID must be a positive integer.")
        try:
            db_path, job_id = _brain_selection(ctx)
            # Read the stored approval first to select the same A link. The
            # sender repeats this read immediately before handoff.
            from app.brain import get_mission
            from app.brain import store as brain_store
            connection = brain_store.connect(db_path, busy_timeout_ms=5000, read_only=True)
            try:
                handle = brain_store.StoreHandle(db_path, connection, writable=False, findings=())
                try:
                    approved = get_mission(handle, job_id=job_id, mission_id=int(mission_id))
                finally:
                    handle.close()
            except BaseException:
                connection.close()
                raise
            link = ctx.telemetry.get_managed_link(approved.drone_id)
            from .brain_runtime import BrainRuntimeBridge
            result = BrainRuntimeBridge(db_path, job_id).send_approved_mission(
                mission_id=int(mission_id), link=link,
            )
        except HTTPException:
            raise
        except KeyError:
            raise _err(503, "managed_drone_unavailable", "No managed A link exists for the approved mission drone.")
        except Exception as exc:
            raise _err(409, "mission_handoff_rejected", str(exc))
        return {"source": "brain", "operator_authentication": "not_configured",
                "mission_upload": "accepted_by_drone", **result}

    @r.post("/api/brain/stretches/{stretch_id}/settle")
    def settle_brain_stretch(stretch_id: int, req: SettlementRequest, request: Request):
        """Relay an explicit settlement request to Brain's evidence-gated state API."""
        _require_loopback_operator(request)
        from app.brain import change_state
        from app.brain import store as brain_store
        try:
            db_path, job_id = _brain_selection(ctx)
            handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
            try:
                if not handle.writable or handle.findings:
                    raise ValueError("Brain database failed its write-open checks")
                result = change_state(handle, job_id=job_id, stretch_id=stretch_id, to_state="confirmed",
                                      evidence_id=req.evidence_id, reason=req.reason,
                                      now_utc=format_utc_millis(datetime.now(timezone.utc)))
            finally:
                handle.close()
            ctx.ledger = BrainLedgerProvider(db_path, job_id)
        except HTTPException:
            raise
        except Exception as exc:
            raise _err(409, "brain_settlement_rejected", str(exc))
        return {"source": "brain", "operator_authentication": "not_configured",
                "stretch": result.to_record() if hasattr(result, "to_record") else result.__dict__}

    @r.post("/api/brain/stretches/{stretch_id}/handover")
    def approve_brain_handover(stretch_id: int, req: HandoverApprovalRequest, request: Request):
        """Relay explicit operator approval to Brain's checked atomic handover API."""
        _require_loopback_operator(request)
        from app.brain import approve_handover
        from app.brain import store as brain_store
        try:
            db_path, job_id = _brain_selection(ctx)
            handle = brain_store.open_database(db_path, busy_timeout_ms=5000)
            try:
                if not handle.writable or handle.findings:
                    raise ValueError("Brain database failed its write-open checks")
                result = approve_handover(handle, job_id=job_id, stretch_id=stretch_id,
                                          mission_id=req.mission_id, operator_approved=req.operator_approved,
                                          reason=req.reason,
                                          now_utc=format_utc_millis(datetime.now(timezone.utc)))
            finally:
                handle.close()
            ctx.ledger = BrainLedgerProvider(db_path, job_id)
        except HTTPException:
            raise
        except Exception as exc:
            raise _err(409, "brain_handover_rejected", str(exc))
        return {"source": "brain", "operator_authentication": "not_configured",
                "stretch": result.__dict__}

    # ---- F12
    @r.get("/api/reports/{fmt}")
    def download_report(fmt: str):
        if fmt not in ("pdf", "csv", "geojson", "kml"):
            raise _err(404, "unknown_report", "Report format must be pdf, csv, geojson or kml.")
        s = ctx.store
        if not s.config or not s.stretches:
            raise _err(409, "no_stretches", "Generate stretches before creating a report.")
        try:
            ledger = ctx.ledger.get_snapshot()
        except LedgerUnavailableError as exc:
            raise _err(503, "ledger_unavailable", str(exc))
        data = build_report_data(s.config, s.stretches, ledger, s.imported.file_name if s.imported else None)
        if fmt == "pdf":
            body, mime = make_pdf(data), "application/pdf"
        elif fmt == "csv":
            body, mime = make_csv(data), "text/csv; charset=utf-8"
        elif fmt == "geojson":
            body, mime = json.dumps(make_geojson(data), indent=2).encode(), "application/geo+json"
        else:
            body, mime = make_kml(data), "application/vnd.google-earth.kml+xml"
        name = report_filename(s.config, "geojson" if fmt == "geojson" else fmt, data["generated_at_utc"])
        return Response(content=body, media_type=mime, headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Access-Control-Expose-Headers": "Content-Disposition"})

    return r
