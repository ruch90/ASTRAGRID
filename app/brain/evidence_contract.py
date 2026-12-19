"""The evidence record contract (F8c stage 5): validation, canonical form and content hash.

Sources: handbook evidence contract (nine fields), rev 3 issue 8 (types,
sources, required fields: the P3 default), rev 3 issue 4 (duplicate
definition and canonical hash: the P9 default), P12 (time format, agreed),
Rev6 change 3 (a missing drone_id is a rejection, reason "drone_id missing")
and the Stage 5 decisions approved by B on 2026-12-14.

P3 and P9 confirmed by A and C on 2026-12-14: EVIDENCE_RULES and
SOURCE_PROHIBITED below, and the unchanged nine-field hash definition.
`camera_time_raw` is confirmed by C as the name of the raw camera time
(P10(d)). P10(c), the clock-correction record, remains deferred.

Numbers. Decimal values are read as exact Decimals, never as floats.
A value is accepted into a REAL field only if the float SQLite will store
writes back out as exactly the same canonical decimal (`storable_decimal`).
The hash is computed from that canonical decimal, so the hashed value and
the stored value always agree, and nothing is rounded silently.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Optional

from app.brain.errors import ContractError
from app.brain.ledger import check_utc_time

RECORD = "evidence record"

CONTRACT_FIELDS = ("type", "drone_id", "time_utc", "lat", "lon", "waypoint", "file", "duration_s", "source")
CAMERA_TIME_FIELD = "camera_time_raw"  # provisional name, C to confirm (P10); never hashed
ALL_FIELDS = CONTRACT_FIELDS + (CAMERA_TIME_FIELD,)

MAX_SQLITE_INTEGER = 2 ** 63 - 1
_EXPONENT_LIMIT = 400  # beyond this a decimal cannot survive a float round trip, so it is refused early


@dataclass(frozen=True)
class EvidenceRule:
    sources: tuple[str, ...]
    required: tuple[str, ...]


# P3 as confirmed by A and C on 2026-12-14. Every type also requires type and source.
EVIDENCE_RULES: Mapping[str, EvidenceRule] = {
    "waypoint_reached": EvidenceRule(("live", "flight_log"), ("drone_id", "time_utc", "waypoint")),
    "position": EvidenceRule(("live", "flight_log"), ("drone_id", "time_utc", "lat", "lon")),
    "footage": EvidenceRule(("video_file", "photo_file"), ("drone_id", "time_utc", "file")),
}
# Fields a source must not carry (P3, 2026-12-14): a photo has no duration.
SOURCE_PROHIBITED: Mapping[str, tuple[str, ...]] = {"photo_file": ("duration_s",)}
EVIDENCE_SOURCES = tuple(sorted({s for rule in EVIDENCE_RULES.values() for s in rule.sources}))
CAMERA_TIME_TYPES = ("footage",)


class EvidenceRecordInvalid(ContractError):
    """The record fails the evidence contract. `problems` lists every problem found, in a fixed order."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = tuple(problems)
        super().__init__(RECORD, None, "; ".join(problems))


@dataclass(frozen=True)
class EvidenceRecord:
    """A validated evidence record. Decimal fields hold their canonical exact value."""

    type: str
    drone_id: int
    time_utc: str
    lat: Optional[Decimal]
    lon: Optional[Decimal]
    waypoint: Optional[int]
    file: Optional[str]
    duration_s: Optional[Decimal]
    source: str
    camera_time_raw: Optional[str] = None

    def canonical_json(self) -> str:
        return canonical_json(self)

    def content_hash(self) -> str:
        return content_hash(self)


# --- Decoding bytes ---------------------------------------------------------------------------


