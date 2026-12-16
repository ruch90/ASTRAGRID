"""F2 tests - chainage and stretch generation."""
import math

import pytest
from pyproj import Geod, Transformer
from shapely.geometry import shape

from app.route_report.chainage_service import (StretchConfigError, corridor_geodataframe,
                                               corridor_geojson, format_km, generate_stretches,
                                               stretch_table)
from app.route_report.route_service import parse_route_file
from app.route_report.schemas import STRETCH_RECORD_FIELDS, StretchRecord
from app.route_report.route_service import route_length_m
import json

GEOD = Geod(ellps="WGS84")


def route(coords):
    return parse_route_file("t.geojson", json.dumps({"type": "LineString", "coordinates": coords}).encode())


def east_route(length_m, lat=19.0, lon=72.8):
    lon2, lat2, _ = GEOD.fwd(lon, lat, 90, length_m)
    return route([[lon, lat], [lon2, lat2]])


def bent_route():
    pts, lon, lat = [[72.8, 19.0]], 72.8, 19.0
    for az in (30, 30, 80, 80, 20, 20):
        lon, lat, _ = GEOD.fwd(lon, lat, az, 700)
        pts.append([lon, lat])
    return route(pts)


def test_route_length_correct():
    r = east_route(2500)
    cfg, _ = generate_stretches(r, "R", 10, 500, 20)
    assert cfg.total_length_m == pytest.approx(2500, abs=0.01)
    assert cfg.total_length_m == route_length_m(r.coordinates_lonlat)


def test_stretch_generation_count_and_first_chainage():
    r = east_route(2500)
    cfg, s = generate_stretches(r, "R", 10, 500, 20)
    assert len(s) == 5
    assert s[0].start_chainage_m == 0.0
    assert s[-1].end_chainage_m == cfg.total_length_m
    assert s[-1].end_chainage_m == route_length_m(r.coordinates_lonlat)


def test_integer_ids_start_at_one_and_increase():
    _, s = generate_stretches(bent_route(), "R", 0, 400, 20)
    ids = [x.stretch_id for x in s]
    assert ids == list(range(1, len(s) + 1))
    assert all(isinstance(i, int) for i in ids)


def test_exact_continuity():
    _, s = generate_stretches(bent_route(), "R", 5.25, 333.3, 20)
    for a, b in zip(s, s[1:]):
        assert b.start_chainage_m == a.end_chainage_m  # exact, not approx
        assert b.centreline_points[0] == a.centreline_points[-1]  # shared boundary point


def test_short_final_stretch():
    r = east_route(2250)
    cfg, s = generate_stretches(r, "R", 0, 1000, 20)
    assert [round(x.end_chainage_m - x.start_chainage_m, 1) for x in s] == [1000.0, 1000.0, 250.0]
    assert s[-1].end_chainage_m == cfg.total_length_m
    assert s[-1].end_chainage_m == route_length_m(r.coordinates_lonlat)


def test_exact_multiple_has_no_zero_length_stretch():
    _, s = generate_stretches(east_route(2000), "R", 0, 500, 20)
    assert len(s) == 4
    assert all(x.end_chainage_m > x.start_chainage_m for x in s)


def test_stretch_longer_than_route_gives_one_stretch():
    _, s = generate_stretches(east_route(300), "R", 0, 1000, 20)
    assert len(s) == 1


def test_start_kilometre_marker_display():
    cfg, s = generate_stretches(east_route(2250), "R", 123.4, 1000, 20)
    assert cfg.start_chainage_km == 123.4
    assert s[0].start_chainage_m == 0.0  # internal chainage ignores the km marker
    rows = stretch_table(cfg, s)
    assert rows[0]["start_km"] == 123.4 and rows[0]["end_km"] == 124.4
    assert rows[0]["start_km_label"] == "123+400"
    assert rows[1]["end_km_label"] == "125+400"
    assert rows[2]["end_km"] == pytest.approx(125.65, abs=0.001)
    assert format_km(124.0) == "124+000"


def test_coordinate_order_is_latitude_longitude():
    # Route near lat 19, lon 72.8: lat < lon, so an accidental swap would be obvious.
    r = bent_route()
    _, s = generate_stretches(r, "R", 0, 500, 20)
    for st in s:
        for lat, lon in st.centreline_points:
            assert 18.9 < lat < 19.2, "first value must be latitude"
            assert 72.7 < lon < 73.0, "second value must be longitude"
    first = r.coordinates_lonlat[0]  # [lon, lat]
    assert s[0].centreline_points[0] == [first[1], first[0]]


def test_stretch_boundaries_are_geodesic_distances_from_start():
    r = bent_route()
    _, s = generate_stretches(r, "R", 0, 500, 20)
    start = s[0].centreline_points[0]
    # each stretch's length along its own points equals end - start
    for st in s:
        lats = [p[0] for p in st.centreline_points]
        lons = [p[1] for p in st.centreline_points]
        assert GEOD.line_length(lons, lats) == pytest.approx(st.end_chainage_m - st.start_chainage_m, abs=0.01)


def test_contract_has_exactly_eight_fields_and_initial_values():
    _, s = generate_stretches(east_route(1000), "R", 0, 500, 20)
    d = s[0].model_dump()
    assert tuple(d.keys()) == STRETCH_RECORD_FIELDS and len(d) == 8
    assert d["state"] == "planned" and d["drone_id"] is None and d["trip"] is None
    with pytest.raises(Exception):
        StretchRecord(**d, extra_field=1)


def test_corridor_width_is_total_width():
    cfg, s = generate_stretches(east_route(1000), "R", 0, 500, 40)
    assert s[0].width_m == 40
    assert all(st.width_m == cfg.width_m for st in s)
    gdf = corridor_geodataframe(s, 40)  # UTM metres
    for geom, st in zip(gdf.geometry, s):
        length = st.end_chainage_m - st.start_chainage_m
        assert geom.area / length == pytest.approx(40, rel=0.01)  # 40 total, not 20 or 80
    fc = corridor_geojson(s, 40)
    poly = shape(fc["features"][0]["geometry"])
    assert poly.is_valid
    lons = [c[0] for c in poly.exterior.coords]
    assert max(lons) < 73 and min(lons) > 72  # returned in lon/lat


@pytest.mark.parametrize("args,msg", [
    (("", 0, 500, 20), "name"),
    (("R", -1, 500, 20), "negative"),
    (("R", 0, 0, 20), "Stretch length"),
    (("R", 0, 500, 0), "width"),
    (("R", 0, float("nan"), 20), "number"),
])
def test_invalid_config_rejected(args, msg):
    with pytest.raises(StretchConfigError, match=msg):
        generate_stretches(east_route(1000), *args)


def test_too_many_stretches_rejected():
    with pytest.raises(StretchConfigError, match="maximum"):
        generate_stretches(east_route(100000), "R", 0, 1, 20)
