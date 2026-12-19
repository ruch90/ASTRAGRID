"""SQLite schema for the Brain's storage: F8c stage 1a.

Source: "AstraGrid Brain F8c: SQLite storage design proposal (rev 6)" and
its errata A1-A10 (approved by B for provisional stage 1a implementation).

This module holds only SQL text, as named constants. store.py executes it
to create a database, and also uses it as the reference when checking an
existing database on opening, so both always agree.

PROVISIONAL, B ONLY (not yet agreed by A and C), per errata A10:
  * P11 event kind names: the ten names in EVENT_KINDS below.
  * P12 time format: time columns are only required to be non-blank; the
    format CHECK is deliberately not added until P12 is agreed.
  * P13 one database for all jobs: every table carries job_id.

STAGE SCOPE (errata A6/A7): every table, index and CHECK exists from
stage 1a. Rules arriving in a later stage are stood in for by "interim_"
triggers that refuse those writes, so nothing is open for writing until
its full rules exist.
  * Stage 1a: jobs and events (job_created only).
  * Stage 1b: stretches, ledger_state and missions opened with their full
    rules; event kinds stretch_loaded, state_change and mission_approved.
  * Stage 1c (current): evidence, mission_windows and the six evidence and
    window event kinds opened with their full rules. No interim trigger
    remains. Schema version 1 becomes final only once P11, P12 and P13 are
    confirmed by A and C (errata A10).
"""

from __future__ import annotations

from app.brain.states import ALL_STATES, ALLOWED_TRANSITIONS

SCHEMA_VERSION = 2  # v2 adds Brain-owned latest drone telemetry snapshots.

# PRAGMA application_id: marks a file as an AstraGrid Brain database (A5).
# The value is the four ASCII letters "AGRB" read as one integer.
APPLICATION_ID = 0x41475242

# P11 (provisional, B only).
EVENT_KINDS: tuple[str, ...] = (
    "job_created",
    "stretch_loaded",
    "state_change",
    "mission_approved",
    "window_linked",
    "window_relinked_by_operator",
    "window_unlinked_by_operator",
    "evidence_linked",
    "evidence_assigned_by_operator",
    "evidence_cleared_by_operator",
)

LINK_OUTCOMES: tuple[str, ...] = ("matched", "unassigned", "operator_assigned", "operator_cleared")
VALIDATION_STATUSES: tuple[str, ...] = ("valid", "duplicate", "rejected")
RAW_FORMS: tuple[str, ...] = ("received_bytes", "brain_serialized", "corrected_from_rejected")

# The 10 allowed state pairs, generated from F8a so the database and the
# Python rules can never disagree. Used by stage 1b's E4 trigger.
ALLOWED_STATE_PAIRS: tuple[tuple[str, str], ...] = tuple(
    sorted((source.value, target.value) for source, targets in ALLOWED_TRANSITIONS.items() for target in targets)
)


def _sql_list(values: tuple[str, ...]) -> str:
    """('a', 'b') -> "'a', 'b'" for use inside IN (...)."""
    return ", ".join(f"'{value}'" for value in values)


def _non_blank(column: str) -> str:
    return f"length(trim({column})) > 0"


def _hex64(column: str) -> str:
    return f"(length({column}) = 64 AND {column} NOT GLOB '*[^0-9a-f]*')"


STATES_SQL = _sql_list(ALL_STATES)


# --- Tables ----------------------------------------------------------------------

TABLES: dict[str, str] = {}

TABLES["jobs"] = f"""
CREATE TABLE jobs (
    job_id              INTEGER PRIMARY KEY,
    route_id            TEXT    NOT NULL CHECK ({_non_blank('route_id')}),
    route_name          TEXT    NOT NULL CHECK ({_non_blank('route_name')}),
    start_chainage_km   REAL    NOT NULL CHECK (start_chainage_km >= 0),
    total_length_m      REAL    NOT NULL CHECK (total_length_m > 0),
    stretch_length_m    REAL    NOT NULL CHECK (stretch_length_m > 0),
    width_m             REAL    NOT NULL CHECK (width_m > 0),
    drone_config_name   TEXT    NOT NULL CHECK ({_non_blank('drone_config_name')}),
    drone_config_bytes  BLOB    NOT NULL,
    drone_config_sha256 TEXT    NOT NULL CHECK {_hex64('drone_config_sha256')},
    drone_config_size   INTEGER NOT NULL CHECK (drone_config_size = length(drone_config_bytes)),
    created_utc         TEXT    NOT NULL CHECK ({_non_blank('created_utc')})
) STRICT
"""

TABLES["stretches"] = f"""
CREATE TABLE stretches (
    job_id             INTEGER NOT NULL REFERENCES jobs (job_id),
    stretch_id         INTEGER NOT NULL CHECK (stretch_id >= 1),
    start_chainage_m   REAL    NOT NULL CHECK (start_chainage_m >= 0),
    end_chainage_m     REAL    NOT NULL CHECK (end_chainage_m > start_chainage_m),
    centreline_points  TEXT    NOT NULL CHECK (
        CASE WHEN json_valid(centreline_points)
             THEN json_type(centreline_points) = 'array' AND json_array_length(centreline_points) >= 2
             ELSE 0 END),
    width_m            REAL    NOT NULL CHECK (width_m > 0),
    input_record_json  TEXT    NOT NULL CHECK (json_valid(input_record_json)),
    loaded_utc         TEXT    NOT NULL CHECK ({_non_blank('loaded_utc')}),
    PRIMARY KEY (job_id, stretch_id)
) STRICT
"""

