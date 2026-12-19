# AstraGrid Person C - API and data contracts

Base URL (local): `http://127.0.0.1:8000`. Interactive docs: `/docs` (FastAPI, works offline).
Errors use `{"detail": {"code": "...", "message": "..."}}` (HTTP 400/409/503). Invalid request bodies give FastAPI's standard 422 list.

## Agreed contracts (unchanged)

### Route configuration
```json
{"route_id":"route-9a9e00242c","route_name":"…","start_chainage_km":123.4,
 "total_length_m":6250.025,"stretch_length_m":500.0,"width_m":30.0}
```
- `start_chainage_km` = real railway marker at internal chainage 0.0 m. Internal chainage always starts at exactly 0.0 m.
- `route_id` is a non-blank string. This Person C phase does not define `job_id` or shared-database behavior.
- `width_m` = TOTAL corridor width, centred on the centreline.

### C-to-B stretch record (EXACTLY eight fields)
```json
{"stretch_id":1,"start_chainage_m":0.0,"end_chainage_m":500.0,
 "centreline_points":[[19.45,72.8],[19.4522,72.8011]],
 "width_m":30.0,"state":"planned","drone_id":null,"trip":null}
```
- `stretch_id`: integer, starts at 1, increases along the route.
- `start_chainage_m` of stretch N+1 is copied from `end_chainage_m` of stretch N (exact equality). The last stretch may be shorter.
- `centreline_points`: **[latitude, longitude]**. (GeoJSON/Shapely are [longitude, latitude]; the flip happens once, in `chainage_service._lonlat_to_latlon`.)
- `state` is one of: `planned, assigned, in_progress, confirmed, not_sure, refly_needed, reassigned`. Initial values: `planned`, `null`, `null`.
- `drone_id` is a strict integer MAVLink system ID from 1 through 255, or `null` where optional; a non-null `trip` is a strict integer greater than or equal to 1, or `null` where optional. Person C does not assign trips or change ledger states.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | `{status, service, version, time_utc, ledger_provider:{name,is_simulated}, ffprobe_available}`; default provider is `offline_feed` |
| POST | `/api/route/upload` | multipart field `file` (.geojson/.json/.kml). Returns the route payload (below). Replaces any earlier route and clears generated stretches. |
| POST | `/api/route/stretches` | JSON `{route_name, start_chainage_km, stretch_length_m, width_m}`. Generates stretches for the uploaded route. |
| GET | `/api/route` | Current route payload. |
| GET | `/api/route/stretches` | Pure C-to-B list: array of the eight-field records. This is what Person B's code should read. |
| POST | `/api/brain/load-route` | Explicitly calls Brain `load_stretches()` for the current route. Requires `ASTRAGRID_BRAIN_DB_PATH` naming an existing database and a drone config file. Each call creates a new job; response returns `job_id`. |
| POST | `/api/demo/load` | Loads the bundled **fictional** demo route (500 m stretches, start km 123.4, 30 m width) and demo evidence records. |
| GET | `/api/dashboard` | Dashboard snapshot (below). |
| WS | `/ws/dashboard` | Sends a snapshot on connect and every 3 s. Send the text `refresh` for an immediate one. |
| POST | `/api/evidence/import` | multipart `files` (one or many) + optional integer form field `drone_id` from 1 through 255. Filename tokens are not used to infer drone identity. Returns `{accepted:[record], rejected:[{filename,error}]}`; 400 if every file is rejected. |
| GET | `/api/evidence` | `{records:[...]}` newest first. |
| POST | `/api/brain/evidence/{evidence_id}` | Explicitly submits one operator-uploaded media record through Brain `apply_evidence()`. Requires selected job/database and verified P12 UTC capture time plus drone ID. Unknown metadata remains local; B decides association (footage is currently not eligible). |
| GET | `/api/reports/{pdf\|csv\|geojson\|kml}` | File download (`Content-Disposition: attachment`). 409 if no stretches exist. |

### Route payload
```
{ imported: {import_id, file_name, file_size_bytes, file_format, route_name, point_count, length_m,
             coordinates_lonlat [[lon,lat]…], bounds [[S,W],[N,E]], warnings[], imported_at_utc},
  config: RouteConfig | null,
  stretches: [eight-field records],
  stretch_table: [{stretch_id,start_chainage_m,end_chainage_m,start_km,end_km,start_km_label,end_km_label,length_m,state}],
  corridor: GeoJSON FeatureCollection of polygons (lon,lat) | null,
  generated_at_utc }
```
`start_km_label` reads kilometre+metres: `123+400` = km 123.400.

