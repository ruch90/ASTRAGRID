"""Evidence intake, duplicates, corrections and reading (F8c stage 5).

Sources: rev 3 issue 4 (every arrival is stored; valid / duplicate /
rejected), Rev6 change 3 (correction of a record that arrived without a
drone_id), Stage 1c database rules (V1-V3, one valid row per hash, one
correction per rejected row, e9_11_valid) and the Stage 5 decisions approved
by B on 2026-12-14 (E1-E5 and the five follow-up decisions).

What this module writes: evidence rows only. It writes no events, never
touches ledger_state, missions or windows, and links nothing (stage 6).

Every write is one transaction that ends with a read-back of the new row.
The read-back includes the REAL round trip: each stored decimal, read back
from SQLite, must give exactly the canonical decimal that was hashed.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Optional

from app.brain import evidence_contract as contract
from app.brain.errors import BrainError, ContractError
from app.brain.evidence_contract import EvidenceRecord, EvidenceRecordInvalid
from app.brain.ledger import _require_job, _require_writable, _text, _whole_number, check_utc_time
from app.brain.store import StoreHandle, transaction
from app.brain.storage_errors import StorageError

LABEL = "evidence request"
VALID, DUPLICATE, REJECTED = "valid", "duplicate", "rejected"
RECEIVED_BYTES, BRAIN_SERIALIZED, CORRECTED = "received_bytes", "brain_serialized", "corrected_from_rejected"
DRONE_MISSING = "drone_id missing"  # Rev6 change 3 wording

_COLUMNS = ("evidence_id", "job_id", "type", "drone_id", "time_utc", "lat", "lon", "waypoint", "file", "duration_s",
            "source", "imported_utc", "validation_status", "validation_notes", "content_hash", "duplicate_of",
            "corrects_evidence_id", "raw_record", "raw_form", "raw_sha256")
_REALS = ("lat", "lon", "duration_s")


class EvidenceNotFoundError(BrainError, LookupError):
    """The job has no evidence row with this evidence_id."""


class CorrectionNotAllowedError(BrainError):
    """The row cannot be corrected under Rev6 change 3. Nothing was stored."""


@dataclass(frozen=True)
class ImportResult:
    """The row written for one arrival. Only a valid row may ever be matched or assigned."""

    evidence_id: int
    status: str
    duplicate_of: Optional[int]
    content_hash: Optional[str]
    reason: Optional[str]

    @property
    def usable(self) -> bool:
        return self.status == VALID


@dataclass(frozen=True)
class StoredEvidence:
    """One evidence row as stored. Decimal fields are the exact canonical values read back."""

    evidence_id: int
    job_id: int
    type: Optional[str]
    drone_id: Optional[int]
    time_utc: Optional[str]
    lat: Optional[Decimal]
    lon: Optional[Decimal]
    waypoint: Optional[int]
    file: Optional[str]
    duration_s: Optional[Decimal]
    source: Optional[str]
    camera_time_raw: Optional[str]
    imported_utc: str
    validation_status: str
    validation_notes: Optional[str]
    content_hash: Optional[str]
    duplicate_of: Optional[int]
    corrects_evidence_id: Optional[int]
    raw_record: bytes
    raw_form: str
    raw_sha256: str

    @property
    def usable(self) -> bool:
        return self.validation_status == VALID


# --- Public functions -----------------------------------------------------------------------------


def import_evidence(handle: StoreHandle, *, job_id: object, raw_bytes: object, now_utc: object) -> ImportResult:
    """Store one record exactly as received. It becomes valid, duplicate or rejected; nothing is discarded."""
    _require_writable(handle, "import evidence")
    job = _whole_number(job_id, "job_id", LABEL)
    if not isinstance(raw_bytes, bytes):
        raise ContractError(LABEL, "raw_bytes", f"must be bytes, got {type(raw_bytes).__name__}.")
    now = check_utc_time(now_utc, record=LABEL, field="now_utc")
    return _intake(handle, job, raw_bytes, RECEIVED_BYTES, now)


def import_evidence_object(handle: StoreHandle, *, job_id: object, record: object, now_utc: object) -> ImportResult:
    """P19 (provisional): a live record object. B serialises it and stores those bytes as brain_serialized.
    An object that cannot be written as JSON raises ContractError and nothing is stored."""
    _require_writable(handle, "import evidence")
    job = _whole_number(job_id, "job_id", LABEL)
    now = check_utc_time(now_utc, record=LABEL, field="now_utc")
    raw = contract.serialize_object(record)
    return _intake(handle, job, raw, BRAIN_SERIALIZED, now)


def correct_rejected_evidence(handle: StoreHandle, *, job_id: object, rejected_evidence_id: object,
                              drone_id: object, reason: object, now_utc: object) -> ImportResult:
    """Rev6 change 3: the operator names the drone for a record rejected only because drone_id was missing.

    The new row keeps the rejected row's bytes unchanged (raw_form
    corrected_from_rejected) and the operator's reason word for word. It is
    valid, or a duplicate of an existing valid row; only a valid row is usable.
    """
    _require_writable(handle, "correct evidence")
    job = _whole_number(job_id, "job_id", LABEL)
    target = _whole_number(rejected_evidence_id, "rejected_evidence_id", LABEL)
    if isinstance(drone_id, bool) or not isinstance(drone_id, int) or not 0 <= drone_id <= contract.MAX_SQLITE_INTEGER:
        raise ContractError(LABEL, "drone_id", f"must be a whole number of 0 or more, got {drone_id!r}.")
    note = _text(reason, "reason", LABEL)  # required, stored word for word
    now = check_utc_time(now_utc, record=LABEL, field="now_utc")

    with transaction(handle.connection) as connection:
        _require_job(connection, job)
        row = connection.execute(
            "SELECT validation_status, raw_record FROM evidence WHERE job_id = ? AND evidence_id = ?", (job, target)
        ).fetchone()
        if row is None:
            raise EvidenceNotFoundError(f"Job {job} has no evidence {target}.")
        status, raw = row
        if status != REJECTED:
            raise CorrectionNotAllowedError(f"Evidence {target} is {status}; only rejected evidence can be corrected.")
        if connection.execute("SELECT 1 FROM evidence WHERE job_id = ? AND corrects_evidence_id = ?",
                              (job, target)).fetchone():
            raise CorrectionNotAllowedError(f"Evidence {target} has already been corrected once.")
        try:
            decoded = contract.decode_record(raw)
        except EvidenceRecordInvalid as error:
            raise CorrectionNotAllowedError(
                f"Evidence {target} cannot be corrected: its bytes are not a readable record ({error.problem})."
            ) from None
        if decoded.get("drone_id") is not None:
            raise CorrectionNotAllowedError(
                f"Evidence {target} already carries a drone_id; only a missing drone_id can be corrected."
            )
        try:
            record = contract.parse_evidence_record({**decoded, "drone_id": drone_id})
        except EvidenceRecordInvalid as error:
            raise CorrectionNotAllowedError(
                f"Evidence {target} has other problems besides the missing drone_id: {error.problem}."
            ) from None
        return _insert_checked(connection, job, record, raw, CORRECTED, now, corrects=target, notes=note)


def get_evidence(handle: StoreHandle, *, job_id: object, evidence_id: object) -> StoredEvidence:
    """Read one evidence row (works on a read-only handle). The raw bytes' SHA-256 is re-checked."""
    job = _whole_number(job_id, "job_id", LABEL)
    target = _whole_number(evidence_id, "evidence_id", LABEL)
    row = handle.connection.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM evidence WHERE job_id = ? AND evidence_id = ?", (job, target)
    ).fetchone()
    if row is None:
        _require_job(handle.connection, job)
        raise EvidenceNotFoundError(f"Job {job} has no evidence {target}.")
    values = dict(zip(_COLUMNS, row))
    if contract.raw_sha256(values["raw_record"]) != values["raw_sha256"]:
        raise StorageError(f"Evidence {target}: raw_record does not match its raw_sha256; the stored copy is damaged.")
    for name in _REALS:
        if values[name] is not None:
            values[name] = Decimal(contract.stored_real_canonical(values[name]))
    values["camera_time_raw"] = _camera_time(values)
    return StoredEvidence(**values)