# Which columns each event kind must fill (NOT NULL), must leave empty
# (IS NULL), or may use either way (not mentioned). Rev 6 "event shape".
_EVENT_SHAPE = f"""
    CASE kind
    WHEN 'job_created' THEN
        stretch_id IS NULL AND drone_id IS NULL AND from_state IS NULL AND to_state IS NULL
        AND trip IS NULL AND evidence_id IS NULL AND mission_id IS NULL AND window_id IS NULL
        AND link_outcome IS NULL
    WHEN 'stretch_loaded' THEN
        stretch_id IS NOT NULL AND drone_id IS NULL AND from_state IS NULL AND to_state = 'planned'
        AND trip IS NULL AND evidence_id IS NULL AND mission_id IS NULL AND window_id IS NULL
        AND link_outcome IS NULL AND data_json IS NOT NULL
    WHEN 'state_change' THEN
        stretch_id IS NOT NULL AND drone_id IS NOT NULL AND from_state IS NOT NULL
        AND to_state IS NOT NULL AND to_state <> 'planned' AND trip IS NOT NULL
        AND window_id IS NULL AND link_outcome IS NULL
        AND (to_state <> 'assigned' OR mission_id IS NOT NULL)
    WHEN 'mission_approved' THEN
        stretch_id IS NULL AND drone_id IS NOT NULL AND from_state IS NULL AND to_state IS NULL
        AND trip IS NOT NULL AND evidence_id IS NULL AND mission_id IS NOT NULL AND window_id IS NULL
        AND link_outcome IS NULL
    WHEN 'window_linked' THEN
        stretch_id IS NULL AND drone_id IS NOT NULL AND from_state IS NULL AND to_state IS NULL
        AND trip IS NULL AND evidence_id IS NULL AND mission_id IS NOT NULL AND window_id IS NOT NULL
        AND link_outcome IS NULL
    WHEN 'window_relinked_by_operator' THEN
        stretch_id IS NULL AND drone_id IS NOT NULL AND from_state IS NULL AND to_state IS NULL
        AND trip IS NULL AND evidence_id IS NULL AND mission_id IS NOT NULL AND window_id IS NOT NULL
        AND link_outcome IS NULL AND data_json IS NOT NULL
    WHEN 'window_unlinked_by_operator' THEN
        stretch_id IS NULL AND drone_id IS NOT NULL AND from_state IS NULL AND to_state IS NULL
        AND trip IS NULL AND evidence_id IS NULL AND mission_id IS NULL AND window_id IS NOT NULL
        AND link_outcome IS NULL
    WHEN 'evidence_linked' THEN
        stretch_id IS NULL AND drone_id IS NOT NULL AND from_state IS NULL AND to_state IS NULL
        AND trip IS NULL AND evidence_id IS NOT NULL
        AND ((link_outcome = 'matched' AND mission_id IS NOT NULL AND window_id IS NOT NULL)
          OR (link_outcome = 'unassigned' AND mission_id IS NULL AND window_id IS NULL))
    WHEN 'evidence_assigned_by_operator' THEN
        stretch_id IS NULL AND drone_id IS NOT NULL AND from_state IS NULL AND to_state IS NULL
        AND trip IS NULL AND evidence_id IS NOT NULL AND mission_id IS NOT NULL
        AND link_outcome = 'operator_assigned'
    WHEN 'evidence_cleared_by_operator' THEN
        stretch_id IS NULL AND drone_id IS NOT NULL AND from_state IS NULL AND to_state IS NULL
        AND trip IS NULL AND evidence_id IS NOT NULL AND mission_id IS NULL AND window_id IS NULL
        AND link_outcome = 'operator_cleared'
    ELSE 0
    END"""

TABLES["events"] = f"""
CREATE TABLE events (
    event_id      INTEGER PRIMARY KEY,
    job_id        INTEGER NOT NULL REFERENCES jobs (job_id),
    seq           INTEGER NOT NULL CHECK (seq >= 1),
    time_utc      TEXT    NOT NULL CHECK ({_non_blank('time_utc')}),
    kind          TEXT    NOT NULL CHECK (kind IN ({_sql_list(EVENT_KINDS)})),
    stretch_id    INTEGER,
    drone_id      INTEGER CHECK (drone_id IS NULL OR drone_id >= 0),
    from_state    TEXT    CHECK (from_state IS NULL OR from_state IN ({STATES_SQL})),
    to_state      TEXT    CHECK (to_state IS NULL OR to_state IN ({STATES_SQL})),
    reason        TEXT    NOT NULL CHECK ({_non_blank('reason')}),
    trip          INTEGER CHECK (trip IS NULL OR trip >= 1),
    evidence_id   INTEGER,
    mission_id    INTEGER,
    window_id     INTEGER,
    link_outcome  TEXT    CHECK (link_outcome IS NULL OR link_outcome IN ({_sql_list(LINK_OUTCOMES)})),
    data_json     TEXT    CHECK (data_json IS NULL OR json_valid(data_json)),
    CHECK ({_EVENT_SHAPE}
    ),
    FOREIGN KEY (job_id, stretch_id)  REFERENCES stretches (job_id, stretch_id),
    FOREIGN KEY (job_id, evidence_id) REFERENCES evidence (job_id, evidence_id),
    FOREIGN KEY (job_id, mission_id)  REFERENCES missions (job_id, mission_id),
    FOREIGN KEY (job_id, window_id)   REFERENCES mission_windows (job_id, window_id)
) STRICT
"""

TABLES["ledger_state"] = f"""
CREATE TABLE ledger_state (
    job_id       INTEGER NOT NULL,
    stretch_id   INTEGER NOT NULL,
    state        TEXT    NOT NULL CHECK (state IN ({STATES_SQL})),
    drone_id     INTEGER CHECK (drone_id IS NULL OR drone_id >= 0),
    trip         INTEGER CHECK (trip IS NULL OR trip >= 1),
    last_seq     INTEGER NOT NULL,
    updated_utc  TEXT    NOT NULL CHECK ({_non_blank('updated_utc')}),
    CHECK ((drone_id IS NULL) = (trip IS NULL)),
    CHECK ((state = 'planned') = (drone_id IS NULL)),
    PRIMARY KEY (job_id, stretch_id),
    FOREIGN KEY (job_id, stretch_id) REFERENCES stretches (job_id, stretch_id),
    FOREIGN KEY (job_id, last_seq)   REFERENCES events (job_id, seq)
) STRICT
"""

