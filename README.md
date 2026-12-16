# ASTRAGRID
AI-assisted multi-drone operational intelligence platform

# Person C: Route, Screen and Output

Person C provides GeoJSON/KML route import, chainage and stretch generation, the operational dashboard and map, PDF/CSV/GeoJSON/KML reports, and photo/video metadata import. The FastAPI module is in `app/route_report`; the React frontend is in `web`.

## Local development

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

See `docs/person_c_implementation.md`, `docs/api_contracts.md`, `docs/brain_integration.md`, and `docs/demo_guide.md`. The Brain provider remains a read-only placeholder until Person B supplies its interface. Backend tests: `.\.venv\Scripts\python.exe -m pytest tests -q` from the repository root. Frontend tests: `npm test` from `web` after dependencies are installed.
