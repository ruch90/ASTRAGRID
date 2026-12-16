"""HTTP + WebSocket endpoints for Person C's module.

``create_router(ctx)`` returns an APIRouter. server.py mounts it in a standalone
dev app; the shared AstraGrid app can ``include_router`` it instead (no second
FastAPI app is required).
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fastapi import (APIRouter, File, Form, HTTPException, Response, UploadFile,
                     WebSocket, WebSocketDisconnect)
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from . import __version__
from .chainage_service import (StretchConfigError, corridor_geojson, generate_stretches,
                               stretch_table)
from .dashboard_service import build_snapshot
from .ledger_provider import SAMPLE_DATA_DIR, LedgerProvider, LedgerUnavailableError
from .media_service import MediaService, MediaValidationError, ffprobe_available
from .report_service import (build_report_data, make_csv, make_geojson, make_kml, make_pdf,
                             report_filename)
from .route_service import MAX_ROUTE_FILE_BYTES, RouteImportError, parse_route_file
from .store import RouteStore
from .time_utils import format_utc_millis

DEMO_DEFAULTS = {"route_name": "DEMO - Fictional Rail Corridor", "start_chainage_km": 123.4,
                 "stretch_length_m": 500.0, "width_m": 30.0}
SNAPSHOT_INTERVAL_S = 3


@dataclass
class Context:
    store: RouteStore
    media: MediaService
    ledger: LedgerProvider


class StretchRequest(BaseModel):
    route_name: str
    start_chainage_km: float
    stretch_length_m: float
    width_m: float


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def create_router(ctx: Context) -> APIRouter:
    r = APIRouter()

    def snapshot() -> dict:
        try:
            ledger = ctx.ledger.get_snapshot()
        except LedgerUnavailableError as exc:
            raise _err(503, "ledger_unavailable", str(exc))
        s = ctx.store
        return build_snapshot(s.imported, s.config, s.stretches, ledger, s.generated_at_utc)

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