TABLES["evidence"] = f"""
CREATE TABLE evidence (
    evidence_id           INTEGER PRIMARY KEY,
    job_id                INTEGER NOT NULL REFERENCES jobs (job_id),
    type                  TEXT,
    drone_id              INTEGER CHECK (drone_id IS NULL OR drone_id >= 0),
    time_utc              TEXT,
    lat                   REAL    CHECK (lat IS NULL OR lat BETWEEN -90 AND 90),
    lon                   REAL    CHECK (lon IS NULL OR lon BETWEEN -180 AND 180),
    waypoint              INTEGER CHECK (waypoint IS NULL OR waypoint >= 0),
    file                  TEXT,
    duration_s            REAL    CHECK (duration_s IS NULL OR duration_s >= 0),
    source                TEXT,
    imported_utc          TEXT    NOT NULL CHECK ({_non_blank('imported_utc')}),
    validation_status     TEXT    NOT NULL CHECK (validation_status IN ({_sql_list(VALIDATION_STATUSES)})),
    validation_notes      TEXT,
    content_hash          TEXT,
    duplicate_of          INTEGER,
    corrects_evidence_id  INTEGER,
    raw_record            BLOB    NOT NULL,
    raw_form              TEXT    NOT NULL CHECK (raw_form IN ({_sql_list(RAW_FORMS)})),
    raw_sha256            TEXT    NOT NULL CHECK {_hex64('raw_sha256')},
    CHECK ((lat IS NULL) = (lon IS NULL)),
    CHECK (validation_status = 'rejected'
           OR (type IS NOT NULL AND drone_id IS NOT NULL AND time_utc IS NOT NULL)),
    CHECK ((content_hash IS NOT NULL) = (validation_status IN ('valid', 'duplicate'))),
    CHECK (content_hash IS NULL OR {_hex64('content_hash')}),
    CHECK ((duplicate_of IS NOT NULL) = (validation_status = 'duplicate')),
    CHECK (duplicate_of IS NULL OR duplicate_of <> evidence_id),
    CHECK (corrects_evidence_id IS NULL OR corrects_evidence_id <> evidence_id),
    CHECK ((raw_form = 'corrected_from_rejected') = (corrects_evidence_id IS NOT NULL)),
    CHECK (corrects_evidence_id IS NULL OR validation_status <> 'rejected'),
    CHECK ((validation_status <> 'rejected' AND corrects_evidence_id IS NULL)
           OR length(trim(coalesce(validation_notes, ''))) > 0),
    FOREIGN KEY (job_id, duplicate_of)         REFERENCES evidence (job_id, evidence_id),
    FOREIGN KEY (job_id, corrects_evidence_id) REFERENCES evidence (job_id, evidence_id)
) STRICT
"""

TABLES["missions"] = f"""
CREATE TABLE missions (
    mission_id    INTEGER PRIMARY KEY,
    job_id        INTEGER NOT NULL REFERENCES jobs (job_id),
    drone_id      INTEGER NOT NULL CHECK (drone_id >= 0),
    trip          INTEGER NOT NULL CHECK (trip >= 1),
    approved_utc  TEXT    NOT NULL CHECK ({_non_blank('approved_utc')}),
    request_json  TEXT    NOT NULL CHECK (json_valid(request_json))
) STRICT
"""

TABLES["mission_windows"] = f"""
CREATE TABLE mission_windows (
    window_id     INTEGER PRIMARY KEY,
    job_id        INTEGER NOT NULL REFERENCES jobs (job_id),
    drone_id      INTEGER NOT NULL CHECK (drone_id >= 0),
    started_utc   TEXT    NOT NULL CHECK ({_non_blank('started_utc')}),
    ended_utc     TEXT    NOT NULL CHECK ({_non_blank('ended_utc')}),
    source        TEXT    NOT NULL CHECK ({_non_blank('source')}),
    received_utc  TEXT    NOT NULL CHECK ({_non_blank('received_utc')})
) STRICT
"""

TABLES["drone_status"] = f"""
CREATE TABLE drone_status (
    status_id               INTEGER PRIMARY KEY,
    job_id                  INTEGER NOT NULL REFERENCES jobs (job_id),
    drone_id                INTEGER NOT NULL CHECK (drone_id BETWEEN 1 AND 255),
    health                  TEXT CHECK (health IS NULL OR health IN ('fine', 'suspect', 'lost')),
    armed                   INTEGER CHECK (armed IS NULL OR armed IN (0, 1)),
    battery_percent         REAL CHECK (battery_percent IS NULL OR battery_percent BETWEEN 0 AND 100),
    latitude                REAL CHECK (latitude IS NULL OR latitude BETWEEN -90 AND 90),
    longitude               REAL CHECK (longitude IS NULL OR longitude BETWEEN -180 AND 180),
    altitude_m              REAL,
    last_heartbeat_utc      TEXT CHECK (last_heartbeat_utc IS NULL OR length(last_heartbeat_utc) = 24),
    last_gps_utc             TEXT CHECK (last_gps_utc IS NULL OR length(last_gps_utc) = 24),
    received_utc             TEXT NOT NULL CHECK (length(received_utc) = 24),
    CHECK ((latitude IS NULL) = (longitude IS NULL))
) STRICT
"""


# --- Indexes ---------------------------------------------------------------------

