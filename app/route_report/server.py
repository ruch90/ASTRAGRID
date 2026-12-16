"""Standalone dev server for Person C's module.

Run from the repository root:
    python -m uvicorn app.route_report.server:app --host 127.0.0.1 --port 8000

If the shared AstraGrid app already exists, do not run this file; instead mount the
router:   app.include_router(create_router(Context(...)))
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api import Context, create_router
from .ledger_provider import LedgerProvider, get_default_provider
from .media_service import MediaService
from .store import RouteStore


def create_app(data_dir: Path | None = None, ledger: LedgerProvider | None = None) -> FastAPI:
    data = Path(data_dir or os.environ.get("ASTRAGRID_C_DATA_DIR", "data/route_report"))
    data.mkdir(parents=True, exist_ok=True)
    ctx = Context(store=RouteStore(data), media=MediaService(data), ledger=ledger or get_default_provider())
    app = FastAPI(title="AstraGrid - Route, Screen and Output (Person C)", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_methods=["*"], allow_headers=["*"], expose_headers=["Content-Disposition"])
    app.include_router(create_router(ctx))
    return app


_app: FastAPI | None = None


def __getattr__(name: str):
    """Create the default ``app`` lazily, so importing this module has no side effects."""
    global _app
    if name == "app":
        if _app is None:
            _app = create_app()
        return _app
    raise AttributeError(name)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.route_report.server:app", host="127.0.0.1", port=8000)