def get_evidence_for_job(handle: StoreHandle, *, job_id: object) -> tuple[StoredEvidence, ...]:
    """Read every evidence arrival for one job in ID order; works on read-only handles.

    Each row is passed through get_evidence(), including its raw-byte hash and
    canonical-decimal integrity checks. Rejected and duplicate arrivals remain
    visible with their original status.
    """
    job = _whole_number(job_id, "job_id", LABEL)
    _require_job(handle.connection, job)
    evidence_ids = tuple(row[0] for row in handle.connection.execute(
        "SELECT evidence_id FROM evidence WHERE job_id = ? ORDER BY evidence_id", (job,)
    ).fetchall())
    return tuple(get_evidence(handle, job_id=job, evidence_id=evidence_id)
                 for evidence_id in evidence_ids)


# --- Writing ----------------------------------------------------------------------------------------------


def _intake(handle: StoreHandle, job: int, raw: bytes, raw_form: str, now: str) -> ImportResult:
    try:
        record: Optional[EvidenceRecord] = contract.parse_evidence_record(contract.decode_record(raw))
        reason = None
    except EvidenceRecordInvalid as error:
        record, reason = None, error.problem
    with transaction(handle.connection) as connection:
        _require_job(connection, job)
        if record is None:
            return _insert_rejected(connection, job, raw, raw_form, reason, now)
        return _insert_checked(connection, job, record, raw, raw_form, now, corrects=None, notes=None)