INDEXES: dict[str, str] = {
    "stretches_start": "CREATE UNIQUE INDEX stretches_start ON stretches (job_id, start_chainage_m)",
    "events_job_seq": "CREATE UNIQUE INDEX events_job_seq ON events (job_id, seq)",
    "events_stretch_seq": "CREATE INDEX events_stretch_seq ON events (job_id, stretch_id, seq)",
    "events_evidence_seq": "CREATE INDEX events_evidence_seq ON events (job_id, evidence_id, seq)",
    "events_window_seq": "CREATE INDEX events_window_seq ON events (job_id, window_id, seq)",
    "events_mission": "CREATE INDEX events_mission ON events (job_id, mission_id, kind)",
    "drone_status_job": "CREATE INDEX drone_status_job ON drone_status (job_id, drone_id, status_id)",
    "evidence_job_id": "CREATE UNIQUE INDEX evidence_job_id ON evidence (job_id, evidence_id)",
    "evidence_one_valid": (
        "CREATE UNIQUE INDEX evidence_one_valid ON evidence (job_id, content_hash) "
        "WHERE validation_status = 'valid'"
    ),
    "evidence_one_correction": (
        "CREATE UNIQUE INDEX evidence_one_correction ON evidence (job_id, corrects_evidence_id) "
        "WHERE corrects_evidence_id IS NOT NULL"
    ),
    "evidence_drone_time": "CREATE INDEX evidence_drone_time ON evidence (job_id, drone_id, time_utc)",
    "missions_drone_trip": "CREATE UNIQUE INDEX missions_drone_trip ON missions (job_id, drone_id, trip)",
    "missions_job_id": "CREATE UNIQUE INDEX missions_job_id ON missions (job_id, mission_id)",
    "windows_job_id": "CREATE UNIQUE INDEX windows_job_id ON mission_windows (job_id, window_id)",
    "windows_drone_time": (
        "CREATE INDEX windows_drone_time ON mission_windows (job_id, drone_id, started_utc)"
    ),
}


# --- Triggers --------------------------------------------------------------------
# Every refusal is RAISE(ABORT, 'AG:<CODE>: <detail>'). store.py turns the
# AG: code into a named Brain error.


def _refuse(name: str, timing: str, table: str, code: str, detail: str, when: str | None = None) -> str:
    condition = f"\nWHEN {when}" if when else ""
    return (
        f"CREATE TRIGGER {name} {timing} ON {table}{condition}\n"
        f"BEGIN\n    SELECT RAISE(ABORT, 'AG:{code}: {detail}');\nEND"
    )


TRIGGERS: dict[str, str] = {}

# Common protections (change 1, A2): no table is ever updated or deleted,
# except ledger_state updates, which stage 1b's L2 will govern.
for _table, _prefix in (
    ("jobs", "j"), ("stretches", "s"), ("events", "e"),
    ("evidence", "v"), ("missions", "m"), ("mission_windows", "w"),
    ("drone_status", "d"),
):
    TRIGGERS[f"{_prefix}_no_update"] = _refuse(
        f"{_prefix}_no_update", "BEFORE UPDATE", _table, "IMMUTABLE", f"{_table} rows cannot be changed"
    )
    TRIGGERS[f"{_prefix}_no_delete"] = _refuse(
        f"{_prefix}_no_delete", "BEFORE DELETE", _table, "NO_DELETE", f"{_table} rows cannot be deleted"
    )

# L3: installed from stage 1a and kept in every later stage (errata, L3 note).
TRIGGERS["l_no_delete"] = _refuse(
    "l_no_delete", "BEFORE DELETE", "ledger_state", "NO_DELETE", "ledger_state rows cannot be deleted"
)

# J1: a job_id that already exists is refused before REPLACE could delete it (A2).
TRIGGERS["j_key"] = _refuse(
    "j_key", "BEFORE INSERT", "jobs", "DUPLICATE_KEY", "job_id already exists",
    when="NEW.job_id IS NOT NULL AND EXISTS (SELECT 1 FROM jobs WHERE job_id = NEW.job_id)",
)

TRIGGERS["d_key"] = _refuse(
    "d_key", "BEFORE INSERT", "drone_status", "DUPLICATE_KEY",
    "drone status snapshot with this receipt time already exists",
    when="EXISTS (SELECT 1 FROM drone_status WHERE job_id = NEW.job_id AND drone_id = NEW.drone_id AND received_utc = NEW.received_utc)",
)

# J4: the job's first event is written in the same statement as the job (A1).
TRIGGERS["j_created_event"] = """CREATE TRIGGER j_created_event AFTER INSERT ON jobs
BEGIN
    INSERT INTO events (job_id, seq, time_utc, kind, reason)
    VALUES (NEW.job_id, 1, NEW.created_utc, 'job_created', 'job created');
END"""

# E1: existing key refused (A2); seq must be the job's next number (change 1).
TRIGGERS["e_key"] = _refuse(
    "e_key", "BEFORE INSERT", "events", "DUPLICATE_KEY", "event_id or (job_id, seq) already exists",
    when=(
        "EXISTS (SELECT 1 FROM events WHERE event_id = NEW.event_id) "
        "OR EXISTS (SELECT 1 FROM events WHERE job_id = NEW.job_id AND seq = NEW.seq)"
    ),
)
TRIGGERS["e_seq_next"] = _refuse(
    "e_seq_next", "BEFORE INSERT", "events", "SEQ_NOT_NEXT", "seq must be the job''s highest seq plus 1",
    when="NEW.seq IS NOT (SELECT coalesce(max(seq), 0) + 1 FROM events WHERE job_id = NEW.job_id)",
)

# E2: seq 1 is the job_created event, and job_created is only ever seq 1 (A1).
TRIGGERS["e_first_event"] = _refuse(
    "e_first_event", "BEFORE INSERT", "events", "FIRST_EVENT", "seq 1 must be job_created and only seq 1",
    when="(NEW.seq = 1) <> (NEW.kind = 'job_created')",
)

