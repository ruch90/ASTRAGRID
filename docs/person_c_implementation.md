# Person C implementation (Route, Screen and Output)

Owner: Ashwini (Person C). Scope: F1 route import, F2 chainage/stretches, F11 live map and dashboard, F12 proof reports, F16 photo/video import, local server, tests, docs.

## 1. What was built
| Feature | Backend | Frontend |
|---|---|---|
| F1 Route import | `route_service.py` | `pages/RouteImport.jsx` |
| F2 Chainage and stretches | `chainage_service.py` | `pages/RouteImport.jsx` |
| F11 Dashboard | `dashboard_service.py`, `ledger_provider.py`, `api.py` (REST + WebSocket) | `pages/Dashboard.jsx`, `components/*` |
| F12 Reports | `report_service.py` | `pages/Reports.jsx` |
| F16 Media import | `media_service.py` | `pages/EvidenceImport.jsx` |
| Server / connection | `server.py`, `api.py`, `store.py` | `pages/ConnectServer.jsx`, `services/api.js` |

How they fit together: **F1** reads and validates the route and measures it (geodesic metres) -> **F2** cuts it into stretches and creates the corridor -> **F11** merges those stretches with the ledger's states and draws map, cards, drones, events -> **F12** turns the same merged data into PDF/CSV/GeoJSON/KML -> **F16** imports photos/videos separately and keeps their metadata for Person B.

## 2. Install (Windows 11, PowerShell)
Prerequisites: Python 3.12, Node.js 24, optionally FFmpeg (for video metadata; `ffprobe` must be on PATH - check with `ffprobe -version`).
```powershell
cd <repo root>
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements-route-report.txt
cd web
npm install
cd ..
```
(If your repo already has a venv or root `requirements.txt`, merge the lines from `requirements-route-report.txt` instead of creating a second environment.)

## 3. Run the backend
```powershell
cd <repo root>
.\.venv\Scripts\Activate.ps1
python -m uvicorn app.route_report.server:app --host 127.0.0.1 --port 8000
```
Check http://127.0.0.1:8000/api/health and http://127.0.0.1:8000/docs.
Environment variables: `ASTRAGRID_LEDGER_PROVIDER` (`sample` default, `brain`), `ASTRAGRID_C_DATA_DIR` (default `data/route_report`).

## 4. Run the frontend (second PowerShell window)
```powershell
cd <repo root>\web
npm run dev
```
Open http://127.0.0.1:5173. Production build: `npm run build` (output in `web/dist`, preview with `npm run preview`). Optional: `VITE_TILE_URL` can point to a local tile server for a basemap; without it the map shows route, corridor and drones on a plain background, so it works fully offline.

## 5. Tests
```powershell
python -m pytest tests -q          # backend (use "python -m" so the repo root is on the path)
cd web; npm test; npm run build   # frontend tests and production build
```
Some video tests need `ffmpeg`/`ffprobe`; they are skipped if absent. One PDF-text test needs `pypdf`; skipped if absent.

## 6. Route and stretch rules
See `docs/api_contracts.md`. Key points:
- Length uses the WGS84 geodesic (PyProj `Geod`), not degrees times a constant. Stretch boundary points are found by walking the geodesic from the start.
- Internal chainage starts at 0.0 m; the railway kilometre marker is stored separately in `start_chainage_km` and only used for display (`123+400`).
- End of stretch N is copied to start of stretch N+1. The last stretch can be shorter; an exact multiple creates no zero-length stretch. Max 20,000 stretches.
- Corridor polygons: centreline buffered by `width_m / 2` in a local UTM projection with flat ends (GeoPandas/Shapely), returned in lon/lat. At sharp bends adjacent flat-ended polygons can show a small wedge gap; this is for visualisation only.
- Input checks: GeoJSON `LineString` (or a one-part `MultiLineString`), KML with one `LineString`; coordinates must be numbers in range (longitude first); consecutive duplicates are removed with a warning; at least 2 distinct points; non-zero length; multiple lines/branches, points, polygons are rejected; files over 10 MB or with DOCTYPE/ENTITY (KML) are rejected. Self-crossing routes are accepted with a warning.

