"""F2 - Chainage and stretch generation.

Rules (agreed):
- Internal chainage starts at exactly 0.0 m. The real railway kilometre marker is
  stored separately as ``start_chainage_km``.
- stretch_id starts at 1 and increases along the route.
- end_chainage_m of one stretch is COPIED into the next stretch's start_chainage_m.
- The last stretch may be shorter.
- width_m is the TOTAL corridor width centred on the centreline.
- centreline_points are [latitude, longitude] (GeoJSON order is flipped here).
"""
from __future__ import annotations

import hashlib
import math
from bisect import bisect_right

import geopandas as gpd
from pyproj import Transformer
from shapely.geometry import LineString

from .route_service import GEOD, cumulative_distances_m
from .schemas import ImportedRoute, RouteConfig, StretchRecord

MAX_STRETCHES = 20000


class StretchConfigError(ValueError):
    """Raised for invalid operator input. Message is shown to the operator."""


def _validate_config(route_name: str, start_km: float, stretch_len: float, width: float) -> str:
    name = (route_name or "").strip()
    if not name:
        raise StretchConfigError("Route name is required.")
    for label, v in (("Starting kilometre marker", start_km),
                     ("Stretch length", stretch_len), ("Corridor width", width)):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise StretchConfigError(f"{label} must be a number.")
    if start_km < 0:
        raise StretchConfigError("Starting kilometre marker cannot be negative.")
    if stretch_len <= 0:
        raise StretchConfigError("Stretch length must be greater than 0 metres.")
    if width <= 0:
        raise StretchConfigError("Corridor width must be greater than 0 metres.")
    return name


class _GeodesicPath:
    """Walks a lon/lat polyline by geodesic distance from its first point."""

    def __init__(self, coords_lonlat: list[list[float]]):
        self.coords = coords_lonlat
        self.cum = cumulative_distances_m(coords_lonlat)
        self.azimuths = [
            GEOD.inv(a[0], a[1], b[0], b[1])[0] for a, b in zip(coords_lonlat, coords_lonlat[1:])
        ]

    @property
    def total(self) -> float:
        return self.cum[-1]

    def point_at(self, d: float) -> list[float]:
        """[lon, lat] at distance d metres from the start."""
        if d <= 0:
            return list(self.coords[0])
        if d >= self.cum[-1]:
            return list(self.coords[-1])
        i = bisect_right(self.cum, d) - 1
        offset = d - self.cum[i]
        if offset == 0:
            return list(self.coords[i])
        lon, lat, _ = GEOD.fwd(self.coords[i][0], self.coords[i][1], self.azimuths[i], offset)
        return [lon, lat]

    def points_between(self, start_m: float, end_m: float) -> list[list[float]]:
        """[lon, lat] points: start, interior original vertices, end."""
        pts = [self.point_at(start_m)]
        for k, dist in enumerate(self.cum):
            if start_m < dist < end_m:
                pts.append(list(self.coords[k]))
        pts.append(self.point_at(end_m))
        return pts


def _lonlat_to_latlon(pts: list[list[float]]) -> list[list[float]]:
    """GeoJSON/Shapely [lon, lat]  ->  contract [lat, lon]."""
    # Do not round: the terminal route coordinates and shared boundaries must
    # retain their exact source/calculated values.
    return [[lat, lon] for lon, lat in pts]


def _make_route_id(name: str, coords: list[list[float]]) -> str:
    h = hashlib.sha256(f"{name}|{coords!r}".encode("utf-8")).hexdigest()
    return f"route-{h[:10]}"