# ============================================================================
# Stage 1b: stretches, ledger_state and missions (rev 6 catalogue + A8, A9)
# ============================================================================

_NEXT_SEQ = "(SELECT coalesce(max(seq), 0) + 1 FROM events WHERE job_id = NEW.job_id)"

# --- stretches -------------------------------------------------------------------

# S1: an existing (job_id, stretch_id) or (job_id, start_chainage_m) is refused (A2).
TRIGGERS["s_key"] = _refuse(
    "s_key", "BEFORE INSERT", "stretches", "DUPLICATE_KEY",
    "(job_id, stretch_id) or (job_id, start_chainage_m) already exists",
    when=(
        "EXISTS (SELECT 1 FROM stretches WHERE job_id = NEW.job_id AND stretch_id = NEW.stretch_id) "
        "OR EXISTS (SELECT 1 FROM stretches WHERE job_id = NEW.job_id "
        "AND start_chainage_m = NEW.start_chainage_m)"
    ),
)

# S4 (A9): the stretch's load event is written in the same statement. That
# event fires E12, which creates the planned ledger row.
TRIGGERS["s_loaded_event"] = f"""CREATE TRIGGER s_loaded_event AFTER INSERT ON stretches
BEGIN
    INSERT INTO events (job_id, seq, time_utc, kind, stretch_id, to_state, reason, data_json)
    VALUES (NEW.job_id, {_NEXT_SEQ}, NEW.loaded_utc, 'stretch_loaded', NEW.stretch_id,
            'planned', 'stretch loaded', NEW.input_record_json);
END"""

# --- E3 and E12: loading ---------------------------------------------------------

TRIGGERS["e_load_stretch_exists"] = _refuse(
    "e_load_stretch_exists", "BEFORE INSERT", "events", "STRETCH_MISSING",
    "stretch_loaded needs an existing stretch",
    when=(
        "NEW.kind = 'stretch_loaded' AND NOT EXISTS (SELECT 1 FROM stretches "
        "WHERE job_id = NEW.job_id AND stretch_id = NEW.stretch_id)"
    ),
)
TRIGGERS["e_load_once"] = _refuse(
    "e_load_once", "BEFORE INSERT", "events", "ALREADY_LOADED",
    "the stretch is already loaded",
    when=(
        "NEW.kind = 'stretch_loaded' AND ("
        "EXISTS (SELECT 1 FROM ledger_state WHERE job_id = NEW.job_id AND stretch_id = NEW.stretch_id) "
        "OR EXISTS (SELECT 1 FROM events WHERE job_id = NEW.job_id AND stretch_id = NEW.stretch_id "
        "AND kind = 'stretch_loaded'))"
    ),
)

# E12: the stretch's planned ledger row, created by its load event.
TRIGGERS["e_create_ledger_row"] = """CREATE TRIGGER e_create_ledger_row AFTER INSERT ON events
WHEN NEW.kind = 'stretch_loaded'
BEGIN
    INSERT INTO ledger_state (job_id, stretch_id, state, drone_id, trip, last_seq, updated_utc)
    VALUES (NEW.job_id, NEW.stretch_id, 'planned', NULL, NULL, NEW.seq, NEW.time_utc);
END"""

# --- E4 and E13: state changes ------------------------------------------------------

_LEDGER_ROW = "FROM ledger_state WHERE job_id = NEW.job_id AND stretch_id = NEW.stretch_id"
_ALLOWED_PAIRS_SQL = ", ".join(f"'{source}>{target}'" for source, target in ALLOWED_STATE_PAIRS)

TRIGGERS["e4_loaded"] = _refuse(
    "e4_loaded", "BEFORE INSERT", "events", "STRETCH_NOT_LOADED",
    "state_change needs a loaded stretch",
    when=f"NEW.kind = 'state_change' AND NOT EXISTS (SELECT 1 {_LEDGER_ROW})",
)
TRIGGERS["e4_from_state"] = _refuse(
    "e4_from_state", "BEFORE INSERT", "events", "STATE_MISMATCH",
    "from_state must equal the stretch''s current state",
    when=(
        f"NEW.kind = 'state_change' AND EXISTS (SELECT 1 {_LEDGER_ROW}) "
        f"AND (SELECT state {_LEDGER_ROW}) IS NOT NEW.from_state"
    ),
)
TRIGGERS["e4_pair"] = _refuse(
    "e4_pair", "BEFORE INSERT", "events", "TRANSITION_NOT_ALLOWED",
    "the state change is not one of the 10 allowed",
    when=f"NEW.kind = 'state_change' AND (NEW.from_state || '>' || NEW.to_state) NOT IN ({_ALLOWED_PAIRS_SQL})",
)
TRIGGERS["e4_continuity"] = _refuse(
    "e4_continuity", "BEFORE INSERT", "events", "DRONE_TRIP_CHANGED",
    "only a change to assigned may change drone or trip",
    when=(
        f"NEW.kind = 'state_change' AND NEW.to_state <> 'assigned' AND EXISTS (SELECT 1 {_LEDGER_ROW}) "
        f"AND ((SELECT drone_id {_LEDGER_ROW}) IS NOT NEW.drone_id "
        f"OR (SELECT trip {_LEDGER_ROW}) IS NOT NEW.trip)"
    ),
)
TRIGGERS["e4_mission"] = _refuse(
    "e4_mission", "BEFORE INSERT", "events", "MISSION_NOT_APPROVED",
    "assigned needs an approved mission with the same drone and trip",
    when=(
        "NEW.kind = 'state_change' AND NEW.to_state = 'assigned' AND NOT EXISTS ("
        "SELECT 1 FROM missions m WHERE m.job_id = NEW.job_id AND m.mission_id = NEW.mission_id "
        "AND m.drone_id = NEW.drone_id AND m.trip = NEW.trip AND EXISTS ("
        "SELECT 1 FROM events a WHERE a.job_id = NEW.job_id AND a.kind = 'mission_approved' "
        "AND a.mission_id = m.mission_id))"
    ),
)
TRIGGERS["e4_new_drone"] = _refuse(
    "e4_new_drone", "BEFORE INSERT", "events", "SAME_DRONE_REASSIGNED",
    "reassigned work must go to a different drone",
    when=(
        f"NEW.kind = 'state_change' AND NEW.from_state = 'reassigned' AND NEW.to_state = 'assigned' "
        f"AND (SELECT drone_id {_LEDGER_ROW}) IS NEW.drone_id"
    ),
)

