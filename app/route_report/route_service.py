"""F1 - Route import (GeoJSON and KML).

Works fully offline. Distances are geodesic on the WGS84 ellipsoid (PyProj),
not "degrees x constant". Shapely is used for geometry validity checks.
"""
from __future__ import annotations

import json
import math
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import PurePath

from pyproj import Geod
from shapely.geometry import LineString

from .schemas import ImportedRoute
from .time_utils import format_utc_millis

GEOD = Geod(ellps="WGS84")
MAX_ROUTE_FILE_BYTES = 10 * 1024 * 1024  # 10 MB
MIN_POINTS = 2


class RouteImportError(ValueError):
    """Raised for any invalid route file. The message is shown to the operator."""


# ----------------------------------------------------------------------------
# Geodesic helpers (shared with chainage_service)
# ----------------------------------------------------------------------------
def cumulative_distances_m(coords_lonlat: list[list[float]]) -> list[float]:
    """Cumulative geodesic distance (metres) at each vertex. First value is 0.0."""
    cum = [0.0]
    for (lon1, lat1), (lon2, lat2) in zip(coords_lonlat, coords_lonlat[1:]):
        _, _, dist = GEOD.inv(lon1, lat1, lon2, lat2)
        cum.append(cum[-1] + dist)
    return cum


def route_length_m(coords_lonlat: list[list[float]]) -> float:
    return cumulative_distances_m(coords_lonlat)[-1]


# ----------------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------------
def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def validate_and_clean_coordinates(raw) -> tuple[list[list[float]], list[str]]:
    """Validate [lon, lat(, alt)] positions. Returns ([[lon, lat]...], warnings)."""
    warnings: list[str] = []
    if not isinstance(raw, (list, tuple)):
        raise RouteImportError("Route coordinates must be a list of positions.")
    cleaned: list[list[float]] = []
    for i, pos in enumerate(raw, start=1):
        if not isinstance(pos, (list, tuple)) or len(pos) < 2:
            raise RouteImportError(f"Point {i} is not a [longitude, latitude] position.")
        lon, lat = pos[0], pos[1]
        if not (_is_number(lon) and _is_number(lat)):
            raise RouteImportError(f"Point {i} has a non-numeric coordinate.")
        if not -180.0 <= lon <= 180.0:
            raise RouteImportError(
                f"Point {i} has longitude {lon}, outside the valid range -180 to 180."
            )
        if not -90.0 <= lat <= 90.0:
            raise RouteImportError(
                f"Point {i} has latitude {lat}, outside the valid range -90 to 90. "
                "Coordinates in GeoJSON/KML must be longitude first, then latitude."
            )
        point = [float(lon), float(lat)]
        if cleaned and cleaned[-1] == point:
            continue  # drop consecutive duplicate
        cleaned.append(point)
    dropped = len(raw) - len(cleaned)
    if dropped:
        warnings.append(f"{dropped} consecutive duplicate point(s) were removed.")
    if len(raw) < MIN_POINTS:
        raise RouteImportError(
            f"The route has {len(raw)} point(s). At least {MIN_POINTS} points are required."
        )
    if len(cleaned) < MIN_POINTS:
        raise RouteImportError("The route has zero length (all points are identical).")
    return cleaned, warnings


