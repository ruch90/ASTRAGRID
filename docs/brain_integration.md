# Person C ↔ Brain integration

## Implemented boundary

- `POST /api/brain/load-route` explicitly sends the current six-field route settings and exact eight-field stretch records to Person B's public `load_stretches()` function. It stores the drone configuration bytes selected through `ASTRAGRID_DRONE_CONFIG_PATH`; the owner must select the approved config explicitly. The database must already exist at `ASTRAGRID_BRAIN_DB_PATH`.
- Brain documents that every `load_stretches()` call creates a new job and has no idempotency key. Route generation never calls Brain implicitly; each explicit handoff creates a new job. The response includes the new `job_id`, and the dashboard selects it in the current server process.
- Dashboard reads use Person B's `connect(..., read_only=True)`, identity/schema checks, `query_only` connection and public `get_ledger()` / `get_events()` APIs. Set `ASTRAGRID_LEDGER_PROVIDER=brain`, `ASTRAGRID_BRAIN_DB_PATH` and `ASTRAGRID_BRAIN_JOB_ID` to select an existing job after a server restart. The provider refuses a missing database and never creates it.
- Brain remains authoritative. Person C never writes Brain tables directly or assigns trips. Through B's public APIs, the integration can persist telemetry, import/link closed flight windows, submit evidence, request a Brain mission approval, settle a stretch, and request a handover. B validates and records those operations; the approval and operator-action endpoints have no user authentication.

## Dashboard mapping and known limits

- Brain stretch state, `drone_id`, `trip` and event names/times are mapped from the returned B DTOs. The public `Stretch` result does not expose evidence references or update timestamps; these remain empty/null in the C view. Event IDs use Brain's public sequence number as a UI key; the event kind, time, reason, drone ID and stretch ID come from B.
- `scripts/run_connection.py --web` starts A's configured `DroneLink` objects and passes those same objects to C. A connects to `tcp:127.0.0.1:5760`, `:5770`, and `:5780` (drone IDs 1, 2, 3). The simulator must provide MAVLink TCP endpoints on those loopback ports. This audit did not run that command or contact a simulator.
- With an existing `ASTRAGRID_BRAIN_DB_PATH` and positive `ASTRAGRID_BRAIN_JOB_ID`, the launcher attaches the Brain publisher at startup. For a new job, set the database/config paths, start with the offline provider, import/generate a route, then call `/api/brain/load-route` once; it selects the returned job and attaches the publisher for the current process. Each call creates a new job.
- C reads the resulting latest Brain telemetry, ledger and events. A heartbeat timestamp and GPS timestamp remain independent; sensor nulls are preserved. Brain stores deduplicated telemetry snapshots through its storage API.
- A's closed flight windows are produced only from observed ground→air→ground transitions. Brain import and association are separate calls. A's queue acknowledgement and C's duplicate-key cache are not durable across a process crash; a crash between Brain insert and A acknowledgement can cause a duplicate window after restart.
- C media with verified capture UTC and drone ID can be submitted through Brain's `apply_evidence()` API; missing values remain local. Brain owns association and C reads Brain evidence/association results. Footage is not currently eligible for automatic window association; do not describe metadata-only or offline fixture rows as Brain evidence.
- Mission proposals come from Brain. `/api/brain/missions/approve` calls Brain's approval API, but this application has no login, identity check or authenticated operator approval. It is loopback-only, which is not authentication. `/api/brain/missions/{mission_id}/send` additionally requires the explicit upload flag, re-reads the Brain-approved mission and uses A's managed connection. The sender uploads items only; it does not arm or start AUTO. All automated integration tests mock the sender.

## Required environment and use

PowerShell example for an existing Brain database and known job:

```powershell
$env:ASTRAGRID_LEDGER_PROVIDER = "brain"
$env:ASTRAGRID_BRAIN_DB_PATH = (Resolve-Path (Read-Host 'Path to existing Brain database supplied by Person B')).Path
$env:ASTRAGRID_BRAIN_JOB_ID = (Read-Host 'Existing positive Brain job ID supplied by Person B')
$env:ASTRAGRID_DRONE_CONFIG_PATH = (Resolve-Path '.\app\drone\drone_config.json').Path
```

After importing a route and generating stretches, call `POST /api/brain/load-route` once for each intentionally new job. Repeating it creates another Brain job. It returns the assigned job ID and selects that job for dashboard reads for the current server process. After a restart, set `ASTRAGRID_BRAIN_JOB_ID` to the desired job.

## Teammate simulator handoff

Use the existing `.venv` and installed frontend dependencies. Obtain the path to an **existing, valid Brain database** and the intended existing job ID from Person B; this application will not create the Brain database. Do not use a real-hardware bridge. The built-in A config uses loopback TCP ports 5760, 5770 and 5780, one per configured drone.

