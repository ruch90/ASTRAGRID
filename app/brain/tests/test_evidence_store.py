"""Stage 5: evidence intake, duplicates, corrections and reading (evidence_store.py).

  A. Valid imports and read-back
  B. Duplicates point directly at the valid original
  C. Rejected arrivals are stored, never discarded (E2)
  D. Object import (P19 provisional)
  E. Corrections (Rev6 change 3); only a valid row is usable
  F. Only valid evidence can be linked or assigned (accepted trigger e9_11_valid)
  G. Inputs, read-only handles, rollback and locking
  H. Code guards
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from app.brain import evidence_contract as ec
from app.brain import evidence_store as es
from app.brain import ledger, store
from app.brain.errors import ContractError
from app.brain.storage_errors import DatabaseRuleError, StorageError
from app.brain.tests.replay_helpers import T1, add_mission, new_job_db, raw_event, triggers_removed, writer
from app.brain.tests.storage_helpers import BUSY_TIMEOUT_MS, insert_evidence, insert_window, logical_snapshot

B = BUSY_TIMEOUT_MS
POSITION = (b'{"type":"position","drone_id":3,"time_utc":"2026-12-12T10:00:00.000Z",'
            b'"lat":19.0760,"lon":72.8777,"source":"live"}')
FOOTAGE_NO_DRONE = (b'{"type":"footage","time_utc":"2026-12-12T10:00:00.000Z","file":"clip.mp4",'
                    b'"source":"video_file","camera_time_raw":"2026:12:12 15:30:00"}')
FOOTAGE_WITH_DRONE = (b'{"type":"footage","drone_id":3,"time_utc":"2026-12-12T10:00:00.000Z","file":"clip.mp4",'
                      b'"source":"video_file"}')


@pytest.fixture
def handle(tmp_path):
    opened = store.open_database(new_job_db(tmp_path / "brain.db", jobs=2), busy_timeout_ms=B)
    yield opened
    opened.close()


def imp(handle, raw: bytes, job: int = 1) -> es.ImportResult:
    return es.import_evidence(handle, job_id=job, raw_bytes=raw, now_utc=T1)


def get(handle, evidence_id: int, job: int = 1) -> es.StoredEvidence:
    return es.get_evidence(handle, job_id=job, evidence_id=evidence_id)


def count(handle) -> int:
    return handle.connection.execute("SELECT count(*) FROM evidence").fetchone()[0]


def refused(handle, error_type, call):
    before = logical_snapshot(handle.connection)
    with pytest.raises(error_type) as caught:
        call()
    assert logical_snapshot(handle.connection) == before and not handle.connection.in_transaction
    return caught.value


# --- A. Valid imports -----------------------------------------------------------------------------------


def test_a_valid_record_is_stored_and_read_back_exactly(handle):
    result = imp(handle, POSITION)
    assert (result.status, result.usable, result.duplicate_of, result.reason) == ("valid", True, None, None)
    row = get(handle, result.evidence_id)
    assert (row.type, row.drone_id, row.time_utc, row.source) == ("position", 3, "2026-12-12T10:00:00.000Z", "live")
    assert (row.lat, row.lon) == (Decimal("19.076"), Decimal("72.8777")) and row.waypoint is None
    assert row.raw_record == POSITION and row.raw_form == "received_bytes" and row.imported_utc == T1
    assert row.content_hash == result.content_hash == ec.parse_evidence_record(ec.decode_record(POSITION)).content_hash()
    assert row.validation_notes is None and row.usable


def test_stored_reals_read_back_as_the_hashed_decimals(handle):
    raw = (b'{"type":"position","drone_id":1,"time_utc":"2026-12-12T10:00:00.000Z","lat":-33.868820000000,'
           b'"lon":151.2093,"duration_s":12.345678901234,"source":"flight_log"}')
    result = imp(handle, raw)
    record = ec.parse_evidence_record(ec.decode_record(raw))
    stored = handle.connection.execute("SELECT lat, lon, duration_s FROM evidence WHERE evidence_id = ?",
                                       (result.evidence_id,)).fetchone()
    assert [ec.stored_real_canonical(v) for v in stored] == [
        ec.canonical_decimal(record.lat), ec.canonical_decimal(record.lon), ec.canonical_decimal(record.duration_s)]


def test_get_evidence_for_job_reads_all_arrivals_on_query_only_handle(handle):
    first = imp(handle, POSITION, job=1)
    rejected = imp(handle, b"not-json", job=1)
    other_job = imp(handle, POSITION, job=2)
    connection = store.connect(handle.path, busy_timeout_ms=B, read_only=True)
    readonly = store.StoreHandle(handle.path, connection, writable=False, findings=())
    try:
        records = es.get_evidence_for_job(readonly, job_id=1)
        assert [row.evidence_id for row in records] == [first.evidence_id, rejected.evidence_id]
        assert [row.validation_status for row in records] == ["valid", "rejected"]
        assert all(row.job_id == 1 for row in records)
        assert es.get_evidence_for_job(readonly, job_id=2)[0].evidence_id == other_job.evidence_id
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE must_not_write (id INTEGER)")
    finally:
        readonly.close()


def test_raw_camera_time_is_kept_and_returned_but_not_hashed(handle):
    with_time = imp(handle, FOOTAGE_WITH_DRONE[:-1] + b',"camera_time_raw":"2026:12:12 15:30:00"}')
    assert get(handle, with_time.evidence_id).camera_time_raw == "2026:12:12 15:30:00"
    without = imp(handle, FOOTAGE_WITH_DRONE)
    assert without.status == "duplicate" and without.duplicate_of == with_time.evidence_id
    assert get(handle, without.evidence_id).camera_time_raw is None


def test_intake_writes_only_the_evidence_table(handle):
    def other_tables():
        return {t: handle.connection.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall()
                for t in ("jobs", "stretches", "events", "ledger_state", "missions", "mission_windows")}
    before = other_tables()
    imp(handle, POSITION)
    imp(handle, POSITION)
    rejected = imp(handle, FOOTAGE_NO_DRONE)
    es.correct_rejected_evidence(handle, job_id=1, rejected_evidence_id=rejected.evidence_id, drone_id=3,
                                 reason="r", now_utc=T1)
    assert other_tables() == before


# --- B. Duplicates point directly at the valid original ---------------------------------------------------------


def test_every_copy_points_at_the_original_never_at_another_duplicate(handle):
    first = imp(handle, POSITION)
    copies = [imp(handle, POSITION.replace(b"19.0760", text)) for text in (b"19.076", b"1.9076E1", b"19.07600")]
    assert [(c.status, c.duplicate_of, c.usable) for c in copies] == [("duplicate", first.evidence_id, False)] * 3
    for row in handle.connection.execute("SELECT duplicate_of, content_hash FROM evidence "
                                         "WHERE validation_status = 'duplicate'"):
        target = handle.connection.execute("SELECT validation_status, content_hash FROM evidence WHERE evidence_id = ?",
                                           (row[0],)).fetchone()
        assert target == ("valid", row[1])


def test_the_database_refuses_a_duplicate_of_a_duplicate(handle):
    first = imp(handle, POSITION)
    second = imp(handle, POSITION)
    with pytest.raises(sqlite3.IntegrityError, match="DUPLICATE_TARGET_INVALID"):
        insert_evidence(handle.connection, status="duplicate", content_hash=first.content_hash,
                        duplicate_of=second.evidence_id, raw=b"x")
    with pytest.raises(sqlite3.IntegrityError, match="DUPLICATE_KEY"):
        insert_evidence(handle.connection, content_hash=first.content_hash, raw=b"y")


def test_live_and_flight_log_records_are_both_valid(handle):
    live = imp(handle, POSITION)
    log = imp(handle, POSITION.replace(b'"live"', b'"flight_log"'))
    assert (live.status, log.status) == ("valid", "valid")


def test_the_same_record_in_another_job_is_valid_there(handle):
    assert imp(handle, POSITION, job=1).status == "valid"
    assert imp(handle, POSITION, job=2).status == "valid"
    assert imp(handle, POSITION, job=2).duplicate_of == 2


# --- C. Rejected arrivals ------------------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "reason"), [
    (FOOTAGE_NO_DRONE, "drone_id missing"), (b"\xff\x00 not json", "not valid UTF-8"),
    (b'{"type":"position"', "not valid JSON"), (POSITION.replace(b"19.0760", b"19.07600000000000001"),
                                                "cannot be stored exactly as a REAL"),
    (POSITION.replace(b".000Z", b"Z"), "time_utc must be UTC"), (POSITION.replace(b'"live"', b'"video_file"'),
                                                                 "is not allowed for type"),
])
def test_rejected_records_keep_their_bytes_and_reason(handle, raw, reason):
    result = imp(handle, raw)
    assert (result.status, result.usable, result.content_hash) == ("rejected", False, None)
    assert reason in result.reason
    row = get(handle, result.evidence_id)
    assert row.raw_record == raw and row.raw_sha256 == ec.raw_sha256(raw) and row.validation_notes == result.reason
    assert (row.type, row.drone_id, row.time_utc, row.lat, row.lon, row.waypoint, row.file, row.duration_s,
            row.source, row.camera_time_raw) == (None,) * 10


def test_the_missing_drone_reason_is_exactly_the_rev6_wording(handle):
    assert imp(handle, FOOTAGE_NO_DRONE).reason == "drone_id missing"


# --- D. Object import (P19 provisional) -------------------------------------------------------------------------


def test_an_object_is_stored_as_brain_serialized(handle):
    record = {"type": "position", "drone_id": 3, "time_utc": "2026-12-12T10:00:00.000Z", "lat": 19.076,
              "lon": 72.8777, "source": "live"}
    result = es.import_evidence_object(handle, job_id=1, record=record, now_utc=T1)
    row = get(handle, result.evidence_id)
    assert row.raw_form == "brain_serialized" and row.raw_record == ec.serialize_object(record)
    assert imp(handle, POSITION).duplicate_of == result.evidence_id  # same evidence as the byte import


def test_an_invalid_object_is_stored_rejected(handle):
    result = es.import_evidence_object(handle, job_id=1, record={"type": "position"}, now_utc=T1)
    assert result.status == "rejected" and get(handle, result.evidence_id).raw_form == "brain_serialized"


@pytest.mark.parametrize("record", [{"lat": float("nan")}, {"x": object()}, ["not", "a", "mapping"]])
def test_an_object_that_is_not_json_stores_nothing(handle, record):
    refused(handle, ContractError, lambda: es.import_evidence_object(handle, job_id=1, record=record, now_utc=T1))


# --- E. Corrections ------------------------------------------------------------------------------------------------


def correct(handle, target, drone=3, reason="Operator: drone 3 per the flight sheet", job=1):
    return es.correct_rejected_evidence(handle, job_id=job, rejected_evidence_id=target, drone_id=drone,
                                        reason=reason, now_utc=T1)


def test_a_valid_correction(handle):
    rejected = imp(handle, FOOTAGE_NO_DRONE)
    result = correct(handle, rejected.evidence_id, reason="  drone 3, said the pilot  ")
    assert (result.status, result.usable, result.duplicate_of) == ("valid", True, None)
    row = get(handle, result.evidence_id)
    assert row.raw_record == FOOTAGE_NO_DRONE and row.raw_form == "corrected_from_rejected"
    assert row.corrects_evidence_id == rejected.evidence_id and row.drone_id == 3
    assert row.validation_notes == "  drone 3, said the pilot  "  # word for word
    assert row.camera_time_raw == "2026:12:12 15:30:00"
    original = get(handle, rejected.evidence_id)
    assert original.validation_status == "rejected" and not original.usable  # unchanged


def test_a_correction_identical_to_valid_evidence_is_a_non_usable_duplicate(handle):
    original = imp(handle, FOOTAGE_WITH_DRONE[:-1] + b',"camera_time_raw":"x"}')
    rejected = imp(handle, FOOTAGE_NO_DRONE)
    result = correct(handle, rejected.evidence_id)
    assert (result.status, result.usable, result.duplicate_of) == ("duplicate", False, original.evidence_id)
    row = get(handle, result.evidence_id)
    assert row.corrects_evidence_id == rejected.evidence_id and not row.usable


def _rejected_for_other_reason(handle):
    return imp(handle, FOOTAGE_WITH_DRONE.replace(b'"video_file"', b'"live"')).evidence_id


def _rejected_for_two_reasons(handle):
    return imp(handle, FOOTAGE_NO_DRONE.replace(b'"video_file"', b'"live"')).evidence_id


def _unreadable(handle):
    return imp(handle, b"\xff not a record").evidence_id


def _valid_row(handle):
    return imp(handle, POSITION).evidence_id


def _already_corrected(handle):
    target = imp(handle, FOOTAGE_NO_DRONE).evidence_id
    correct(handle, target)
    return target


def _rejected_for_a_bad_drone_id(handle):
    """The record carries a drone_id, but a malformed one: a correction must not replace it."""
    return imp(handle, FOOTAGE_WITH_DRONE.replace(b'"drone_id":3', b'"drone_id":"3"')).evidence_id


def _a_correction_row(handle):
    """A valid correction whose bytes lack a drone_id: it is not rejected, so it cannot be corrected."""
    return correct(handle, imp(handle, FOOTAGE_NO_DRONE).evidence_id).evidence_id


@pytest.mark.parametrize("make", [_rejected_for_other_reason, _rejected_for_two_reasons, _unreadable, _valid_row,
                                  _already_corrected, _rejected_for_a_bad_drone_id, _a_correction_row])
def test_corrections_that_are_not_allowed_store_nothing(handle, make):
    target = make(handle)
    refused(handle, es.CorrectionNotAllowedError, lambda: correct(handle, target))


def test_correction_lookups(handle):
    refused(handle, es.EvidenceNotFoundError, lambda: correct(handle, 99))
    other_job = imp(handle, FOOTAGE_NO_DRONE, job=2).evidence_id
    refused(handle, es.EvidenceNotFoundError, lambda: correct(handle, other_job, job=1))
    refused(handle, ledger.JobNotFoundError, lambda: correct(handle, 1, job=9))


@pytest.mark.parametrize(("field", "value"), [("drone", -1), ("drone", True), ("drone", "3"), ("drone", 2 ** 63),
                                              ("reason", ""), ("reason", "   "), ("reason", None)])
def test_correction_inputs(handle, field, value):
    target = imp(handle, FOOTAGE_NO_DRONE).evidence_id
    kwargs = {"drone": 3, "reason": "r", field: value}
    refused(handle, ContractError, lambda: correct(handle, target, **kwargs))


# --- E2. Footage sources (P3, 2026-12-14): rejection keeps the bytes; duplicates and corrections unchanged ---------


def footage(source: str = "video_file", omit: tuple[str, ...] = (), **extra) -> bytes:
    record = {"type": "footage", "drone_id": 3, "time_utc": "2026-12-12T10:00:00.000Z", "file": "clip.jpg",
              "source": source, **extra}
    return json.dumps({k: v for k, v in record.items() if k not in omit}).encode("utf-8")


@pytest.mark.parametrize("source", ["video_file", "photo_file"])
@pytest.mark.parametrize("field", ["drone_id", "time_utc", "file"])
def test_missing_required_footage_fields_are_rejected_with_the_bytes_kept(handle, source, field):
    """C omits an unknown or unreliable drone_id or time_utc; the record is stored rejected, never valid."""
    raw = footage(source, omit=(field,))
    result = imp(handle, raw)
    assert (result.status, result.usable, result.reason) == ("rejected", False, f"{field} missing")
    row = get(handle, result.evidence_id)
    assert row.raw_record == raw and row.raw_sha256 == ec.raw_sha256(raw) and row.content_hash is None


def test_a_photo_with_a_duration_is_rejected_with_the_bytes_kept(handle):
    raw = footage("photo_file", duration_s=2.5)
    result = imp(handle, raw)
    assert (result.status, result.reason) == ("rejected", "duration_s is not allowed for source 'photo_file'")
    assert get(handle, result.evidence_id).raw_record == raw


def test_photo_and_video_footage_import_as_valid_and_duplicate_correctly(handle):
    video = imp(handle, footage("video_file", duration_s=12.5))
    photo = imp(handle, footage("photo_file"))
    assert (video.status, photo.status) == ("valid", "valid")  # different sources: different evidence (P9)
    again = imp(handle, footage("photo_file"))
    assert (again.status, again.duplicate_of, again.usable) == ("duplicate", photo.evidence_id, False)
    stored = get(handle, video.evidence_id)
    assert stored.duration_s == Decimal("12.5") and get(handle, photo.evidence_id).duration_s is None


def test_a_photo_missing_its_drone_can_be_corrected(handle):
    rejected = imp(handle, footage("photo_file", omit=("drone_id",), camera_time_raw="2026:12:12 15:30:00"))
    result = es.correct_rejected_evidence(handle, job_id=1, rejected_evidence_id=rejected.evidence_id, drone_id=4,
                                          reason="Operator: drone 4", now_utc="2026-12-12T11:15:00.000Z")
    row = get(handle, result.evidence_id)
    assert (result.status, row.source, row.drone_id, row.camera_time_raw) == ("valid", "photo_file", 4,
                                                                             "2026:12:12 15:30:00")
    assert row.imported_utc == "2026-12-12T11:15:00.000Z"  # the correction time is recorded (Stage 5)


@pytest.mark.parametrize("raw", [
    footage("video_file", omit=("time_utc",)),
    footage("photo_file", omit=("drone_id", "time_utc")),
    footage("photo_file", omit=("drone_id",), duration_s=1.0),
], ids=["missing_time", "missing_drone_and_time", "photo_with_duration_missing_drone"])
def test_only_a_missing_drone_can_be_corrected(handle, raw):
    """A missing capture time is not correctable in Stage 5 (it overlaps the deferred P10(c))."""
    target = imp(handle, raw).evidence_id
    refused(handle, es.CorrectionNotAllowedError, lambda: correct(handle, target))
    assert get(handle, target).validation_status == "rejected"


# --- F. Only valid evidence can be linked or assigned ---------------------------------------------------------------


@pytest.fixture
def linkable(handle):
    conn = handle.connection
    mission = add_mission(conn, 3)
    window = insert_window(conn, drone_id=3)
    raw_event(conn, kind="window_linked", drone_id=3, mission_id=mission, window_id=window)
    original = imp(handle, FOOTAGE_WITH_DRONE[:-1] + b',"camera_time_raw":"x"}')
    rejected = imp(handle, FOOTAGE_NO_DRONE)
    duplicate_correction = correct(handle, rejected.evidence_id)
    plain_duplicate = imp(handle, FOOTAGE_WITH_DRONE)
    other_rejected = imp(handle, FOOTAGE_NO_DRONE.replace(b"clip.mp4", b"other.mp4"))
    valid_correction = correct(handle, other_rejected.evidence_id)
    return {"mission": mission, "window": window, "original": original.evidence_id,
            "duplicate_correction": duplicate_correction.evidence_id, "plain_duplicate": plain_duplicate.evidence_id,
            "rejected": rejected.evidence_id, "valid_correction": valid_correction.evidence_id}


def _link(handle, ids, evidence):
    return raw_event(handle.connection, kind="evidence_linked", drone_id=3, evidence_id=evidence,
                     mission_id=ids["mission"], window_id=ids["window"], link_outcome="matched")


def _assign(handle, ids, evidence):
    return raw_event(handle.connection, kind="evidence_assigned_by_operator", drone_id=3, evidence_id=evidence,
                     mission_id=ids["mission"], link_outcome="operator_assigned")


@pytest.mark.parametrize("which", ["duplicate_correction", "plain_duplicate", "rejected"])
@pytest.mark.parametrize("action", [_link, _assign], ids=["automatic_link", "operator_assignment"])
def test_non_valid_evidence_cannot_be_linked_or_assigned(handle, linkable, which, action):
    with pytest.raises(sqlite3.IntegrityError) as caught:
        action(handle, linkable, linkable[which])
    assert "EVIDENCE_NOT_VALID" in str(caught.value) or (which == "rejected" and "DRONE_MISMATCH" in str(caught.value))


@pytest.mark.parametrize("which", ["original", "valid_correction"])
def test_valid_evidence_including_a_valid_correction_can_be_linked(handle, linkable, which):
    _link(handle, linkable, linkable[which])
    assert get(handle, linkable[which]).usable


# --- G. Inputs, read-only, rollback, locking ---------------------------------------------------------------------------


@pytest.mark.parametrize(("kwargs", "error"), [
    ({"job_id": 0}, ContractError), ({"job_id": True}, ContractError), ({"job_id": 9}, ledger.JobNotFoundError),
    ({"raw_bytes": bytearray(POSITION)}, ContractError), ({"raw_bytes": POSITION.decode()}, ContractError),
    ({"now_utc": "2026-12-12T10:00:00Z"}, ContractError), ({"now_utc": None}, ContractError),
])
def test_import_inputs(handle, kwargs, error):
    args = {"job_id": 1, "raw_bytes": POSITION, "now_utc": T1, **kwargs}
    refused(handle, error, lambda: es.import_evidence(handle, **args))


def test_get_evidence_lookups(handle):
    with pytest.raises(es.EvidenceNotFoundError):
        get(handle, 5)
    with pytest.raises(ledger.JobNotFoundError):
        get(handle, 1, job=9)
    with pytest.raises(ContractError):
        es.get_evidence(handle, job_id=1, evidence_id="1")


def test_a_damaged_raw_record_is_detected_on_read(handle, tmp_path):
    result = imp(handle, POSITION)
    path = handle.path
    handle.close()
    with triggers_removed(path) as raw:
        raw.execute("UPDATE evidence SET raw_record = ? WHERE evidence_id = ?", (b"tampered", result.evidence_id))
    reopened = store.open_database(path, busy_timeout_ms=B)
    try:
        with pytest.raises(StorageError, match="damaged"):
            get(reopened, result.evidence_id)
    finally:
        reopened.close()


def test_read_only_handles_refuse_writes_but_allow_reads(tmp_path):
    path = new_job_db(tmp_path / "ro.db")
    writable = store.open_database(path, busy_timeout_ms=B)
    stored = imp(writable, POSITION).evidence_id
    rejected = imp(writable, FOOTAGE_NO_DRONE).evidence_id
    writable.close()
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE INDEX test_extra ON jobs (route_id)")  # SCHEMA_ALTERED: opens read-only
    conn.commit()
    conn.close()
    read_only = store.open_database(path, busy_timeout_ms=B)
    try:
        assert not read_only.writable
        for call in (lambda: imp(read_only, POSITION),
                     lambda: es.import_evidence_object(read_only, job_id=1, record={}, now_utc=T1),
                     lambda: correct(read_only, rejected)):
            with pytest.raises(ledger.DatabaseReadOnlyError):
                call()
        assert get(read_only, stored).usable
    finally:
        read_only.close()


def test_a_failed_read_back_saves_nothing(handle, monkeypatch):
    def broken(*args):
        raise StorageError("simulated read-back mismatch")
    monkeypatch.setattr(es, "_check_row", broken)
    refused(handle, StorageError, lambda: imp(handle, POSITION))


def test_a_real_that_does_not_read_back_as_the_hashed_decimal_rolls_back(handle, monkeypatch):
    """The read-back guarantee: if the stored float ever differed, the write would be refused."""
    monkeypatch.setattr(es.contract, "real_value", lambda number: float(number) + 1e-9)
    error = refused(handle, StorageError, lambda: imp(handle, POSITION))
    assert "does not give the hashed decimal" in str(error)


def test_a_locked_database_gives_a_translated_error_and_saves_nothing(tmp_path):
    path = new_job_db(tmp_path / "locked.db")
    writer_handle = store.open_database(path, busy_timeout_ms=50)
    other = sqlite3.connect(str(path), isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageError) as caught:
            imp(writer_handle, POSITION)
        assert "locked" in str(caught.value) and not isinstance(caught.value, DatabaseRuleError)
        other.execute("ROLLBACK")
        assert count(writer_handle) == 0
        assert imp(writer_handle, POSITION).status == "valid"
    finally:
        other.close()
        writer_handle.close()


# --- H. Code guards ------------------------------------------------------------------------------------------------------

BRAIN_DIR = Path(es.__file__).parent


def _strings(path: Path) -> list[str]:
    """String constants in code, excluding docstrings."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body
                  and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings]


def test_evidence_modules_write_only_the_evidence_table():
    write = re.compile(r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+(\w+)", re.I)
    for name in ("evidence_contract.py", "evidence_store.py"):
        targets = {m.group(2).lower() for s in _strings(BRAIN_DIR / name) for m in write.finditer(s)}
        assert targets <= {"evidence"}, (name, targets)


def test_only_evidence_store_inserts_evidence():
    insert = re.compile(r"INSERT\s+INTO\s+evidence\b", re.I)
    writers = sorted({p.name for p in BRAIN_DIR.glob("*.py") for s in _strings(p) if insert.search(s)})
    assert writers == ["evidence_store.py"]


def test_evidence_modules_write_no_events_and_touch_no_stage_6_tables():
    for name in ("evidence_contract.py", "evidence_store.py"):
        text = " ".join(_strings(BRAIN_DIR / name))
        assert not re.search(r"\b(events|ledger_state|missions|mission_windows)\b", text), name
