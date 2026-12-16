"""F12 - Proof report generation (PDF, CSV, GeoJSON, KML). Works offline.

Everything is computed from the ledger snapshot: a stretch is only described as
"confirmed" if the ledger says so. A sample ledger is labelled in every output.
"""
from __future__ import annotations

import csv
import io
import math
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from reportlab.graphics.shapes import Drawing, Line, PolyLine, Rect, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .chainage_service import format_km
from .dashboard_service import compute_totals, merge_stretches
from .schemas import STRETCH_STATES, LedgerSnapshot, RouteConfig, StretchRecord
from .time_utils import format_utc_millis

STATE_HEX = {
    "planned": "#6E7F99", "assigned": "#8F7CF2", "in_progress": "#3CC8E8", "confirmed": "#34C27A",
    "not_sure": "#F2B632", "refly_needed": "#EF5350", "reassigned": "#E07BD1",
}
STATE_LABEL = {s: s.replace("_", " ").capitalize() for s in STRETCH_STATES}


def build_report_data(config: RouteConfig, stretches: list[StretchRecord],
                      ledger: LedgerSnapshot, source_file: str | None = None) -> dict:
    rows = merge_stretches(config, stretches, ledger)
    totals = compute_totals(rows, config.total_length_m, len(ledger.drones))
    centre = {s.stretch_id: s.centreline_points for s in stretches}
    for r in rows:
        r["centreline_points"] = centre[r["stretch_id"]]  # [lat, lon]
    return {
        "generated_at_utc": format_utc_millis(datetime.now(timezone.utc)),
        "route": config.model_dump(),
        "source_file": source_file,
        "start_km_label": format_km(config.start_chainage_km),
        "ledger": {"source": ledger.source, "is_simulated": ledger.is_simulated,
                   "label": ledger.label, "generated_at_utc": ledger.generated_at_utc},
        "totals": totals, "rows": rows,
        "events": sorted((e.model_dump() for e in ledger.events),
                         key=lambda e: e["timestamp_utc"]),
    }