def generate_stretches(
    route: ImportedRoute,
    route_name: str,
    start_chainage_km: float,
    stretch_length_m: float,
    width_m: float,
) -> tuple[RouteConfig, list[StretchRecord]]:
    name = _validate_config(route_name, start_chainage_km, stretch_length_m, width_m)
    path = _GeodesicPath(route.coordinates_lonlat)
    total = path.total
    count = max(1, math.ceil(total / stretch_length_m))
    # Avoid a microscopic zero-like last stretch when floating point division
    # puts an otherwise exact multiple just above its integer boundary. Folding
    # that residual into the previous stretch remains within the P6 tolerance.
    if count > 1 and total - (count - 1) * stretch_length_m <= 1e-6:
        count -= 1
    if count > MAX_STRETCHES:
        raise StretchConfigError(
            f"That would create {count} stretches (maximum {MAX_STRETCHES}). "
            "Use a longer stretch length."
        )

    stretches: list[StretchRecord] = []
    prev_end = 0.0
    for idx in range(1, count + 1):
        start = prev_end  # copied, never recomputed -> exact continuity
        end = total if idx == count else idx * stretch_length_m
        points = path.points_between(start, end)
        stretches.append(
            StretchRecord(
                stretch_id=idx,
                start_chainage_m=start,
                end_chainage_m=end,
                centreline_points=_lonlat_to_latlon(points),
                width_m=float(width_m),
                state="planned",
                drone_id=None,
                trip=None,
            )
        )
        prev_end = end

    if stretches[0].start_chainage_m != 0.0:
        raise RuntimeError("P6 contract failed: first stretch must start at exactly 0 metres.")
    if stretches[-1].end_chainage_m != total:
        raise RuntimeError("P6 contract failed: final stretch endpoint must equal route length exactly.")
    for i, stretch in enumerate(stretches):
        length = stretch.end_chainage_m - stretch.start_chainage_m
        is_full = i < len(stretches) - 1 or abs(length - stretch_length_m) <= 1e-6
        if is_full and abs(length - stretch_length_m) > 1e-6:
            raise RuntimeError("P6 contract failed: full stretch length exceeds 0.000001 m tolerance.")
        if stretch.width_m != float(width_m):
            raise RuntimeError("P6 contract failed: stretch width must exactly equal route width.")
        if i and stretch.start_chainage_m != stretches[i - 1].end_chainage_m:
            raise RuntimeError("P6 contract failed: adjacent stretch boundaries differ.")

    config = RouteConfig(
        route_id=_make_route_id(name, route.coordinates_lonlat),
        route_name=name,
        start_chainage_km=float(start_chainage_km),
        total_length_m=total,
        stretch_length_m=float(stretch_length_m),
        width_m=float(width_m),
    )
    return config, stretches


# ----------------------------------------------------------------------------
# Display helpers
# ----------------------------------------------------------------------------
def km_marker(start_chainage_km: float, chainage_m: float) -> float:
    """Actual railway kilometre marker at an internal chainage."""
    return round(start_chainage_km + chainage_m / 1000.0, 6)


def format_km(km: float) -> str:
    """Railway style marker, e.g. 123.4 -> '123+400'."""
    whole = int(math.floor(km + 1e-9))
    metres = round((km - whole) * 1000)
    if metres == 1000:
        whole, metres = whole + 1, 0
    return f"{whole}+{metres:03d}"


def stretch_table(config: RouteConfig, stretches: list[StretchRecord]) -> list[dict]:
    rows = []
    for s in stretches:
        sk = km_marker(config.start_chainage_km, s.start_chainage_m)
        ek = km_marker(config.start_chainage_km, s.end_chainage_m)
        rows.append({
            "stretch_id": s.stretch_id,
            "start_chainage_m": s.start_chainage_m,
            "end_chainage_m": s.end_chainage_m,
            "start_km": sk,
            "end_km": ek,
            "start_km_label": format_km(sk),
            "end_km_label": format_km(ek),
            "length_m": round(s.end_chainage_m - s.start_chainage_m, 3),
            "state": s.state,
        })
    return rows


# ----------------------------------------------------------------------------
# Corridor geometry (for visualisation)
# ----------------------------------------------------------------------------
def _utm_epsg(lon: float, lat: float) -> int:
    zone = int((lon + 180) // 6) + 1
    return (32600 if lat >= 0 else 32700) + min(max(zone, 1), 60)


def corridor_geodataframe(stretches: list[StretchRecord], width_m: float) -> gpd.GeoDataFrame:
    """One polygon per stretch: centreline buffered by width_m / 2 (flat ends).

    Built in a local UTM projection (metres) and returned in EPSG:4326.
    """
    first = stretches[0].centreline_points[0]  # [lat, lon]
    epsg = _utm_epsg(first[1], first[0])
    to_utm = Transformer.from_crs(4326, epsg, always_xy=True)
    lines = []
    for s in stretches:
        xs, ys = to_utm.transform(
            [p[1] for p in s.centreline_points], [p[0] for p in s.centreline_points]
        )
        lines.append(LineString(list(zip(xs, ys))))
    gdf = gpd.GeoDataFrame(
        {"stretch_id": [s.stretch_id for s in stretches]},
        geometry=gpd.GeoSeries(lines, crs=epsg).buffer(width_m / 2.0, cap_style="flat"),
        crs=epsg,
    )
    return gdf


def corridor_geojson(stretches: list[StretchRecord], width_m: float) -> dict:
    gdf = corridor_geodataframe(stretches, width_m).to_crs(4326)
    features = []
    for sid, geom in zip(gdf["stretch_id"], gdf.geometry):
        features.append({
            "type": "Feature",
            "properties": {"stretch_id": int(sid)},
            "geometry": geom.__geo_interface__,
        })
    return {"type": "FeatureCollection", "features": features}
