"""Stage 5: the evidence record contract (evidence_contract.py).

  A. Types and sources (P3 default, rev 3 issue 8)
  B. Field rules (F8b conventions, P12 time format, Rev6 change 3)
  C. Decoding bytes
  D. Exact decimals and the SQLite REAL round-trip guarantee
  E. The content hash (P9 default, rev 3 issue 4)
  F. Object serialisation (P19 provisional)
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
from decimal import Decimal
from itertools import product

import pytest

from app.brain import evidence_contract as ec
from app.brain.errors import ContractError

T = "2026-12-12T10:00:00.000Z"
BASE = {
    "waypoint_reached": {"type": "waypoint_reached", "drone_id": 3, "time_utc": T, "waypoint": 4, "source": "live"},
    "position": {"type": "position", "drone_id": 3, "time_utc": T, "lat": Decimal("19.076"),
                 "lon": Decimal("72.8777"), "source": "live"},
    "footage": {"type": "footage", "drone_id": 3, "time_utc": T, "file": "clip.mp4", "source": "video_file"},
}


def parse(record):
    return ec.parse_evidence_record(record)


def problems(record) -> tuple[str, ...]:
    with pytest.raises(ec.EvidenceRecordInvalid) as caught:
        parse(record)
    return caught.value.problems


def from_bytes(raw: bytes):
    return ec.parse_evidence_record(ec.decode_record(raw))


# --- A. Types and sources -----------------------------------------------------------------------

ALLOWED = [(kind, source) for kind, rule in ec.EVIDENCE_RULES.items() for source in rule.sources]
DISALLOWED = [(kind, source) for kind, source in product(ec.EVIDENCE_RULES, ec.EVIDENCE_SOURCES)
              if (kind, source) not in ALLOWED]


def test_the_confirmed_p3_table():
    """P3 as confirmed by A and C on 2026-12-14."""
    assert {k: (r.sources, r.required) for k, r in ec.EVIDENCE_RULES.items()} == {
        "waypoint_reached": (("live", "flight_log"), ("drone_id", "time_utc", "waypoint")),
        "position": (("live", "flight_log"), ("drone_id", "time_utc", "lat", "lon")),
        "footage": (("video_file", "photo_file"), ("drone_id", "time_utc", "file")),
    }
    assert ec.SOURCE_PROHIBITED == {"photo_file": ("duration_s",)}
    assert ec.EVIDENCE_SOURCES == ("flight_log", "live", "photo_file", "video_file")
    assert len(ALLOWED) == 6 and len(DISALLOWED) == 6


@pytest.mark.parametrize(("kind", "source"), ALLOWED)
def test_every_allowed_pair_is_accepted(kind, source):
    record = parse({**BASE[kind], "source": source})
    assert (record.type, record.source) == (kind, source)


@pytest.mark.parametrize(("kind", "source"), DISALLOWED)
def test_every_disallowed_pair_is_rejected(kind, source):
    found = problems({**BASE[kind], "source": source})
    assert any("is not allowed for type" in p for p in found)


REQUIRED = [(kind, field) for kind, rule in ec.EVIDENCE_RULES.items() for field in rule.required]


@pytest.mark.parametrize(("kind", "field"), REQUIRED)
def test_each_required_field_missing_or_null(kind, field):
    record = {k: v for k, v in BASE[kind].items() if k != field}
    expected = f"{field} missing"
    if field in ("lat", "lon"):
        assert expected in problems(record)
    else:
        assert problems(record) == (expected,)
    assert expected in problems({**record, field: None})


def test_a_missing_drone_id_gives_exactly_the_rev6_reason():
    assert problems({k: v for k, v in BASE["footage"].items() if k != "drone_id"}) == ("drone_id missing",)


@pytest.mark.parametrize(("change", "expected"), [
    ({"type": None}, "type missing"), ({"source": None}, "source missing"),
    ({"type": "photo"}, "is not a known type"), ({"source": "camera"}, "is not a known source"),
    ({"extra": 1}, "unknown field(s) extra"), ({"Type": "position"}, "unknown field(s) Type"),
])
def test_type_source_and_unknown_fields(change, expected):
    record = {k: v for k, v in {**BASE["position"], **change}.items() if v is not None or k not in change}
    assert any(expected in p for p in problems(record))


def test_optional_fields_may_be_absent_or_null():
    full = {**BASE["waypoint_reached"], "lat": Decimal("1.5"), "lon": Decimal("2.5"), "file": "log.bin",
            "duration_s": None}
    assert parse(full).file == "log.bin"  # P8 default: a flight-log reference is allowed in file


# --- A2. Footage sources and position coordinates (P3, 2026-12-14) ----------------------------------

FOOTAGE_SOURCES = ("video_file", "photo_file")


@pytest.mark.parametrize("source", FOOTAGE_SOURCES)
@pytest.mark.parametrize("field", ["drone_id", "time_utc", "file"])
def test_both_footage_sources_require_drone_time_and_file(source, field):
    record = {k: v for k, v in {**BASE["footage"], "source": source}.items() if k != field}
    assert problems(record) == (f"{field} missing",)


@pytest.mark.parametrize("source", FOOTAGE_SOURCES)
def test_both_footage_sources_are_accepted_with_their_required_fields(source):
    record = parse({**BASE["footage"], "source": source, "camera_time_raw": "2026:12:12 15:30:00"})
    assert (record.source, record.duration_s, record.camera_time_raw) == (source, None, "2026:12:12 15:30:00")


@pytest.mark.parametrize("value", [Decimal("12.5"), 0, Decimal("0.000")])
def test_duration_is_optional_for_video_file(value):
    assert parse({**BASE["footage"], "duration_s": value}).duration_s == ec.storable_decimal(value)


@pytest.mark.parametrize("value", [Decimal("12.5"), 0, Decimal("0.000")])
def test_duration_is_prohibited_for_photo_file(value):
    record = {**BASE["footage"], "source": "photo_file", "duration_s": value}
    assert problems(record) == ("duration_s is not allowed for source 'photo_file'",)


def test_a_photo_without_duration_is_accepted_whether_absent_or_null():
    parse({**BASE["footage"], "source": "photo_file"})
    parse({**BASE["footage"], "source": "photo_file", "duration_s": None})


def test_the_photo_rule_applies_only_to_footage_from_photo_file():
    """photo_file on another type is a disallowed pair; it does not also trigger the duration rule."""
    found = problems({**BASE["position"], "source": "photo_file", "duration_s": Decimal("1")})
    assert found == ("source 'photo_file' is not allowed for type 'position' (allowed: live, flight_log)",)


def test_a_photo_and_a_video_of_the_same_file_are_different_evidence():
    """P9 is unchanged: source is one of the nine hashed fields."""
    video = parse(BASE["footage"])
    photo = parse({**BASE["footage"], "source": "photo_file"})
    assert video.content_hash() != photo.content_hash()


@pytest.mark.parametrize("source", ["live", "flight_log"])
@pytest.mark.parametrize(("present", "expected"), [
    ({"lat": Decimal("19.076")}, ("lon missing", "lat and lon must both be given or both be absent")),
    ({"lon": Decimal("72.8777")}, ("lat missing", "lat and lon must both be given or both be absent")),
    ({}, ("lat missing", "lon missing")),
], ids=["lat_only", "lon_only", "neither"])
def test_every_position_record_requires_both_coordinates(source, present, expected):
    record = {**{k: v for k, v in BASE["position"].items() if k not in ("lat", "lon")}, "source": source, **present}
    assert problems(record) == expected


# --- B. Field rules -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("field", "value"), [
    ("drone_id", True), ("drone_id", Decimal("1.0")), ("drone_id", "3"), ("drone_id", -1),
    ("drone_id", 2 ** 63), ("waypoint", Decimal("4.0")), ("waypoint", -1), ("waypoint", False),
    ("lat", Decimal("90.0000000000001")), ("lat", Decimal("-90.01")), ("lon", Decimal("180.5")),
    ("lat", "19.0"), ("lat", True), ("duration_s", Decimal("-0.001")), ("file", ""), ("file", "   "),
    ("file", 5), ("type", 5), ("source", ""),
])
def test_bad_field_values(field, value):
    record = {**BASE["waypoint_reached"], "lat": Decimal("1"), "lon": Decimal("1"), "file": "f", "duration_s": 1}
    record[field] = value
    assert any(p.startswith(field) for p in problems(record))


@pytest.mark.parametrize(("field", "value"), [
    ("lat", 90), ("lat", Decimal("-90")), ("lon", Decimal("180.0")), ("lon", -180), ("duration_s", 0),
    ("drone_id", 0), ("drone_id", 2 ** 63 - 1), ("waypoint", 0),
])
def test_boundary_values_are_accepted(field, value):
    record = {**BASE["waypoint_reached"], "lat": Decimal("1"), "lon": Decimal("1"), field: value}
    parse(record)


def test_lat_and_lon_come_together():
    assert "lat and lon must both be given or both be absent" in problems({**BASE["waypoint_reached"], "lat": 1})


@pytest.mark.parametrize("value", ["2026-12-12T10:00:30Z", "2026-12-12T10:00:30.000+05:30", "2026-12-12 10:00:30.000Z",
                                   "2026-02-30T10:00:00.000Z", "2026-12-12T10:00:00.0000Z", 5])
def test_time_must_be_p12(value):
    """Decision 5: '...30Z' without milliseconds is rejected under the agreed P12 format."""
    assert any(p.startswith("time_utc") for p in problems({**BASE["footage"], "time_utc": value}))


def test_strings_are_kept_exactly():
    record = parse({**BASE["footage"], "file": " clips/Á b.MP4 "})
    assert record.file == " clips/Á b.MP4 "


def test_camera_time_raw_only_for_footage_and_never_blank():
    assert parse({**BASE["footage"], "camera_time_raw": "2026:12:12 15:30:00"}).camera_time_raw == "2026:12:12 15:30:00"
    assert any("only allowed for type footage" in p
               for p in problems({**BASE["position"], "camera_time_raw": "x"}))
    assert any(p.startswith("camera_time_raw") for p in problems({**BASE["footage"], "camera_time_raw": " "}))


def test_every_problem_is_listed():
    found = problems({"type": "position", "source": "video_file", "drone_id": 1.5, "lat": Decimal("95")})
    assert len(found) >= 5


# --- C. Decoding bytes ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [
    (b"\xff\xfe", "not valid UTF-8"), (b"\xef\xbb\xbf{}", "not valid JSON"), (b"{", "not valid JSON"),
    (b'{"type": "position", "type": "footage"}', "duplicate key 'type'"), (b'{"lat": NaN}', "NaN is not a number"),
    (b'{"lat": Infinity}', "Infinity is not a number"), (b'{"lat": -Infinity}', "-Infinity is not a number"),
    (b"[1, 2]", "must be a JSON object"), (b'"text"', "must be a JSON object"), (b"[" * 100000, "not valid JSON"),
    (b'{"drone_id": ' + b"9" * 5000 + b"}", "not valid JSON"),
], ids=["invalid_utf8", "utf8_bom", "truncated_json", "duplicate_key", "nan", "infinity", "minus_infinity",
        "array", "string", "deep_nesting", "huge_integer"])
def test_bad_bytes_are_rejected(raw, expected):
    with pytest.raises(ec.EvidenceRecordInvalid) as caught:
        ec.decode_record(raw)
    assert expected in caught.value.problem


@pytest.mark.parametrize("raw", [bytearray(b"{}"), "{}", None])
def test_decode_needs_bytes(raw):
    with pytest.raises(ContractError):
        ec.decode_record(raw)


def test_decimals_are_read_exactly_not_as_floats():
    decoded = ec.decode_record(b'{"lat": 19.0760, "drone_id": 3}')
    assert decoded["lat"] == Decimal("19.0760") and isinstance(decoded["lat"], Decimal)
    assert isinstance(decoded["drone_id"], int)


# --- D. Exact decimals and the REAL round-trip guarantee -----------------------------------------------------


@pytest.mark.parametrize(("text", "canonical"), [
    ("19.0760", "19.076"), ("19.076", "19.076"), ("1.9076E1", "19.076"), ("1907.6e-2", "19.076"),
    ("-0.0", "0"), ("0.000", "0"), ("0E+5", "0"), ("100", "100"), ("1E2", "100"), ("1E-7", "0.0000001"),
    ("-12.50", "-12.5"), ("72.8777", "72.8777"),
    ("123456789012345678901234567890.5", "123456789012345678901234567890.5"),  # no 28-digit context rounding
])
def test_canonical_decimal(text, canonical):
    assert ec.canonical_decimal(Decimal(text)) == canonical


@pytest.mark.parametrize("value", [Decimal("19.0760"), Decimal("0.1"), Decimal("-0.0"), 40, Decimal("1E-7"),
                                   Decimal("123456789012345"), Decimal("0.123456789012345"), 0.1, -0.0,
                                   Decimal("1E-320")])  # a subnormal that round-trips exactly
def test_storable_values(value):
    number = ec.storable_decimal(value)
    assert ec.stored_real_canonical(ec.real_value(number)) == ec.canonical_decimal(number)


@pytest.mark.parametrize("value", [
    Decimal("19.07600000000000001"), Decimal("0.10000000000000001"), Decimal("90.0000000000000001"),
    Decimal("12345678901234567890"), Decimal("1E400"), Decimal("1E-400"), Decimal("1.2345E-320"),
    Decimal("NaN"), Decimal("Infinity"), float("nan"), float("inf"), "1.5", True, None,
])
def test_values_sqlite_cannot_reproduce_are_refused(value):
    with pytest.raises(ContractError):
        ec.storable_decimal(value)


def _sqlite_round_trip(values: list[float]) -> list[float]:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (i INTEGER PRIMARY KEY, x REAL) STRICT")
    conn.executemany("INSERT INTO t (x) VALUES (?)", [(v,) for v in values])
    back = [row[0] for row in conn.execute("SELECT x FROM t ORDER BY i")]
    conn.close()
    return back


def test_every_15_digit_decimal_survives_a_real_sqlite_round_trip():
    rng = random.Random(20261214)
    numbers = []
    for _ in range(3000):
        digits = rng.randint(1, 15)
        coefficient = rng.randint(10 ** (digits - 1), 10 ** digits - 1)
        numbers.append(Decimal(rng.choice([1, -1]) * coefficient).scaleb(-rng.randint(0, 20)))
    accepted = [ec.storable_decimal(n) for n in numbers]
    back = _sqlite_round_trip([ec.real_value(a) for a in accepted])
    assert [ec.stored_real_canonical(b) for b in back] == [ec.canonical_decimal(a) for a in accepted]


def test_longer_decimals_are_accepted_only_when_sqlite_reproduces_them():
    rng = random.Random(7)
    accepted, refused = [], 0
    for _ in range(3000):
        number = Decimal(rng.randint(10 ** 16, 10 ** 18)).scaleb(-rng.randint(0, 20))
        try:
            accepted.append(ec.storable_decimal(number))
        except ContractError:
            refused += 1
    back = _sqlite_round_trip([ec.real_value(a) for a in accepted])
    assert [ec.stored_real_canonical(b) for b in back] == [ec.canonical_decimal(a) for a in accepted]
    assert refused > 0 and accepted  # both outcomes occur; no accepted value is rounded


def test_zero_is_stored_as_positive_zero():
    assert repr(ec.real_value(ec.storable_decimal(Decimal("-0.0")))) == "0.0"


# --- E. Content hash -------------------------------------------------------------------------------------------

POSITION_BYTES = (b'{"type":"position","drone_id":3,"time_utc":"2026-12-12T10:00:00.000Z",'
                  b'"lat":19.076,"lon":72.8777,"source":"live"}')
GOLDEN_JSON = ('{"drone_id":3,"duration_s":null,"file":null,"lat":19.076,"lon":72.8777,"source":"live",'
               '"time_utc":"2026-12-12T10:00:00.000Z","type":"position","waypoint":null}')


def test_canonical_json_and_hash_are_fixed():
    """A golden value: the same on every machine and Python version."""
    record = from_bytes(POSITION_BYTES)
    assert record.canonical_json() == GOLDEN_JSON
    assert record.content_hash() == hashlib.sha256(GOLDEN_JSON.encode()).hexdigest() == (
        "31035e909cdfb067ae3665b07b086298dc208ad92cb2e0f5e6aee5e9ce27a114")


@pytest.mark.parametrize("raw", [
    b'{"source":"live","lon":72.8777,"lat":19.076,"time_utc":"2026-12-12T10:00:00.000Z","drone_id":3,"type":"position"}',
    b'{ "type" : "position", "drone_id" : 3, "time_utc" : "2026-12-12T10:00:00.000Z",\n "lat" : 19.0760, '
    b'"lon" : 72.87770, "source" : "live" }',
    b'{"type":"position","drone_id":3,"time_utc":"2026-12-12T10:00:00.000Z","lat":1.9076E1,"lon":72.8777,'
    b'"source":"live","waypoint":null,"file":null}',
])
def test_the_same_record_written_differently_gives_the_same_hash(raw):
    assert from_bytes(raw).content_hash() == from_bytes(POSITION_BYTES).content_hash()


@pytest.mark.parametrize(("field", "value"), [
    ("type", "waypoint_reached"), ("drone_id", 4), ("time_utc", "2026-12-12T10:00:00.001Z"),
    ("lat", Decimal("19.0761")), ("lon", Decimal("72.8778")), ("waypoint", 1), ("file", "log.bin"),
    ("duration_s", Decimal("1.5")), ("source", "flight_log"),
])
def test_changing_any_one_of_the_nine_fields_changes_the_hash(field, value):
    base = {**BASE["position"], "waypoint": 1} if field != "waypoint" else dict(BASE["position"])
    changed = {**base, field: value}
    if field == "type":
        changed["waypoint"] = 1
    assert parse(base).content_hash() != parse(changed).content_hash()


def test_live_and_flight_log_copies_are_different_evidence():
    live = parse(BASE["position"])
    log = parse({**BASE["position"], "source": "flight_log"})
    assert live.content_hash() != log.content_hash()


def test_whole_and_decimal_forms_of_one_number_hash_alike():
    a = parse({**BASE["footage"], "duration_s": 40})
    b = parse({**BASE["footage"], "duration_s": Decimal("40.000")})
    assert a.content_hash() == b.content_hash() and '"duration_s":40' in a.canonical_json()


def test_file_paths_are_compared_exactly():
    hashes = {parse({**BASE["footage"], "file": name}).content_hash() for name in ("a.mp4", "./a.mp4", "A.mp4", "a.mp4 ")}
    assert len(hashes) == 4


def test_camera_time_raw_is_not_hashed():
    plain = parse(BASE["footage"]).content_hash()
    with_time = parse({**BASE["footage"], "camera_time_raw": "2026:12:12 15:30:00"}).content_hash()
    other_time = parse({**BASE["footage"], "camera_time_raw": "12/12/2026 3:30 PM"}).content_hash()
    assert plain == with_time == other_time


# --- F. Object serialisation (P19 provisional) -------------------------------------------------------------------


def test_objects_are_serialised_canonically_and_parse_back_exactly():
    raw = ec.serialize_object({"type": "position", "drone_id": 3, "time_utc": T, "lat": 19.076, "lon": 72.8777,
                               "source": "live"})
    assert raw == (b'{"drone_id":3,"lat":19.076,"lon":72.8777,"source":"live","time_utc":"2026-12-12T10:00:00.000Z",'
                   b'"type":"position"}')
    assert from_bytes(raw).content_hash() == from_bytes(POSITION_BYTES).content_hash()


@pytest.mark.parametrize("value", [{"lat": float("nan")}, {"x": object()}, {"x": Decimal("1")}, {"x": "\ud800"},
                                   [1], "text", None])
def test_objects_that_cannot_be_json_are_refused(value):
    with pytest.raises(ContractError, match="nothing was stored|must be a mapping"):
        ec.serialize_object(value)


def test_the_field_list_matches_the_schema():
    assert ec.CONTRACT_FIELDS == ("type", "drone_id", "time_utc", "lat", "lon", "waypoint", "file", "duration_s", "source")
    assert json.dumps(sorted(ec.CONTRACT_FIELDS)) == json.dumps(sorted(set(ec.CONTRACT_FIELDS)))