# Brain integration instructions

Person C only **reads** a ledger. Nothing in this module changes a stretch state, and no Brain endpoint, table or schema has been invented.

## What exists
`app/route_report/ledger_provider.py`
- `LedgerProvider` - interface: `name`, `is_simulated`, `get_snapshot() -> LedgerSnapshot`.
- `SampleLedgerProvider` - demo data from `sample_data/*.json` (default).
- `BrainLedgerProvider` - **placeholder**; `get_snapshot()` raises `LedgerUnavailableError` until implemented. The dashboard then shows a clear 503 message instead of fake data.

`LedgerSnapshot` (see `schemas.py`) is Person C's *adapter format*: stretch states, drones, events. It is not Person B's schema.

## To connect the real Brain (once Person B supplies the interface)
1. Implement `BrainLedgerProvider.get_snapshot()` so it reads the authoritative ledger and maps it to `LedgerSnapshot`:
   - stretch rows -> `LedgerStretchState(stretch_id, state, drone_id, trip, evidence_refs, updated_at_utc)`; states must be one of the seven agreed names (anything else raises a validation error on purpose).
   - drone status from Person A/B -> `DroneStatus`. Use `null` for unknown values, never 0. Provide `last_heartbeat_utc` and `position_timestamp_utc` as two separate timestamps.
   - events -> `OperationalEvent` with UTC timestamps.
   - set `is_simulated=False`, `source="brain"`.
2. Start the server with `ASTRAGRID_LEDGER_PROVIDER=brain` (PowerShell: `$env:ASTRAGRID_LEDGER_PROVIDER="brain"`).
3. Hand the stretch list to the Brain: `GET /api/route/stretches` (or `chainage_service.generate_stretches(...)` in Python) returns exactly the eight-field records. How the Brain receives them (function call, file, endpoint) is **to be agreed with Person B**; add that call where the stretches are generated (`api.do_generate`).
4. Evidence: `GET /api/evidence` (or `MediaService.list_records()` in Python) exposes every imported file with its raw metadata for Person B's evidence-to-trip matching.
5. Optional: if the shared app already exists, do not run `server.py`. Mount the router in it:
   ```python
   from app.route_report.api import Context, create_router
   app.include_router(create_router(Context(store=..., media=..., ledger=...)))
   ```

## Questions to settle with Person A / Person B
- Person C validates non-null `drone_id` values as strict integers from 1 through 255 and non-null `trip` values as strict integers greater than or equal to 1; optional values remain null. The mapping of Person A/B source fields into Person C's adapter DTOs, and the `comm_health` / `flight_mode` value sets, remain to be agreed.
- Freshness thresholds for heartbeat and GPS position.
- How and when stretches are handed to the Brain.
- Whether the ledger holds evidence references in the form used here (`evidence_refs` list of strings).

## Phase 1 boundary and required Person B decisions

No SQLite connection, table names, ledger schema, job lifecycle, or event-writing path is implemented here. Before production integration, Person B needs to specify: (1) the shared database file/configuration and connection lifecycle; (2) Person C-owned versus Person B-owned tables and migration responsibility; (3) the `job_id` type, creation/selection, and scoping rules; (4) the read-only ledger snapshot API and the mapping from its records into Person C's adapter fields, while honoring the confirmed integer-or-null ID types and agreed event names; and (5) the supported handoff for new stretches and how the authoritative system records `job_created`/`stretch_loaded`. Person C must not write ledger states, assign trips, or synthesize those authoritative events. Person A must confirm drone telemetry fields and freshness thresholds.