# E13: the ledger row is moved by the event, in the same statement.
TRIGGERS["e_apply_state_change"] = """CREATE TRIGGER e_apply_state_change AFTER INSERT ON events
WHEN NEW.kind = 'state_change'
BEGIN
    UPDATE ledger_state
       SET state = NEW.to_state, drone_id = NEW.drone_id, trip = NEW.trip,
           last_seq = NEW.seq, updated_utc = NEW.time_utc
     WHERE job_id = NEW.job_id AND stretch_id = NEW.stretch_id;
END"""

# --- ledger_state: L1 (insert) and L2 (update); L3 (delete) is above ------------------

TRIGGERS["l_key"] = _refuse(
    "l_key", "BEFORE INSERT", "ledger_state", "DUPLICATE_KEY", "the stretch already has a ledger row",
    when="EXISTS (SELECT 1 FROM ledger_state WHERE job_id = NEW.job_id AND stretch_id = NEW.stretch_id)",
)
# L1: a row must be exactly what E12 produces from the stretch's load event.
TRIGGERS["l_insert_rules"] = _refuse(
    "l_insert_rules", "BEFORE INSERT", "ledger_state", "LEDGER_INSERT_INVALID",
    "a ledger row must match its stretch_loaded event: planned, no drone or trip",
    when=(
        "NEW.state IS NOT 'planned' OR NEW.drone_id IS NOT NULL OR NEW.trip IS NOT NULL "
        "OR NOT EXISTS (SELECT 1 FROM events e WHERE e.job_id = NEW.job_id AND e.seq = NEW.last_seq "
        "AND e.kind = 'stretch_loaded' AND e.stretch_id = NEW.stretch_id AND e.time_utc IS NEW.updated_utc)"
    ),
)
# L2 (change 2): an update must apply the NEXT unapplied state_change of this
# stretch (smallest seq above the current last_seq), exactly as it describes.
TRIGGERS["l_update_rules"] = _refuse(
    "l_update_rules", "BEFORE UPDATE", "ledger_state", "LEDGER_UPDATE_INVALID",
    "an update must apply the next state_change event of this stretch",
    when=(
        "NEW.job_id IS NOT OLD.job_id OR NEW.stretch_id IS NOT OLD.stretch_id "
        "OR NOT EXISTS (SELECT 1 FROM events e WHERE e.job_id = OLD.job_id "
        "AND e.stretch_id = OLD.stretch_id AND e.kind = 'state_change' AND e.seq = NEW.last_seq "
        "AND e.seq = (SELECT min(x.seq) FROM events x WHERE x.job_id = OLD.job_id "
        "AND x.stretch_id = OLD.stretch_id AND x.kind = 'state_change' AND x.seq > OLD.last_seq) "
        "AND e.from_state IS OLD.state AND e.to_state IS NEW.state "
        "AND e.drone_id IS NEW.drone_id AND e.trip IS NEW.trip AND e.time_utc IS NEW.updated_utc)"
    ),
)

# --- missions: M1, M4 and E5 -------------------------------------------------------

TRIGGERS["m_key"] = _refuse(
    "m_key", "BEFORE INSERT", "missions", "DUPLICATE_KEY",
    "mission_id or (job_id, drone_id, trip) already exists",
    when=(
        "EXISTS (SELECT 1 FROM missions WHERE mission_id = NEW.mission_id) "
        "OR EXISTS (SELECT 1 FROM missions WHERE job_id = NEW.job_id AND drone_id = NEW.drone_id "
        "AND trip = NEW.trip)"
    ),
)
TRIGGERS["m_trip_next"] = _refuse(
    "m_trip_next", "BEFORE INSERT", "missions", "TRIP_NOT_NEXT",
    "trip must be the drone''s highest trip in the job plus 1",
    when=(
        "NEW.trip IS NOT (SELECT coalesce(max(trip), 0) + 1 FROM missions "
        "WHERE job_id = NEW.job_id AND drone_id = NEW.drone_id)"
    ),
)
# M4 (A8): the mission's approval event is written in the same statement.
TRIGGERS["m_approved_event"] = f"""CREATE TRIGGER m_approved_event AFTER INSERT ON missions
BEGIN
    INSERT INTO events (job_id, seq, time_utc, kind, drone_id, trip, mission_id, reason)
    VALUES (NEW.job_id, {_NEXT_SEQ}, NEW.approved_utc, 'mission_approved', NEW.drone_id,
            NEW.trip, NEW.mission_id, 'mission approved');
END"""
TRIGGERS["e5_match"] = _refuse(
    "e5_match", "BEFORE INSERT", "events", "MISSION_MISMATCH",
    "mission_approved must match its mission''s drone and trip",
    when=(
        "NEW.kind = 'mission_approved' AND NOT EXISTS (SELECT 1 FROM missions WHERE job_id = NEW.job_id "
        "AND mission_id = NEW.mission_id AND drone_id = NEW.drone_id AND trip = NEW.trip)"
    ),
)
TRIGGERS["e5_once"] = _refuse(
    "e5_once", "BEFORE INSERT", "events", "ALREADY_APPROVED", "the mission is already approved",
    when=(
        "NEW.kind = 'mission_approved' AND EXISTS (SELECT 1 FROM events WHERE job_id = NEW.job_id "
        "AND kind = 'mission_approved' AND mission_id = NEW.mission_id)"
    ),
)