## 7. Media metadata rules
- Allowed: `.jpg .jpeg .png .mp4 .mov`; photos up to 50 MB, videos up to 1 GB. File content (first bytes) must match the extension. Photos must open in Pillow; videos must contain a video stream when ffprobe is available.
- Metadata is only read, never invented. Missing values are `null` and shown as "Unavailable".
- Photo timestamp priority: EXIF GPS date+time (UTC) -> EXIF capture time plus an explicit EXIF offset (converted to UTC) -> otherwise `capture_timestamp_utc` stays `null`, the raw camera time is kept in `capture_time_raw` and the basis is `camera_local_unknown_zone`. Many cameras and drones write local time without a zone, so a UTC time cannot honestly be stated.
- GPS of exactly 0,0 or out of range is ignored with a note.
- Video: ffprobe `creation_time` (UTC) and ISO 6709 `location` tags; epoch (1970) values are ignored. If ffprobe is not installed the file is still stored and marked `reader_unavailable`.
- `drone_id`: optional operator-entered integer MAVLink system ID; otherwise null. Filenames are never used to infer drone identity.
- `validation_status`: `complete` (UTC time and position), `partial`, `no_metadata`, `reader_unavailable`.
- Originals are stored in `data/route_report/evidence/<evidence_id>_<safe name>`; the original filename is preserved in the record. Accepted originals are never deleted by this module; rejected uploads are discarded. No image/video analysis, no defect detection, no trip assignment or matching.

## 8. Data stored by Person C
`data/route_report/` holds `current_route.json` (current route + generated stretches), `routes/` (uploaded route files) and `evidence/` (files + `evidence_index.json`). No inspection states are stored: there is no second ledger.

## 9. Known limitations
- The repository contains the Person C FastAPI backend in `app/route_report`, the React/Vite frontend in `web`, backend and frontend tests in `tests/` and `web/src/__tests__/`, route/evidence demo fixtures in `sample_data/`, implementation and integration guides in `docs/`, and the feature dependency manifest `requirements-route-report.txt`. The root `README.md` and `.gitignore` retain their existing contents with Person C instructions and ignore rules added.
- The ledger is **sample data** until Person B's interface exists (`BrainLedgerProvider` is a stub). Sample states are applied by stretch number, so for a route that is not the demo route they are only illustrative.
- Freshness thresholds and `comm_health` values still require confirmation with Person A. Where accepted, `drone_id` is a strict integer from 1 through 255 or null; non-null `trip` values are strict integers greater than or equal to 1, with null preserved where allowed.
- Video metadata needs FFmpeg's `ffprobe`. MOV files are accepted but metadata depends on what the file contains.
- Only one route at a time and a single branch-free line. A new upload replaces the current route.
- The map has no basemap unless a local tile server is configured. Corridor polygons are not clipped at bends.
- The WebSocket sends a snapshot every 3 s (a poll of the provider), not event-driven pushes.
- Reports show times in UTC. The browser dashboard shows local time.
- No authentication: the server is meant for `127.0.0.1` only (CORS allows localhost origins only).
- Verification on Windows 11 / Python 3.12.4: backend tests passed (90 passed, 1 optional `pypdf` test skipped). Frontend dependencies are installed; on Node.js 24.15.0 and npm 11.12.1, all 17 frontend tests passed and the production build succeeded.

## Phase 1 integration boundary

The Person C module does not implement the shared SQLite database or `job_id` lifecycle. It also does not connect to or mutate Person B's ledger. Person B must provide the approved database connection and table ownership contract, job-scoped read interface, and the supported way to notify the authoritative system that generated stretches are ready. Until then, `BrainLedgerProvider` remains a read-only placeholder and the sample provider is for local demonstration only.