def decode_record(raw: bytes) -> dict:
    """Strict UTF-8 JSON object. Duplicate keys, NaN and Infinity are refused; decimals stay exact."""
    if not isinstance(raw, bytes):
        raise ContractError(RECORD, None, f"raw record must be bytes, got {type(raw).__name__}.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise EvidenceRecordInvalid([f"not valid UTF-8 ({error.reason} at byte {error.start})"]) from None
    try:
        value = json.loads(text, parse_float=Decimal, parse_int=int,
                           parse_constant=_refuse_constant, object_pairs_hook=_no_duplicate_keys)
    except EvidenceRecordInvalid:
        raise
    except (ValueError, RecursionError) as error:
        raise EvidenceRecordInvalid([f"not valid JSON ({error})"]) from None
    if not isinstance(value, dict):
        raise EvidenceRecordInvalid([f"must be a JSON object, got {type(value).__name__}"])
    return value


def _refuse_constant(name: str):
    raise EvidenceRecordInvalid([f"{name} is not a number"])


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    seen: dict[str, object] = {}
    for key, value in pairs:
        if key in seen:
            raise EvidenceRecordInvalid([f"duplicate key {key!r}"])
        seen[key] = value
    return seen


# --- Validation -----------------------------------------------------------------------------------


def parse_evidence_record(record: Mapping[str, object]) -> EvidenceRecord:
    """Check one decoded record against the contract. Raises EvidenceRecordInvalid with every problem."""
    if not isinstance(record, Mapping):
        raise EvidenceRecordInvalid([f"must be a JSON object, got {type(record).__name__}"])
    problems: list[str] = []
    unknown = sorted(str(key) for key in record if key not in ALL_FIELDS)
    if unknown:
        problems.append(f"unknown field(s) {', '.join(unknown)}")

    values: dict[str, object] = {}
    for name in ALL_FIELDS:
        raw = record.get(name)
        if raw is None:
            values[name] = None
            continue
        try:
            values[name] = _FIELD_CHECKS[name](raw, name)
        except ContractError as error:
            problems.append(f"{name} {error.problem}")
            values[name] = _BAD

    kind, source = values["type"], values["source"]
    rule = EVIDENCE_RULES.get(kind) if isinstance(kind, str) else None
    if values["type"] is None:
        problems.append("type missing")
    if values["source"] is None:
        problems.append("source missing")
    if rule is not None:
        if isinstance(source, str) and source not in rule.sources:
            problems.append(f"source {source!r} is not allowed for type {kind!r} (allowed: {', '.join(rule.sources)})")
        for name in rule.required:
            if values[name] is None:
                problems.append(f"{name} missing")
        if isinstance(source, str) and source in rule.sources:
            for name in SOURCE_PROHIBITED.get(source, ()):
                if values[name] is not None:
                    problems.append(f"{name} is not allowed for source {source!r}")
    if (values["lat"] is None) != (values["lon"] is None):
        problems.append("lat and lon must both be given or both be absent")
    if values[CAMERA_TIME_FIELD] is not None and kind not in CAMERA_TIME_TYPES and rule is not None:
        problems.append(f"{CAMERA_TIME_FIELD} is only allowed for type {', '.join(CAMERA_TIME_TYPES)}")
    if problems:
        raise EvidenceRecordInvalid(problems)
    return EvidenceRecord(**{name: values[name] for name in ALL_FIELDS})


_BAD = object()  # placeholder for a field that already failed its own check


def _type(value: object, name: str) -> str:
    text = _string(value, name)
    if text not in EVIDENCE_RULES:
        raise ContractError(RECORD, name, f"{text!r} is not a known type (known: {', '.join(EVIDENCE_RULES)})")
    return text


def _source(value: object, name: str) -> str:
    text = _string(value, name)
    if text not in EVIDENCE_SOURCES:
        raise ContractError(RECORD, name, f"{text!r} is not a known source (known: {', '.join(EVIDENCE_SOURCES)})")
    return text


def _string(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise ContractError(RECORD, name, f"must be text, got {type(value).__name__}")
    if not value.strip():
        raise ContractError(RECORD, name, "must not be blank")
    return value  # exact, never trimmed or normalised


def _integer(value: object, name: str) -> int:
    """F8b rule: a whole number, not True/False, not 1.0. Also within SQLite's integer range."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError(RECORD, name, f"must be a whole number, got {_shown(value)}")
    if not 0 <= value <= MAX_SQLITE_INTEGER:
        raise ContractError(RECORD, name, f"must be between 0 and {MAX_SQLITE_INTEGER}, got {value}")
    return value


def _time(value: object, name: str) -> str:
    try:
        return check_utc_time(value, record=RECORD, field=name)
    except ContractError as error:
        raise ContractError(RECORD, name, error.problem) from None


def _ranged(low: int | None, high: int | None):
    def check(value: object, name: str) -> Decimal:
        number = storable_decimal(value, name)
        if (low is not None and number < low) or (high is not None and number > high):
            limits = f"{low} to {high}" if high is not None else f"{low} or more"
            raise ContractError(RECORD, name, f"must be {limits}, got {canonical_decimal(number)}")
        return number
    return check


_FIELD_CHECKS = {
    "type": _type, "source": _source, "drone_id": _integer, "waypoint": _integer, "time_utc": _time,
    "lat": _ranged(-90, 90), "lon": _ranged(-180, 180), "duration_s": _ranged(0, None),
    "file": _string, CAMERA_TIME_FIELD: _string,
}


def _shown(value: object) -> str:
    if isinstance(value, Decimal):
        return f"the decimal {value}"
    return f"{type(value).__name__} {value!r}"


# --- Exact decimals and the REAL round trip ------------------------------------------------------------


def storable_decimal(value: object, name: str = "value") -> Decimal:
    """A decimal that SQLite REAL storage reproduces exactly, in canonical form.

    Accepted: an int (not bool), an exact Decimal, or a float (via its
    shortest round-trip text). The value must be finite, and the float
    SQLite stores, written back as its shortest decimal, must equal the
    canonical value. Otherwise it is refused, never rounded.
    """
    if isinstance(value, bool) or not isinstance(value, (int, Decimal, float)):
        raise ContractError(RECORD, name, f"must be a number, got {_shown(value)}")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ContractError(RECORD, name, f"must be a finite number, got {value!r}")
        value = Decimal(repr(value))
    number = Decimal(value)
    if not number.is_finite():
        raise ContractError(RECORD, name, f"must be a finite number, got {value!r}")
    if number != 0 and not -_EXPONENT_LIMIT <= number.adjusted() <= _EXPONENT_LIMIT:
        raise ContractError(RECORD, name, "cannot be stored exactly as a REAL (out of range)")
    canonical = canonical_decimal(number)
    stored = float(number)  # correctly rounded
    if not math.isfinite(stored) or canonical_decimal(Decimal(repr(stored))) != canonical:
        raise ContractError(
            RECORD, name, f"{canonical} cannot be stored exactly as a REAL; it would be read back "
                          f"as {canonical_decimal(Decimal(repr(stored))) if math.isfinite(stored) else repr(stored)}"
        )
    return Decimal(canonical)


def real_value(number: Decimal) -> float:
    """The float to store for a storable decimal (zero is stored as +0.0)."""
    stored = float(number)
    return 0.0 if stored == 0 else stored


def canonical_decimal(number: Decimal) -> str:
    """Exact canonical text: no exponent, no trailing zeros, no '+', zero as '0'. No context rounding."""
    if not number.is_finite():
        raise ValueError(f"not a finite number: {number!r}")
    sign, digits, exponent = number.as_tuple()
    digits = list(digits)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    if digits == [0]:
        return "0"
    coefficient = "".join(map(str, digits))
    if exponent >= 0:
        text = coefficient + "0" * exponent
    else:
        point = len(coefficient) + exponent
        text = (coefficient[:point] + "." + coefficient[point:]) if point > 0 else "0." + "0" * -point + coefficient
    return ("-" if sign else "") + text


def stored_real_canonical(stored: float) -> str:
    """The canonical decimal of a float read back from SQLite."""
    return canonical_decimal(Decimal(repr(stored)))


# --- Canonical JSON and the content hash (P9 default) -------------------------------------------------------


def canonical_json(record: EvidenceRecord) -> str:
    """The nine contract fields, keys sorted, no spaces; missing fields as null. camera_time_raw is excluded."""
    parts = []
    for name in sorted(CONTRACT_FIELDS):
        value = getattr(record, name)
        if value is None:
            text = "null"
        elif isinstance(value, Decimal):
            text = canonical_decimal(value)
        elif isinstance(value, int):
            text = str(value)
        else:
            text = json.dumps(value, ensure_ascii=False)
        parts.append(f"{json.dumps(name)}:{text}")
    return "{" + ",".join(parts) + "}"


def content_hash(record: EvidenceRecord) -> str:
    return hashlib.sha256(canonical_json(record).encode("utf-8")).hexdigest()


def serialize_object(record: object) -> bytes:
    """P19 (provisional): B's own serialisation of a live record object, stored as brain_serialized.

    Only JSON values are accepted; floats are written as their shortest
    round-trip text and parsed back as exact decimals like any import.
    """
    if not isinstance(record, Mapping):
        raise ContractError(RECORD, None, f"must be a mapping, got {type(record).__name__}.")
    try:
        text = json.dumps(dict(record), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        return text.encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as error:
        raise ContractError(RECORD, None, f"cannot be serialised as JSON ({error}); nothing was stored.") from None


def raw_sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


__all__ = [
    "ALL_FIELDS", "CAMERA_TIME_FIELD", "CONTRACT_FIELDS", "EVIDENCE_RULES", "EVIDENCE_SOURCES", "SOURCE_PROHIBITED",
    "EvidenceRecord",
    "EvidenceRecordInvalid", "EvidenceRule", "canonical_decimal", "canonical_json", "content_hash",
    "decode_record", "parse_evidence_record", "raw_sha256", "real_value", "serialize_object",
    "storable_decimal", "stored_real_canonical",
]