# ============================================================================
# Stage 1c: evidence, mission_windows and the six link kinds (rev 6 + change 3)
# No interim triggers remain after this stage (A7).
# ============================================================================

# Kept for the record of what stage 1b enabled; no trigger uses it any more.
STAGE_1B_EVENT_KINDS: tuple[str, ...] = ("job_created", "stretch_loaded", "state_change", "mission_approved")

# --- evidence: V1, V2, V3 ------------------------------------------------------------

# V1: every unique rule of evidence, including both partial ones (A2).
TRIGGERS["v_key"] = _refuse(
    "v_key", "BEFORE INSERT", "evidence", "DUPLICATE_KEY",
    "evidence_id exists, a valid row with this content_hash exists, or the rejected row is already corrected",
    when=(
        "EXISTS (SELECT 1 FROM evidence WHERE evidence_id = NEW.evidence_id) "
        "OR (NEW.validation_status = 'valid' AND EXISTS (SELECT 1 FROM evidence WHERE job_id = NEW.job_id "
        "AND validation_status = 'valid' AND content_hash = NEW.content_hash)) "
        "OR (NEW.corrects_evidence_id IS NOT NULL AND EXISTS (SELECT 1 FROM evidence "
        "WHERE job_id = NEW.job_id AND corrects_evidence_id = NEW.corrects_evidence_id))"
    ),
)
# V2: a duplicate points at the one valid original with the same hash, same job.
TRIGGERS["v_duplicate_target"] = _refuse(
    "v_duplicate_target", "BEFORE INSERT", "evidence", "DUPLICATE_TARGET_INVALID",
    "duplicate_of must be a valid row of the same job with the same content_hash",
    when=(
        "NEW.validation_status = 'duplicate' AND NOT EXISTS (SELECT 1 FROM evidence "
        "WHERE job_id = NEW.job_id AND evidence_id = NEW.duplicate_of AND validation_status = 'valid' "
        "AND content_hash IS NEW.content_hash)"
    ),
)
# V3: a correction points at a rejected row of the same job ...
TRIGGERS["v_correction_target"] = _refuse(
    "v_correction_target", "BEFORE INSERT", "evidence", "CORRECTION_TARGET_INVALID",
    "corrects_evidence_id must be a rejected row of the same job",
    when=(
        "NEW.corrects_evidence_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM evidence "
        "WHERE job_id = NEW.job_id AND evidence_id = NEW.corrects_evidence_id "
        "AND validation_status = 'rejected')"
    ),
)
# ... and keeps that row's original bytes, byte for byte (V3 strengthening, approved by B).
TRIGGERS["v_correction_bytes"] = _refuse(
    "v_correction_bytes", "BEFORE INSERT", "evidence", "CORRECTION_BYTES_DIFFER",
    "a correction must keep the rejected row''s raw_record byte for byte",
    when=(
        "NEW.corrects_evidence_id IS NOT NULL AND EXISTS (SELECT 1 FROM evidence "
        "WHERE job_id = NEW.job_id AND evidence_id = NEW.corrects_evidence_id "
        "AND raw_record IS NOT NEW.raw_record)"
    ),
)

# --- mission_windows: W1 ---------------------------------------------------------------

TRIGGERS["w_key"] = _refuse(
    "w_key", "BEFORE INSERT", "mission_windows", "DUPLICATE_KEY", "window_id already exists",
    when="EXISTS (SELECT 1 FROM mission_windows WHERE window_id = NEW.window_id)",
)

# --- shared lookups for E6-E11 ---------------------------------------------------------

_WINDOW_KINDS = "'window_linked', 'window_relinked_by_operator', 'window_unlinked_by_operator'"
_LINK_KINDS = "'evidence_linked', 'evidence_assigned_by_operator', 'evidence_cleared_by_operator'"
_WINDOW_DRONE = "(SELECT drone_id FROM mission_windows WHERE job_id = NEW.job_id AND window_id = NEW.window_id)"
_MISSION_DRONE = "(SELECT drone_id FROM missions WHERE job_id = NEW.job_id AND mission_id = NEW.mission_id)"
_EVIDENCE_DRONE = "(SELECT drone_id FROM evidence WHERE job_id = NEW.job_id AND evidence_id = NEW.evidence_id)"
_EVIDENCE_STATUS = (
    "(SELECT validation_status FROM evidence WHERE job_id = NEW.job_id AND evidence_id = NEW.evidence_id)"
)
_WINDOW_HAS_EVENT = (
    f"EXISTS (SELECT 1 FROM events WHERE job_id = NEW.job_id AND window_id = NEW.window_id "
    f"AND kind IN ({_WINDOW_KINDS}))"
)
# A window's current mission: mission_id of its latest window event by seq (NULL after an unlink).
_WINDOW_CURRENT_MISSION = (
    f"(SELECT mission_id FROM events WHERE job_id = NEW.job_id AND window_id = NEW.window_id "
    f"AND kind IN ({_WINDOW_KINDS}) ORDER BY seq DESC LIMIT 1)"
)
_LATEST_LINK_KIND = (
    f"(SELECT kind FROM events WHERE job_id = NEW.job_id AND evidence_id = NEW.evidence_id "
    f"AND kind IN ({_LINK_KINDS}) ORDER BY seq DESC LIMIT 1)"
)

# --- E6: automatic window link, once ----------------------------------------------------