### Dashboard snapshot
```
{ server_time_utc,
  ledger:{source,is_simulated,label,generated_at_utc,unmatched_stretch_ids},
  route: RouteConfig+generated_at_utc | null,
  totals:{total_route_m,confirmed_m,planned_m,not_sure_m,refly_m,total_stretches,drone_count,progress_percent,
          by_state:{<state>:{count,length_m}}},
  stretches:[{stretch_id,start_chainage_m,end_chainage_m,length_m,start_km,end_km,start_km_label,end_km_label,
              state,drone_id,trip,evidence_refs[],updated_at_utc,ledger_has_record}],
  drones:[{drone_id,name,battery_percent,comm_health,latitude,longitude,altitude_m,flight_mode,
           last_heartbeat_utc,position_timestamp_utc,
           heartbeat_age_s,heartbeat_freshness,position_age_s,position_freshness}],
  events:[{event_id,timestamp_utc,event_type,description,drone_id,stretch_id}] (newest first),
  simulated_evidence:[{record_id,evidence_type,drone_id,source_timestamp_raw,source,latitude,longitude,waypoint,file,duration_s,is_simulated}] }
```
- The default `offline_feed` provider reads the checked-in telemetry and evidence JSONL files read-only. It combines those simulated records with the fictional sample stretch ledger/events. `simulated_evidence` is fixture metadata only, never an event, media upload, or Brain association. Source `time_utc` is retained raw for evidence display and used only to order telemetry; without separate P12 heartbeat/GPS fields both freshness timestamps stay null. Choose `ASTRAGRID_LEDGER_PROVIDER=sample` for the sample dashboard without JSONL telemetry, or `brain` for the Brain read provider.
- States, drone ids, trips and evidence refs come from the ledger. If the ledger has no record for a stretch it is shown as `planned` with `ledger_has_record:false`.
- With the Brain provider, states, integer/null drone IDs and integer/null trips come from Brain's public read API. Brain's public stretch DTO does not expose evidence refs or update timestamps, so these are empty/null. Brain telemetry is not exposed through that API and the live drone list is empty; the dashboard labels this limitation rather than showing sample telemetry.
- `planned_m` means stretches whose ledger state is exactly `planned`; assigned / in-progress / reassigned distances are in `by_state`.
- Freshness (seconds; **assumed thresholds, confirm with Person A**): communication `live` ≤10, `delayed` ≤60, else `lost`; position `current` ≤15, `aging` ≤120, else `stale`; `unavailable` when the timestamp is null. Communication and position are judged separately.
- Every generated/stored UTC time uses exactly `YYYY-MM-DDTHH:MM:SS.mmmZ`. Naive timestamps are rejected or kept as raw/unknown; the browser converts validated UTC values to local time for display only.
- Accepted event names are exactly: `job_created`, `stretch_loaded`, `state_change`, `mission_approved`, `window_linked`, `window_relinked_by_operator`, `window_unlinked_by_operator`, `evidence_linked`, `evidence_assigned_by_operator`, `evidence_cleared_by_operator`.

## Evidence record (Person C import log - not a ledger)
```
evidence_id, original_filename, stored_filename, evidence_type (photo|video),
capture_timestamp_utc | null, capture_time_raw | null, timestamp_basis | null,
latitude | null, longitude | null, camera_model | null, file_size_bytes, sha256,
width, height, duration_s, integer drone_id | null, drone_id_source | null,
evidence_source ("operator_upload"), import_timestamp_utc,
validation_status (complete|partial|no_metadata|reader_unavailable), metadata_warnings[], is_sample
```
There is deliberately **no trip field**. Matching evidence to trips is Person A/Person B's responsibility. A missing timezone leaves `capture_timestamp_utc` null while the raw camera timestamp remains separate.

## Reports
- **PDF** (landscape A4): heading, demo banner when the ledger is simulated, route/job table (start km, ledger source), distance summary, coloured route map, stretch table (ID, chainage, km markers, length, state, drone, trip, evidence refs, last update), event timeline (UTC).
- **CSV**: UTF-8 with BOM; columns `stretch_id,start_chainage_m,end_chainage_m,length_m,start_km_marker,end_km_marker,state,drone_id,trip,evidence_refs,last_updated_utc,ledger_source,ledger_is_simulated`. Text starting with `= + - @` is prefixed with `'` to block spreadsheet formula injection.
- **GeoJSON**: LineString per stretch, `[lon,lat]`, with `state`, chainage, km markers, drone, trip, evidence refs; an `astragrid` block names the ledger source and whether it is simulated.
- **KML**: one coloured Placemark per stretch with seven state styles.
