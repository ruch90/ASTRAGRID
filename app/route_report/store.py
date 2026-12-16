"""Person C's own small state: the current imported route and generated stretches.

Stored as JSON files in the data folder (default ./data/route_report, override with
ASTRAGRID_C_DATA_DIR). This is NOT an inspection ledger: it holds no inspection
states. Uploaded route files are kept in <data>/routes/.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from .media_service import sanitize_filename
from .schemas import ImportedRoute, RouteConfig, StretchRecord
from .time_utils import format_utc_millis, parse_utc_millis


class RouteStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.routes_dir = self.data_dir / "routes"
        self.routes_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "current_route.json"
        self._lock = threading.Lock()
        self.imported: ImportedRoute | None = None
        self.config: RouteConfig | None = None
        self.stretches: list[StretchRecord] = []
        self.corridor: dict | None = None
        self.generated_at_utc: str | None = None
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
            self.imported = ImportedRoute(**doc["imported"]) if doc.get("imported") else None
            self.config = RouteConfig(**doc["config"]) if doc.get("config") else None
            self.stretches = [StretchRecord(**s) for s in doc.get("stretches", [])]
            self.corridor = doc.get("corridor")
            self.generated_at_utc = doc.get("generated_at_utc")
            if self.generated_at_utc is not None:
                parse_utc_millis(self.generated_at_utc)
        except Exception:
            self.imported, self.config, self.stretches, self.corridor = None, None, [], None

    def _save(self) -> None:
        if self.generated_at_utc is not None:
            parse_utc_millis(self.generated_at_utc)
        doc = {
            "imported": self.imported.model_dump() if self.imported else None,
            "config": self.config.model_dump() if self.config else None,
            "stretches": [s.model_dump() for s in self.stretches],
            "corridor": self.corridor, "generated_at_utc": self.generated_at_utc,
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc), encoding="utf-8")
        tmp.replace(self.path)

    def set_imported(self, route: ImportedRoute, raw: bytes) -> None:
        with self._lock:
            (self.routes_dir / f"{route.import_id}_{sanitize_filename(route.file_name)}").write_bytes(raw)
            self.imported = route
            self.config, self.stretches, self.corridor, self.generated_at_utc = None, [], None, None
            self._save()

    def set_generated(self, config: RouteConfig, stretches: list[StretchRecord], corridor: dict) -> None:
        with self._lock:
            self.config, self.stretches, self.corridor = config, stretches, corridor
            self.generated_at_utc = format_utc_millis(datetime.now(timezone.utc))
            self._save()
