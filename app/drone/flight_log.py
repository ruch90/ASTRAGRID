from datetime import datetime, timedelta, timezone
from pathlib import Path
from pymavlink import DFReader

GPS_EPOCH = datetime(1980, 1, 6, tzinfo=timezone.utc)


def gps_week_ms_to_utc(week, time_ms):
    """Convert GPS week + milliseconds-of-week to an ISO-8601 UTC string."""
    dt = GPS_EPOCH + timedelta(weeks=int(week), milliseconds=float(time_ms))
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def gps_row_to_record(drone_id, log_name, status, week, time_ms, lat, lon, alt_m):
    """Convert one GPS fix into a Contract 4 flight-log position record, or None if invalid."""
    if status is not None and int(status) < 3:
        return None
    if lat is None or lon is None or (float(lat) == 0.0 and float(lon) == 0.0):
        return None
    return {
        "type": "position_track",
        "drone_id": int(drone_id),
        "time_utc": gps_week_ms_to_utc(week, time_ms),
        "lat": round(float(lat), 7),
        "lon": round(float(lon), 7),
        "alt_m": round(float(alt_m), 2) if alt_m is not None else None,
        "source": "flight_log",
        "file": str(log_name),
    }


def read_flight_log(log_path, drone_id):
    """Read an ArduPilot .BIN log file into a list of Contract 4 timed position records."""
    path = Path(log_path)
    reader = DFReader.DFReader_binary(str(path))
    records = []
    while True:
        msg = reader.recv_match(type=["GPS"])
        if msg is None:
            break
        record = gps_row_to_record(
            drone_id=drone_id,
            log_name=path.name,
            status=getattr(msg, "Status", None),
            week=getattr(msg, "GWk", 0),
            time_ms=getattr(msg, "GMS", 0),
            lat=getattr(msg, "Lat", None),
            lon=getattr(msg, "Lng", None),
            alt_m=getattr(msg, "Alt", None),
        )
        if record is not None:
            records.append(record)
    return records
