"""Fake stretch records for Brain tests, in the exact contract shape.

The fake route is a simple straight line running north from a point
near Mumbai. It is only realistic enough to exercise the Brain's checks;
real route cutting (F1, F2) is Person C's work.
"""

from __future__ import annotations

ROUTE_START_LAT = 19.0760
ROUTE_START_LON = 72.8777
METRES_PER_DEGREE_LAT = 111_320.0  # approximate, good enough for fake data


def _lat_at(chainage_m: float) -> float:
    return round(ROUTE_START_LAT + chainage_m / METRES_PER_DEGREE_LAT, 7)


def build_stretch_records(
    route_length_m: float = 12_000.0,
    stretch_length_m: float = 500.0,
    width_m: float = 40.0,
) -> list[dict]:
    """Stretch records in the exact contract shape, as C's F2 would send them.

    A 12,000 m route with 500 m stretches gives 24 stretches (Handbook
    example). If the length does not divide evenly, the last stretch is
    shorter, as Handbook F2 allows.
    """
    records = []
    start = 0.0
    stretch_id = 1
    while start < route_length_m:
        end = min(start + stretch_length_m, route_length_m)
        middle = (start + end) / 2
        records.append(
            {
                "stretch_id": stretch_id,
                "start_chainage_m": start,
                "end_chainage_m": end,
                "centreline_points": [
                    [_lat_at(start), ROUTE_START_LON],
                    [_lat_at(middle), ROUTE_START_LON],
                    [_lat_at(end), ROUTE_START_LON],
                ],
                "width_m": width_m,
                "state": "planned",
                "drone_id": None,
                "trip": None,
            }
        )
        start = end
        stretch_id += 1
    return records
