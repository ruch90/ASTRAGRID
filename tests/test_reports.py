"""F12 tests - PDF, CSV, GeoJSON, KML and calculations."""
import csv
import io
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from shapely.geometry import shape

from app.route_report.chainage_service import generate_stretches
from app.route_report.ledger_provider import SampleLedgerProvider
from app.route_report.report_service import (build_report_data, make_csv, make_geojson, make_kml,
                                             make_pdf, report_filename)
from app.route_report.route_service import parse_route_file
from app.route_report.schemas import STRETCH_STATES, LedgerSnapshot, LedgerStretchState

SAMPLE = Path(__file__).resolve().parents[1] / "sample_data"


@pytest.fixture(scope="module")
def data():
    route = parse_route_file("r.geojson", (SAMPLE / "railway_route.geojson").read_bytes())
    cfg, stretches = generate_stretches(route, "Demo", 123.4, 500, 30)
    return build_report_data(cfg, stretches, SampleLedgerProvider().get_snapshot(), "r.geojson")


def test_report_calculations(data):
    import re
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", data["generated_at_utc"])
    t = data["totals"]
    assert t["total_stretches"] == 13
    assert t["confirmed_m"] == 2500.0 and t["not_sure_m"] == 500.0 and t["refly_m"] == 500.0
    assert t["progress_percent"] == 40.0
    assert sum(v["count"] for v in t["by_state"].values()) == 13
    assert sum(v["length_m"] for v in t["by_state"].values()) == pytest.approx(t["total_route_m"], abs=0.01)


def test_confirmed_only_when_ledger_says_so(data):
    cfg_route = data["route"]
    # Ledger with NO records -> nothing may be confirmed
    route = parse_route_file("r.geojson", (SAMPLE / "railway_route.geojson").read_bytes())
    cfg, stretches = generate_stretches(route, "Demo", 0, 500, 30)
    empty = LedgerSnapshot(source="sample", is_simulated=True, label="x", generated_at_utc="2026-01-01T00:00:00.000Z",
                           stretches=[], drones=[], events=[])
    d = build_report_data(cfg, stretches, empty)
    assert d["totals"]["confirmed_m"] == 0.0
    assert all(r["state"] == "planned" and r["ledger_has_record"] is False for r in d["rows"])
    assert cfg_route["route_name"] == "Demo"


def test_pdf_creation(data):
    pdf = make_pdf(data)
    assert pdf[:5] == b"%PDF-" and pdf.rstrip().endswith(b"%%EOF") and len(pdf) > 3000


def test_pdf_text_contents_if_pypdf_installed(data):
    pypdf = pytest.importorskip("pypdf")
    text = "\n".join(p.extract_text() for p in pypdf.PdfReader(io.BytesIO(make_pdf(data))).pages)
    for needle in ("AstraGrid", "123.400 km", "Confirmed distance", "Not-sure distance",
                   "Re-fly distance", "SAMPLE LEDGER", "demo-evidence-001", "Operational event timeline"):
        assert needle in text


def test_csv_is_valid_and_complete(data):
    raw = make_csv(data)
    assert raw.startswith("\ufeff".encode("utf-8"))
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    assert len(rows) == 13
    assert rows[0]["stretch_id"] == "1" and rows[0]["start_chainage_m"] == "0.0"
    assert rows[0]["start_km_marker"] == "123+400" and rows[0]["state"] == "confirmed"
    assert rows[10]["drone_id"] == "" and rows[10]["trip"] == ""  # null stays empty, never 0
    assert rows[0]["evidence_refs"] == "demo-evidence-001"
    assert {r["ledger_is_simulated"] for r in rows} == {"true"}
    assert {r["state"] for r in rows} <= set(STRETCH_STATES)


def test_csv_blocks_formula_injection(data):
    bad = json.loads(json.dumps(data))
    bad["rows"][0]["drone_id"] = "=HYPERLINK(\"http://x\")"
    rows = list(csv.DictReader(io.StringIO(make_csv(bad).decode("utf-8-sig"))))
    assert rows[0]["drone_id"].startswith("'=")


def test_geojson_valid(data):
    gj = json.loads(json.dumps(make_geojson(data)))
    assert gj["type"] == "FeatureCollection" and len(gj["features"]) == 13
    f = gj["features"][0]
    g = shape(f["geometry"])
    assert g.is_valid and g.geom_type == "LineString"
    lon, lat = f["geometry"]["coordinates"][0]
    assert 72 < lon < 73 and 19 < lat < 20  # GeoJSON order is [lon, lat]
    assert f["properties"]["state"] == "confirmed" and f["properties"]["stretch_id"] == 1
    assert gj["astragrid"]["ledger_is_simulated"] is True


def test_kml_valid(data):
    root = ET.fromstring(make_kml(data))
    ns = {"k": "http://www.opengis.net/kml/2.2"}
    assert root.tag.endswith("kml")
    pms = root.findall(".//k:Placemark", ns)
    assert len(pms) == 13
    coords = pms[0].find(".//k:coordinates", ns).text.split()
    lon, lat, alt = map(float, coords[0].split(","))
    assert 72 < lon < 73 and 19 < lat < 20
    assert len(root.findall(".//k:Style", ns)) == 7
    assert pms[0].find("k:styleUrl", ns).text == "#st_confirmed"


def test_report_filename_is_safe(data):
    class C: route_name = "Mumbai/Virar: line #1"
    name = report_filename(C, "pdf", "2026-12-11T06:00:00.123Z")
    assert name == "astragrid_Mumbai_Virar_line_1_20261211T060000.123Z.pdf"