TRIGGERS["e6_once"] = _refuse(
    "e6_once", "BEFORE INSERT", "events", "WINDOW_ALREADY_LINKED",
    "a window is linked automatically only once; changes are operator relinks",
    when=f"NEW.kind = 'window_linked' AND {_WINDOW_HAS_EVENT}",
)
TRIGGERS["e6_drones"] = _refuse(
    "e6_drones", "BEFORE INSERT", "events", "DRONE_MISMATCH",
    "window, event and mission must be the same drone",
    when=f"NEW.kind = 'window_linked' AND ({_WINDOW_DRONE} IS NOT NEW.drone_id OR {_MISSION_DRONE} IS NOT NEW.drone_id)",
)

# --- E7: operator relink ------------------------------------------------------------------

TRIGGERS["e7_linked_before"] = _refuse(
    "e7_linked_before", "BEFORE INSERT", "events", "WINDOW_NOT_LINKED",
    "a relink needs an earlier link of the window",
    when=f"NEW.kind = 'window_relinked_by_operator' AND NOT {_WINDOW_HAS_EVENT}",
)
TRIGGERS["e7_new_mission"] = _refuse(
    "e7_new_mission", "BEFORE INSERT", "events", "SAME_MISSION",
    "a relink must name a different mission from the window''s current one",
    when=f"NEW.kind = 'window_relinked_by_operator' AND {_WINDOW_CURRENT_MISSION} IS NEW.mission_id",
)
TRIGGERS["e7_drones"] = _refuse(
    "e7_drones", "BEFORE INSERT", "events", "DRONE_MISMATCH",
    "window, event and mission must be the same drone",
    when=(
        f"NEW.kind = 'window_relinked_by_operator' "
        f"AND ({_WINDOW_DRONE} IS NOT NEW.drone_id OR {_MISSION_DRONE} IS NOT NEW.drone_id)"
    ),
)

# --- E8: operator unlink ------------------------------------------------------------------

TRIGGERS["e8_linked"] = _refuse(
    "e8_linked", "BEFORE INSERT", "events", "WINDOW_NOT_LINKED",
    "only a window that currently has a mission can be unlinked",
    when=f"NEW.kind = 'window_unlinked_by_operator' AND {_WINDOW_CURRENT_MISSION} IS NULL",
)
TRIGGERS["e8_drones"] = _refuse(
    "e8_drones", "BEFORE INSERT", "events", "DRONE_MISMATCH",
    "window and event must be the same drone",
    when=f"NEW.kind = 'window_unlinked_by_operator' AND {_WINDOW_DRONE} IS NOT NEW.drone_id",
)

# --- E9, E10, E11: evidence links -----------------------------------------------------------

TRIGGERS["e9_11_valid"] = _refuse(
    "e9_11_valid", "BEFORE INSERT", "events", "EVIDENCE_NOT_VALID",
    "only valid evidence can be linked, assigned or cleared",
    when=f"NEW.kind IN ({_LINK_KINDS}) AND {_EVIDENCE_STATUS} IS NOT 'valid'",
)
TRIGGERS["e9_11_drone"] = _refuse(
    "e9_11_drone", "BEFORE INSERT", "events", "DRONE_MISMATCH",
    "the event''s drone must be the evidence''s drone",
    when=f"NEW.kind IN ({_LINK_KINDS}) AND {_EVIDENCE_DRONE} IS NOT NEW.drone_id",
)
# E9: automatic linking never follows an operator decision (rev 5, fix 2).
TRIGGERS["e9_operator"] = _refuse(
    "e9_operator", "BEFORE INSERT", "events", "OPERATOR_DECIDED",
    "the evidence has an operator decision; automatic linking stops",
    when=(
        f"NEW.kind = 'evidence_linked' AND {_LATEST_LINK_KIND} "
        f"IN ('evidence_assigned_by_operator', 'evidence_cleared_by_operator')"
    ),
)
TRIGGERS["e9_matched_drones"] = _refuse(
    "e9_matched_drones", "BEFORE INSERT", "events", "DRONE_MISMATCH",
    "a matched link needs window, mission and evidence of the same drone",
    when=(
        f"NEW.kind = 'evidence_linked' AND NEW.link_outcome = 'matched' "
        f"AND ({_WINDOW_DRONE} IS NOT {_EVIDENCE_DRONE} OR {_MISSION_DRONE} IS NOT {_EVIDENCE_DRONE})"
    ),
)
TRIGGERS["e9_window_mission"] = _refuse(
    "e9_window_mission", "BEFORE INSERT", "events", "WINDOW_MISSION_MISMATCH",
    "a matched link must name the window''s current mission",
    when=(
        f"NEW.kind = 'evidence_linked' AND NEW.link_outcome = 'matched' "
        f"AND {_WINDOW_CURRENT_MISSION} IS NOT NEW.mission_id"
    ),
)
# E10: operator assignment needs the mission (and any named window) of the evidence's drone.
TRIGGERS["e10_drones"] = _refuse(
    "e10_drones", "BEFORE INSERT", "events", "DRONE_MISMATCH",
    "mission and any named window must be the evidence''s drone",
    when=(
        f"NEW.kind = 'evidence_assigned_by_operator' AND ({_MISSION_DRONE} IS NOT NEW.drone_id "
        f"OR (NEW.window_id IS NOT NULL AND {_WINDOW_DRONE} IS NOT NEW.drone_id))"
    ),
)


def all_statements(version: int = SCHEMA_VERSION) -> list[str]:
    """Every CREATE statement, in an order SQLite accepts: tables, indexes, triggers."""
    if version not in (1, SCHEMA_VERSION):
        raise ValueError(f"Unsupported schema version {version}.")
    tables = TABLES if version == SCHEMA_VERSION else {k: v for k, v in TABLES.items() if k != "drone_status"}
    indexes = INDEXES if version == SCHEMA_VERSION else {k: v for k, v in INDEXES.items() if k != "drone_status_job"}
    triggers = TRIGGERS if version == SCHEMA_VERSION else {k: v for k, v in TRIGGERS.items() if not k.startswith("d_")}
    return [*tables.values(), *indexes.values(), *triggers.values()]
