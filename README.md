# ASTRAGRID
AI-assisted multi-drone operational intelligence platform

# Person C: Route, Screen and Output

Person C provides GeoJSON/KML route import, chainage and stretch generation, the operational dashboard and map, PDF/CSV/GeoJSON/KML reports, and photo/video metadata import. The FastAPI module is in `app/route_report`; the React frontend is in `web`.

## Person C offline development

From the repository root, start the backend:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.route_report.server:app --host 127.0.0.1 --port 8000
```

In a second PowerShell window, start the frontend:

```powershell
Set-Location .\web
npm run dev
```

Open `http://127.0.0.1:5173` and choose **Route and stretches -> Load demo route (fictional)**. Frontend packages are described by `web/package-lock.json`; install them with `npm ci` when authorized.

## Integrated A+B+C simulator handoff

For teammate simulator testing, use the single integrated backend launcher `scripts/run_connection.py --web` and the separate Vite frontend terminal. Do not also start the standalone Uvicorn server above. The launcher expects MAVLink TCP simulator endpoints on `127.0.0.1:5760`, `:5770`, and `:5780`; it does not start the simulator. The Brain database must already exist and the upload flag must remain unset for telemetry-only checks. Follow [docs/brain_integration.md](docs/brain_integration.md) for exact environment setup, new/existing job workflows, safety limits and verification steps.

See `docs/person_c_implementation.md`, `docs/api_contracts.md`, `docs/brain_integration.md`, and `docs/demo_guide.md`. Brain integration is opt-in: the dashboard can read a selected job through Brain's checked, query-only connection, and `/api/brain/load-route` explicitly calls Brain's public `load_stretches()` API. Each call creates a new Brain job. The `scripts/run_connection.py --web` launcher injects A's managed links into C and can publish telemetry, closed windows and evidence through Brain APIs. Mission upload is disabled unless `ASTRAGRID_ALLOW_MISSION_UPLOAD=true`; mission approval and handover have no user authentication and must stay on loopback without an exposed reverse proxy. Integration tests use temporary Brain databases and mocked senders; simulator testing remains for the teammate and real-hardware testing has not been performed. See `docs/brain_integration.md` for the exact handoff. Backend tests: `.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider --import-mode=importlib -q` from the repository root. Frontend tests: `npm test` from `web` after dependencies are installed.