def _insert_rejected(connection: sqlite3.Connection, job: int, raw: bytes, raw_form: str, reason: str,
                     now: str) -> ImportResult:
    """E2: the raw bytes and the reason; every typed field empty, no hash."""
    values = {"job_id": job, "imported_utc": now, "validation_status": REJECTED, "validation_notes": reason,
              "raw_record": raw, "raw_form": raw_form, "raw_sha256": contract.raw_sha256(raw)}
    evidence_id = _insert(connection, values)
    _check_row(connection, job, evidence_id, values, None)
    return ImportResult(evidence_id, REJECTED, None, None, reason)


def _insert_checked(connection: sqlite3.Connection, job: int, record: EvidenceRecord, raw: bytes, raw_form: str,
                    now: str, *, corrects: Optional[int], notes: Optional[str]) -> ImportResult:
    """A record that passed the contract: valid, or a duplicate pointing directly at the valid original."""
    digest = record.content_hash()
    original = connection.execute(
        "SELECT evidence_id FROM evidence WHERE job_id = ? AND validation_status = 'valid' AND content_hash = ?",
        (job, digest),
    ).fetchone()
    status = DUPLICATE if original else VALID
    values = {
        "job_id": job, "type": record.type, "drone_id": record.drone_id, "time_utc": record.time_utc,
        "lat": _real(record.lat), "lon": _real(record.lon), "waypoint": record.waypoint, "file": record.file,
        "duration_s": _real(record.duration_s), "source": record.source, "imported_utc": now,
        "validation_status": status, "validation_notes": notes, "content_hash": digest,
        "duplicate_of": original[0] if original else None, "corrects_evidence_id": corrects,
        "raw_record": raw, "raw_form": raw_form, "raw_sha256": contract.raw_sha256(raw),
    }
    evidence_id = _insert(connection, values)
    _check_row(connection, job, evidence_id, values, record)
    return ImportResult(evidence_id, status, values["duplicate_of"], digest, None)


def _insert(connection: sqlite3.Connection, values: Mapping[str, object]) -> int:
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    return connection.execute(f"INSERT INTO evidence ({names}) VALUES ({marks})", tuple(values.values())).lastrowid


def _check_row(connection: sqlite3.Connection, job: int, evidence_id: int, written: Mapping[str, object],
               record: Optional[EvidenceRecord]) -> None:
    """Read the new row back inside the transaction. Any difference rolls the whole write back."""
    row = connection.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM evidence WHERE job_id = ? AND evidence_id = ?", (job, evidence_id)
    ).fetchone()
    if row is None:
        raise StorageError(f"Evidence {evidence_id} was not found when read back.")
    stored = dict(zip(_COLUMNS, row))
    for name in _COLUMNS:
        if name in ("evidence_id",) or name in _REALS:
            continue
        if stored[name] != written.get(name):
            raise StorageError(f"Evidence {evidence_id}: {name} read back differs from what was written.")
    for name in _REALS:
        expected = getattr(record, name) if record is not None else None
        value = stored[name]
        if (value is None) != (expected is None) or (
                expected is not None and contract.stored_real_canonical(value) != contract.canonical_decimal(expected)):
            raise StorageError(
                f"Evidence {evidence_id}: {name} read back from SQLite does not give the hashed decimal."
            )


def _real(value: Optional[Decimal]) -> Optional[float]:
    return None if value is None else contract.real_value(value)


def _camera_time(values: Mapping[str, object]) -> Optional[str]:
    """E4a: raw camera time lives inside raw_record (footage only), exactly as C sent it."""
    if values["validation_status"] == REJECTED or values["type"] not in contract.CAMERA_TIME_TYPES:
        return None
    decoded = contract.decode_record(values["raw_record"])
    return decoded.get(contract.CAMERA_TIME_FIELD)
