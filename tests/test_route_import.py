"""F1 tests - route import."""
import json
from pathlib import Path

import pytest

from app.route_report.route_service import RouteImportError, parse_route_file

SAMPLE = Path(__file__).resolve().parents[1] / "sample_data"


def gj(coords, name="Test Route", gtype="LineString"):
    return json.dumps({"type": "Feature", "properties": {"name": name},
                       "geometry": {"type": gtype, "coordinates": coords}}).encode()


EAST_1KM = [[72.8, 19.0], [72.8095, 19.0]]  # ~1 km east at 19 N


def test_valid_geojson_import():
    r = parse_route_file("demo.geojson", (SAMPLE / "railway_route.geojson").read_bytes())
    assert r.file_format == "geojson"
    assert r.point_count == 26
    assert r.route_name.startswith("DEMO")
    assert 6240 < r.length_m < 6260
    assert r.file_name == "demo.geojson" and r.file_size_bytes > 0


def test_valid_kml_import():
    r = parse_route_file("demo.kml", (SAMPLE / "railway_route.kml").read_bytes())
    assert r.file_format == "kml"
    assert r.point_count == 26
    assert r.coordinates_lonlat[0] == [72.8, 19.45]  # KML is lon,lat
    geo = parse_route_file("demo.geojson", (SAMPLE / "railway_route.geojson").read_bytes())
    assert r.length_m == pytest.approx(geo.length_m, abs=0.01)


def test_geodesic_length_is_accurate():
    # 0.01 deg of longitude at 19 N ~ 1052 m (not 0.01 * 111 km)
    r = parse_route_file("a.geojson", gj([[72.8, 19.0], [72.81, 19.0]]))
    assert r.length_m == pytest.approx(1051.7, abs=2.0)
    # 0.01 deg of latitude ~ 1105 m at this latitude
    r2 = parse_route_file("b.geojson", gj([[72.8, 19.0], [72.8, 19.01]]))
    assert r2.length_m == pytest.approx(1105.9, abs=2.0)


@pytest.mark.parametrize("name,data", [
    ("bad.geojson", b"{not json"),
    ("empty.geojson", b""),
    ("route.txt", b"hello"),
    ("route.gpx", b"<gpx/>"),
    ("bad.kml", b"<kml><oops>"),
    ("notkml.kml", b"<root/>"),
    ("nolines.kml", b'<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark><Point><coordinates>72,19</coordinates></Point></Placemark></Document></kml>'),
    ("xxe.kml", b'<?xml version="1.0"?><!DOCTYPE kml [<!ENTITY a "x">]><kml/>'),
])
def test_invalid_files_rejected(name, data):
    with pytest.raises(RouteImportError):
        parse_route_file(name, data)


@pytest.mark.parametrize("gtype,coords", [
    ("Point", [72.8, 19.0]),
    ("Polygon", [[[72.8, 19.0], [72.9, 19.0], [72.9, 19.1], [72.8, 19.0]]]),
    ("MultiPoint", [[72.8, 19.0], [72.9, 19.1]]),
])
def test_invalid_geometry_rejected(gtype, coords):
    with pytest.raises(RouteImportError, match="Unsupported geometry"):
        parse_route_file("x.geojson", gj(coords, gtype=gtype))


def test_multiple_branches_rejected_geojson_multilinestring():
    with pytest.raises(RouteImportError, match="branches"):
        parse_route_file("x.geojson", gj([[[72.8, 19.0], [72.81, 19.0]], [[72.8, 19.1], [72.81, 19.1]]],
                                         gtype="MultiLineString"))


def test_multiple_branches_rejected_feature_collection():
    f = lambda c: {"type": "Feature", "properties": {}, "geometry": {"type": "LineString", "coordinates": c}}
    fc = {"type": "FeatureCollection", "features": [f(EAST_1KM), f([[72.8, 19.1], [72.81, 19.1]])]}
    with pytest.raises(RouteImportError, match="branches"):
        parse_route_file("x.geojson", json.dumps(fc).encode())


def test_multiple_branches_rejected_kml():
    kml = ('<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
           '<Placemark><LineString><coordinates>72.8,19 72.81,19</coordinates></LineString></Placemark>'
           '<Placemark><LineString><coordinates>72.8,19.1 72.81,19.1</coordinates></LineString></Placemark>'
           '</Document></kml>')
    with pytest.raises(RouteImportError, match="branches"):
        parse_route_file("x.kml", kml.encode())


@pytest.mark.parametrize("coords,msg", [
    ([[72.8, 19.0]], "At least 2"),
    ([], "At least 2"),
    ([[72.8, 19.0], [72.8, 19.0]], "zero length"),
    ([[72.8, 19.0], [200.0, 19.0]], "longitude"),
    ([[72.8, 19.0], [72.9, 95.0]], "latitude"),
    ([[72.8, 19.0], ["a", 19.0]], "non-numeric"),
    ([[72.8, 19.0], [72.9]], "not a"),
])
def test_coordinate_validation(coords, msg):
    with pytest.raises(RouteImportError, match=msg):
        parse_route_file("x.geojson", gj(coords))


def test_altitude_dropped_and_duplicates_removed_with_warning():
    r = parse_route_file("x.geojson", gj([[72.8, 19.0, 10], [72.8, 19.0, 11], [72.81, 19.0, 12]]))
    assert r.point_count == 2
    assert all(len(c) == 2 for c in r.coordinates_lonlat)
    assert any("duplicate" in w for w in r.warnings)


def test_filename_with_path_is_reduced_to_basename():
    r = parse_route_file("..\\..\\evil\\route.geojson", gj(EAST_1KM))
    assert r.file_name == "route.geojson"
