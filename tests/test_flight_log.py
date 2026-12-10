from unittest.mock import MagicMock, patch
from app.drone.flight_log import gps_row_to_record, gps_week_ms_to_utc, read_flight_log


def test_gps_week_ms_to_utc_formats_iso_z():
    # Week 2448, 0 ms -> 2026-12-06T00:00:00Z
    ts = gps_week_ms_to_utc(2448, 0)
    assert ts == "2026-12-06T00:00:00Z"


def test_gps_row_to_record_contract4_shape():
    rec = gps_row_to_record(
        drone_id=1,
        log_name="00000001.BIN",
        status=3,
        week=2448,
        time_ms=12000,
        lat=-35.363262,
        lon=149.165237,
        alt_m=614.25,
    )
    assert rec == {
        "type": "position_track",
        "drone_id": 1,
        "time_utc": "2026-12-06T00:00:12Z",
        "lat": -35.363262,
        "lon": 149.165237,
        "alt_m": 614.25,
        "source": "flight_log",
        "file": "00000001.BIN",
    }


def test_gps_row_skips_no_fix_or_zero_coords():
    assert gps_row_to_record(1, "a.BIN", 1, 2448, 0, -35.36, 149.16, 600.0) is None
    assert gps_row_to_record(1, "a.BIN", 3, 2448, 0, 0.0, 0.0, 600.0) is None


def test_read_flight_log_extracts_valid_messages():
    valid_msg = MagicMock(Status=3, GWk=2448, GMS=5000, Lat=-35.362, Lng=149.165, Alt=610.0)
    nofix_msg = MagicMock(Status=1, GWk=2448, GMS=6000, Lat=-35.361, Lng=149.165, Alt=610.0)

    mock_reader = MagicMock()
    mock_reader.recv_match.side_effect = [nofix_msg, valid_msg, None]

    with patch("app.drone.flight_log.DFReader.DFReader_binary", return_value=mock_reader):
        records = read_flight_log("/tmp/00000001.BIN", drone_id=2)

    assert len(records) == 1
    assert records[0]["drone_id"] == 2
    assert records[0]["source"] == "flight_log"
    assert records[0]["file"] == "00000001.BIN"
