from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.drone.flight_log import (
    extract_flight_log_positions,
    gps_row_to_record,
    gps_week_ms_to_utc,
)


P12_RE = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$"


def gps_message(*, status=3, week=2448, time_ms=10000,
                time_us=10_000_000, lat=-35.36, lon=149.16):
    return SimpleNamespace(
        Status=status,
        GWk=week,
        GMS=time_ms,
        TimeUS=time_us,
        Lat=lat,
        Lng=lon,
        Alt=610.0,
    )


def mock_reader(messages):
    reader = MagicMock()
    reader.recv_match.side_effect = [*messages, None]
    return reader


def test_gps_week_ms_to_utc_returns_p12_format():
    ts = gps_week_ms_to_utc(2448, 0)
    assert isinstance(ts, str)
    import re
    assert re.fullmatch(P12_RE, ts)


def test_gps_row_to_record_uses_brain_position_contract():
    rec = gps_row_to_record(
        drone_id=1,
        log_name="00000001.BIN",
        status=3,
        week=2448,
        time_ms=12000,
        lat=-35.363262,
        lon=149.165237,
        alt_m=614.25,
        source="flight_log",
        include_provenance=True,
    )

    assert rec is not None
    assert rec["type"] == "position"
    assert rec["source"] == "flight_log"
    assert rec["drone_id"] == 1
    assert rec["lat"] == -35.363262
    assert rec["lon"] == 149.165237
    assert "alt_m" not in rec
    assert rec["provenance"]["file"] == "00000001.BIN"
    assert rec["provenance"]["raw_alt_m_excluded"] == 614.25

    import re
    assert re.fullmatch(P12_RE, rec["time_utc"])


def test_gps_row_skips_no_fix_or_zero_coordinates():
    assert gps_row_to_record(
        1, "a.BIN", 1, 2448, 0, -35.36, 149.16,
        source="flight_log",
    ) is None

    assert gps_row_to_record(
        1, "a.BIN", 3, 2448, 0, 0.0, 0.0,
        source="flight_log",
    ) is None


def test_gps_row_requires_source():
    with pytest.raises(TypeError):
        gps_row_to_record(
            1, "a.BIN", 3, 2448, 0, -35.36, 149.16
        )


def test_extract_flight_log_skips_no_fix_and_keeps_provenance():
    messages = [
        gps_message(status=1, time_us=5_000_000),
        gps_message(time_us=10_000_000),
    ]

    with patch(
        "app.drone.flight_log.DFReader.DFReader_binary",
        return_value=mock_reader(messages),
    ):
        records = extract_flight_log_positions(
            "00000001.BIN",
            2,
            source="flight_log",
            include_provenance=True,
        )

    assert len(records) == 1
    assert records[0]["drone_id"] == 2
    assert records[0]["source"] == "flight_log"
    assert records[0]["type"] == "position"
    assert records[0]["provenance"]["file"] == "00000001.BIN"


def test_timeus_reset_reanchors_before_interpolating():
    messages = [
        gps_message(time_us=10_000_000, time_ms=10_000),
        gps_message(week=-1, time_us=11_000_000),
        gps_message(time_us=1_000, time_ms=20_000),
        gps_message(week=-1, time_us=1_001_000),
    ]

    with patch(
        "app.drone.flight_log.DFReader.DFReader_binary",
        return_value=mock_reader(messages),
    ):
        records = extract_flight_log_positions(
            "reset.BIN", 1, source="flight_log"
        )

    assert len(records) == 4

    before_reset = datetime.fromisoformat(
        records[1]["time_utc"].replace("Z", "+00:00")
    )
    after_reset_anchor = datetime.fromisoformat(
        records[2]["time_utc"].replace("Z", "+00:00")
    )
    after_reset_interpolated = datetime.fromisoformat(
        records[3]["time_utc"].replace("Z", "+00:00")
    )

    assert after_reset_anchor > before_reset
    assert (after_reset_interpolated - after_reset_anchor).total_seconds() == 1


def test_clock_discontinuity_reanchors():
    messages = [
        gps_message(time_us=10_000_000, time_ms=10_000),
        gps_message(time_us=11_000_000, time_ms=20_000),
        gps_message(week=-1, time_us=12_000_000),
    ]

    with patch(
        "app.drone.flight_log.DFReader.DFReader_binary",
        return_value=mock_reader(messages),
    ):
        records = extract_flight_log_positions(
            "clock-jump.BIN", 1, source="flight_log"
        )

    assert len(records) == 3

    second = datetime.fromisoformat(
        records[1]["time_utc"].replace("Z", "+00:00")
    )
    third = datetime.fromisoformat(
        records[2]["time_utc"].replace("Z", "+00:00")
    )

    assert (third - second).total_seconds() == 1