# ----------------------------------------------------------------------------
# Parsers
# ----------------------------------------------------------------------------
def _parse_geojson(text: str) -> tuple[str | None, list]:
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RouteImportError(f"The file is not valid JSON ({exc.msg}, line {exc.lineno}).")
    if not isinstance(doc, dict) or "type" not in doc:
        raise RouteImportError("The file is not a GeoJSON object.")

    name: str | None = None
    geometries: list[dict] = []

    def collect(obj):
        nonlocal name
        t = obj.get("type")
        if t == "FeatureCollection":
            for f in obj.get("features") or []:
                collect(f)
        elif t == "Feature":
            geom = obj.get("geometry")
            if geom is None:
                return
            props = obj.get("properties") or {}
            if name is None and isinstance(props, dict) and isinstance(props.get("name"), str):
                name = props["name"].strip() or None
            collect(geom)
        elif t in ("LineString", "MultiLineString", "Point", "MultiPoint", "Polygon",
                   "MultiPolygon", "GeometryCollection"):
            geometries.append(obj)
        else:
            raise RouteImportError(f"Unsupported GeoJSON type '{t}'.")

    collect(doc)
    if not geometries:
        raise RouteImportError("The GeoJSON file contains no geometry.")
    if len(geometries) > 1:
        raise RouteImportError(
            f"The file contains {len(geometries)} geometries. Only one route "
            "(a single LineString) is supported; branches are not supported yet."
        )
    geom = geometries[0]
    gtype = geom.get("type")
    if gtype == "LineString":
        return name, geom.get("coordinates")
    if gtype == "MultiLineString":
        parts = geom.get("coordinates") or []
        if len(parts) != 1:
            raise RouteImportError(
                "MultiLineString with several parts (branches) is not supported. "
                "Provide a single LineString."
            )
        return name, parts[0]
    raise RouteImportError(f"Unsupported geometry '{gtype}'. A route must be a LineString.")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_kml(text: str) -> tuple[str | None, list]:
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise RouteImportError("KML files containing DOCTYPE/ENTITY declarations are not accepted.")
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError as exc:
        raise RouteImportError(f"The file is not valid KML/XML ({exc}).")
    if _local(root.tag) != "kml":
        raise RouteImportError("The file is not a KML document (root element is not <kml>).")

    name: str | None = None
    lines: list[str] = []
    for placemark in (e for e in root.iter() if _local(e.tag) == "Placemark"):
        pm_lines = [e for e in placemark.iter() if _local(e.tag) == "LineString"]
        if pm_lines and name is None:
            for child in placemark:
                if _local(child.tag) == "name" and (child.text or "").strip():
                    name = child.text.strip()
        for ls in pm_lines:
            for c in ls:
                if _local(c.tag) == "coordinates":
                    lines.append(c.text or "")
    if name is None:
        for e in root.iter():
            if _local(e.tag) == "name" and (e.text or "").strip():
                name = e.text.strip()
                break
    if not lines:
        raise RouteImportError("The KML file contains no LineString route.")
    if len(lines) > 1:
        raise RouteImportError(
            f"The KML file contains {len(lines)} lines. Only one route is supported; "
            "branches are not supported yet."
        )
    coords = []
    for token in lines[0].split():
        parts = token.split(",")
        if len(parts) < 2:
            raise RouteImportError(f"Invalid KML coordinate '{token}'.")
        try:
            coords.append([float(parts[0]), float(parts[1])])
        except ValueError:
            raise RouteImportError(f"Invalid KML coordinate '{token}'.")
    return name, coords


# ----------------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------------
def parse_route_file(file_name: str, data: bytes) -> ImportedRoute:
    """Parse and validate an uploaded route file. Raises RouteImportError."""
    safe_name = PurePath((file_name or "").replace("\\", "/")).name or "route"
    ext = PurePath(safe_name).suffix.lower()
    if ext not in (".geojson", ".json", ".kml"):
        raise RouteImportError(
            f"Unsupported file type '{ext or 'none'}'. Upload a .geojson, .json or .kml file."
        )
    if not data:
        raise RouteImportError("The file is empty.")
    if len(data) > MAX_ROUTE_FILE_BYTES:
        raise RouteImportError("The route file is larger than 10 MB.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RouteImportError("The file is not UTF-8 text.")

    if ext == ".kml":
        fmt = "kml"
        name, raw_coords = _parse_kml(text)
    else:
        fmt = "geojson"
        name, raw_coords = _parse_geojson(text)

    coords, warnings = validate_and_clean_coordinates(raw_coords)

    line = LineString(coords)
    if not line.is_valid or line.length == 0:
        raise RouteImportError("The route geometry is not valid.")
    if not line.is_simple:
        warnings.append("The route crosses itself. Check the alignment before inspecting.")

    # Keep the full geodesic value: the final stretch endpoint must match it exactly.
    length = route_length_m(coords)
    if length <= 0:
        raise RouteImportError("The route has zero length.")

    lons = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    return ImportedRoute(
        import_id=uuid.uuid4().hex[:12],
        file_name=safe_name,
        file_size_bytes=len(data),
        file_format=fmt,
        route_name=name or PurePath(safe_name).stem,
        point_count=len(coords),
        length_m=length,
        coordinates_lonlat=coords,
        bounds=[[min(lats), min(lons)], [max(lats), max(lons)]],
        warnings=warnings,
        imported_at_utc=format_utc_millis(datetime.now(timezone.utc)),
    )