For an existing Brain job, in backend PowerShell:

```powershell
Set-Location 'C:\Users\Asus\Desktop\ASTRAGRID-Project'
$env:ASTRAGRID_LEDGER_PROVIDER = 'brain'
$brainDb = Read-Host 'Existing Brain database path supplied by Person B'
if (-not (Test-Path -LiteralPath $brainDb -PathType Leaf)) { throw 'Brain database file not found; do not create one here.' }
$env:ASTRAGRID_BRAIN_DB_PATH = (Resolve-Path -LiteralPath $brainDb).Path
$env:ASTRAGRID_BRAIN_JOB_ID = Read-Host 'Existing positive Brain job ID supplied by Person B'
$env:ASTRAGRID_DRONE_CONFIG_PATH = (Resolve-Path '.\app\drone\drone_config.json').Path
Remove-Item Env:ASTRAGRID_ALLOW_MISSION_UPLOAD -ErrorAction SilentlyContinue
.\.venv\Scripts\python.exe scripts\run_connection.py --web --host 127.0.0.1 --port 8000
```

Start the teammate's simulator before this command. It must listen for MAVLink over TCP on loopback ports 5760, 5770 and 5780. The A code connects to those three endpoints and sends a GCS heartbeat and stream request; do not point or forward those ports to real hardware.

For a **new route/job**, use this backend PowerShell setup instead. Use only a database that Person B has identified for this test; route handoff adds a new Brain job and every call creates another job.

```powershell
Set-Location 'C:\Users\Asus\Desktop\ASTRAGRID-Project'
$env:ASTRAGRID_LEDGER_PROVIDER = 'offline_feed'
$brainDb = Read-Host 'Existing Brain database path supplied by Person B'
if (-not (Test-Path -LiteralPath $brainDb -PathType Leaf)) { throw 'Brain database file not found; do not create one here.' }
$env:ASTRAGRID_BRAIN_DB_PATH = (Resolve-Path -LiteralPath $brainDb).Path
Remove-Item Env:ASTRAGRID_BRAIN_JOB_ID -ErrorAction SilentlyContinue
$env:ASTRAGRID_DRONE_CONFIG_PATH = (Resolve-Path '.\app\drone\drone_config.json').Path
Remove-Item Env:ASTRAGRID_ALLOW_MISSION_UPLOAD -ErrorAction SilentlyContinue
.\.venv\Scripts\python.exe scripts\run_connection.py --web --host 127.0.0.1 --port 8000
```

In the browser, import a route and generate stretches, then use the local API docs at `http://127.0.0.1:8000/docs` to call `POST /api/brain/load-route` exactly once. The response supplies the new job ID; the running server selects it and begins publishing. To resume that job after restart, use the existing-job setup above with the returned ID.

In a second PowerShell terminal, start the frontend:

```powershell
Set-Location 'C:\Users\Asus\Desktop\ASTRAGRID-Project\web'
npm run dev -- --host 127.0.0.1
```

Check `GET http://127.0.0.1:8000/api/health` for the selected provider and `brain_telemetry_persistence.enabled`. After Brain selection, check `GET /api/dashboard`: expect `ledger.source='brain'`, `telemetry_source='brain'`, and the configured drone IDs. Verify heartbeat and GPS timestamps independently; do not infer either from sample/feed timestamps.

Mission approval writes a Brain record, so use only the test job Person B identifies. The upload flag is removed in the startup commands and upload is disabled unless `ASTRAGRID_ALLOW_MISSION_UPLOAD` is exactly `true`. For an intentional simulator-only upload test, confirm all three ports terminate at the intended simulator and cannot route to hardware, then set `$env:ASTRAGRID_ALLOW_MISSION_UPLOAD = 'true'` in the backend terminal **before starting the backend** and exercise Brain proposal → approval → send. Approval itself is unauthenticated: anyone able to make loopback requests can invoke it, and a reverse proxy can defeat the loopback boundary if it forwards requests as localhost. Keep the app bound directly to `127.0.0.1`, do not expose it through a proxy, and treat approval/handover as untrusted until real authentication is supplied. Mocked integration tests passed; simulator testing remains for the teammate, and real-hardware testing has not been performed.

## Remaining limitations

- Brain legacy mission, window and evidence contracts still accept drone ID 0; new telemetry validation is 1–255. No legacy data migration was performed.
- Closed-window duplicate protection is not crash-durable, as described above.
- There is no authenticated operator identity or authorization for approval, settlement or handover actions.
- No simulator or real hardware was started or verified in this integration pass.