def report_filename(config: RouteConfig, ext: str, generated_at_utc: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", config.route_name).strip("_")[:40] or "route"
    stamp = generated_at_utc.replace("-", "").replace(":", "")
    return f"astragrid_{slug}_{stamp}.{ext}"


# ------------------------------------------------------------------ CSV
def _csv_safe(v):
    """Stop spreadsheet formula injection for text values."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


CSV_COLUMNS = ["stretch_id", "start_chainage_m", "end_chainage_m", "length_m",
               "start_km_marker", "end_km_marker", "state", "drone_id", "trip",
               "evidence_refs", "last_updated_utc", "ledger_source", "ledger_is_simulated"]


def make_csv(data: dict) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for r in data["rows"]:
        w.writerow([
            r["stretch_id"], r["start_chainage_m"], r["end_chainage_m"], r["length_m"],
            r["start_km_label"], r["end_km_label"], r["state"],
            "" if r["drone_id"] is None else _csv_safe(r["drone_id"]),
            "" if r["trip"] is None else _csv_safe(r["trip"]),
            _csv_safe(";".join(r["evidence_refs"])), r["updated_at_utc"] or "",
            data["ledger"]["source"], str(data["ledger"]["is_simulated"]).lower(),
        ])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")  # BOM so Excel reads UTF-8


# ------------------------------------------------------------------ GeoJSON
def make_geojson(data: dict) -> dict:
    features = []
    for r in data["rows"]:
        features.append({
            "type": "Feature",
            "properties": {
                "stretch_id": r["stretch_id"], "start_chainage_m": r["start_chainage_m"],
                "end_chainage_m": r["end_chainage_m"], "length_m": r["length_m"],
                "start_km_marker": r["start_km_label"], "end_km_marker": r["end_km_label"],
                "state": r["state"], "drone_id": r["drone_id"], "trip": r["trip"],
                "evidence_refs": r["evidence_refs"], "stroke": STATE_HEX[r["state"]],
            },
            # contract points are [lat, lon]; GeoJSON needs [lon, lat]
            "geometry": {"type": "LineString",
                         "coordinates": [[p[1], p[0]] for p in r["centreline_points"]]},
        })
    return {
        "type": "FeatureCollection",
        "name": data["route"]["route_name"],
        "astragrid": {"route_id": data["route"]["route_id"],
                      "generated_at_utc": data["generated_at_utc"],
                      "ledger_source": data["ledger"]["source"],
                      "ledger_is_simulated": data["ledger"]["is_simulated"],
                      "width_m": data["route"]["width_m"]},
        "features": features,
    }


# ------------------------------------------------------------------ KML
def _kml_colour(hex_rgb: str) -> str:  # KML uses aabbggrr
    r, g, b = hex_rgb[1:3], hex_rgb[3:5], hex_rgb[5:7]
    return f"ff{b}{g}{r}"


def make_kml(data: dict) -> bytes:
    ns = "http://www.opengis.net/kml/2.2"
    ET.register_namespace("", ns)
    kml = ET.Element(f"{{{ns}}}kml")
    doc = ET.SubElement(kml, f"{{{ns}}}Document")
    ET.SubElement(doc, f"{{{ns}}}name").text = data["route"]["route_name"]
    ET.SubElement(doc, f"{{{ns}}}description").text = (
        f"AstraGrid proof report generated {data['generated_at_utc']}. Ledger: {data['ledger']['label']}")
    for st in STRETCH_STATES:
        style = ET.SubElement(doc, f"{{{ns}}}Style", id=f"st_{st}")
        ls = ET.SubElement(style, f"{{{ns}}}LineStyle")
        ET.SubElement(ls, f"{{{ns}}}color").text = _kml_colour(STATE_HEX[st])
        ET.SubElement(ls, f"{{{ns}}}width").text = "5"
    for r in data["rows"]:
        pm = ET.SubElement(doc, f"{{{ns}}}Placemark")
        ET.SubElement(pm, f"{{{ns}}}name").text = f"Stretch {r['stretch_id']} ({STATE_LABEL[r['state']]})"
        ET.SubElement(pm, f"{{{ns}}}description").text = (
            f"Chainage {r['start_chainage_m']:.1f}-{r['end_chainage_m']:.1f} m; "
            f"km {r['start_km_label']} to {r['end_km_label']}; drone {r['drone_id'] if r['drone_id'] is not None else 'n/a'}; "
            f"trip {r['trip'] if r['trip'] is not None else 'n/a'}")
        ET.SubElement(pm, f"{{{ns}}}styleUrl").text = f"#st_{r['state']}"
        line = ET.SubElement(pm, f"{{{ns}}}LineString")
        ET.SubElement(line, f"{{{ns}}}tessellate").text = "1"
        ET.SubElement(line, f"{{{ns}}}coordinates").text = " ".join(
            f"{p[1]},{p[0]},0" for p in r["centreline_points"])
    ET.indent(kml)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(kml, encoding="utf-8")


# ------------------------------------------------------------------ PDF
def _route_map(rows: list[dict], width=250 * mm, height=95 * mm) -> Drawing:
    d = Drawing(width, height)
    d.add(Rect(0, 0, width, height, fillColor=colors.HexColor("#0F1D31"),
               strokeColor=colors.HexColor("#27405F")))
    pts = [p for r in rows for p in r["centreline_points"]]
    lat0 = sum(p[0] for p in pts) / len(pts)
    k = math.cos(math.radians(lat0))
    xs = [p[1] * k for p in pts]
    ys = [p[0] for p in pts]
    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    pad = 12
    span = max(maxx - minx, maxy - miny, 1e-9)
    scale = min((width - 2 * pad) / max(maxx - minx, span * 1e-3),
                (height - 2 * pad) / max(maxy - miny, span * 1e-3))
    ox = pad + ((width - 2 * pad) - (maxx - minx) * scale) / 2
    oy = pad + ((height - 2 * pad) - (maxy - miny) * scale) / 2

    def tx(p):
        return [ox + (p[1] * k - minx) * scale, oy + (p[0] - miny) * scale]

    for r in rows:
        flat = [c for p in r["centreline_points"] for c in tx(p)]
        d.add(PolyLine(flat, strokeColor=colors.HexColor(STATE_HEX[r["state"]]),
                       strokeWidth=3.5, strokeLineCap=1))
    first, last = tx(rows[0]["centreline_points"][0]), tx(rows[-1]["centreline_points"][-1])
    d.add(String(first[0] + 4, first[1] + 4, "Start", fontSize=7, fillColor=colors.white))
    d.add(String(last[0] + 4, last[1] + 4, "End", fontSize=7, fillColor=colors.white))
    # north arrow
    d.add(Line(width - 16, height - 30, width - 16, height - 12, strokeColor=colors.white))
    d.add(String(width - 19, height - 10, "N", fontSize=8, fillColor=colors.white))
    return d


def make_pdf(data: dict) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=14 * mm, bottomMargin=14 * mm,
                            title=f"AstraGrid proof report - {data['route']['route_name']}",
                            author="AstraGrid")
    ss = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=ss["Title"], alignment=0, fontSize=22, textColor=colors.HexColor("#0B1626"))
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], textColor=colors.HexColor("#0B1626"), spaceBefore=10)
    body = ParagraphStyle("b", parent=ss["Normal"], fontSize=9, leading=12)
    cell = ParagraphStyle("c", parent=body, fontSize=7.5, leading=9)
    P = lambda t, s=body: Paragraph(escape(str(t)), s)

    r, t, led = data["route"], data["totals"], data["ledger"]
    km = lambda m: f"{m / 1000:.3f} km ({m:,.1f} m)"
    story = [Paragraph("AstraGrid", h1), Paragraph("Inspection proof report", ss["Heading3"])]
    if led["is_simulated"]:
        story.append(Table([[P(led["label"].upper() + ". Nothing in this report is real inspection evidence.", body)]],
                           style=[("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FFF2CC")),
                                  ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#F2B632")),
                                  ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story += [Spacer(1, 6), Paragraph("Route and job information", h2)]
    info = [
        ["Route name", r["route_name"], "Route ID", r["route_id"]],
        ["Starting kilometre marker", f"{r['start_chainage_km']:.3f} km ({data['start_km_label']})",
         "Report generated (UTC)", data["generated_at_utc"]],
        ["Stretch length", f"{r['stretch_length_m']:,.1f} m", "Corridor width (total)", f"{r['width_m']:,.1f} m"],
        ["Total stretches", str(t["total_stretches"]), "Source route file", data["source_file"] or "n/a"],
        ["Ledger source", led["source"], "Ledger snapshot (UTC)", led["generated_at_utc"]],
    ]
    it = Table([[P(c, cell) for c in row] for row in info], colWidths=[45 * mm, 80 * mm, 45 * mm, 80 * mm])
    it.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.3, colors.lightgrey),
                            ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#EEF2F7")),
                            ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#EEF2F7"))]))
    story.append(it)

    story.append(Paragraph("Distance summary (as recorded in the ledger)", h2))
    summ = [["Total route distance", km(t["total_route_m"])],
            ["Confirmed distance", f"{km(t['confirmed_m'])} - {t['progress_percent']}% of route"],
            ["Not-sure distance", km(t["not_sure_m"])],
            ["Re-fly distance", km(t["refly_m"])],
            ["Planned (not yet assigned)", km(t["planned_m"])]]
    st_ = Table([[P(a, cell), P(b, cell)] for a, b in summ], colWidths=[60 * mm, 190 * mm])
    st_.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.3, colors.lightgrey),
                             ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#EEF2F7"))]))
    story.append(st_)

    legend = [[Paragraph(f'<font color="{STATE_HEX[s]}">&#9632;</font> {STATE_LABEL[s]}', cell)
               for s in STRETCH_STATES]]
    story.append(KeepTogether([
        Paragraph("Route map (coloured by ledger state)", h2), _route_map(data["rows"]),
        Table(legend, style=[("TOPPADDING", (0, 0), (-1, -1), 4)])]))

    story.append(Paragraph("Stretch-wise inspection table", h2))
    head = ["ID", "Chainage (m)", "Km marker", "Length (m)", "State", "Drone", "Trip", "Evidence refs", "Last updated (UTC)"]
    rows = [[P(h, cell) for h in head]]
    for x in data["rows"]:
        rows.append([
            P(x["stretch_id"], cell), P(f"{x['start_chainage_m']:.1f} - {x['end_chainage_m']:.1f}", cell),
            P(f"{x['start_km_label']} - {x['end_km_label']}", cell), P(f"{x['length_m']:.1f}", cell),
            P(STATE_LABEL[x["state"]], cell), P(x["drone_id"] or "n/a", cell),
            P("n/a" if x["trip"] is None else x["trip"], cell),
            P(", ".join(x["evidence_refs"]) or "none", cell), P(x["updated_at_utc"] or "n/a", cell)])
    tbl = Table(rows, repeatRows=1,
                colWidths=[12 * mm, 36 * mm, 36 * mm, 20 * mm, 26 * mm, 22 * mm, 12 * mm, 48 * mm, 38 * mm])
    style = [("GRID", (0, 0), (-1, -1), 0.3, colors.lightgrey),
             ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#DCE4EF")),
             ("VALIGN", (0, 0), (-1, -1), "TOP")]
    for i, x in enumerate(data["rows"], start=1):
        style.append(("LINEBEFORE", (4, i), (4, i), 3, colors.HexColor(STATE_HEX[x["state"]])))
    tbl.setStyle(TableStyle(style))
    story.append(tbl)

    story.append(Paragraph("Operational event timeline (UTC)", h2))
    if data["events"]:
        ev = [[P(h, cell) for h in ("Time (UTC)", "Event", "Drone", "Stretch", "Description")]]
        for e in data["events"]:
            ev.append([P(e["timestamp_utc"], cell), P(e["event_type"], cell), P(e["drone_id"] or "n/a", cell),
                       P("n/a" if e["stretch_id"] is None else e["stretch_id"], cell), P(e["description"], cell)])
        et = Table(ev, repeatRows=1, colWidths=[38 * mm, 36 * mm, 24 * mm, 18 * mm, 134 * mm])
        et.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.3, colors.lightgrey),
                                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#DCE4EF")),
                                ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        story.append(et)
    else:
        story.append(P("No events are available from the ledger.", body))

    story += [Spacer(1, 8), P("States and evidence references come from the ledger snapshot named above. "
                              "AstraGrid reports do not change or decide inspection states.", cell)]

    def footer(canvas, _doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.drawString(15 * mm, 8 * mm, f"AstraGrid - {data['route']['route_name']} - {data['generated_at_utc']}")
        canvas.drawRightString(A4[1] - 15 * mm, 8 * mm, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
