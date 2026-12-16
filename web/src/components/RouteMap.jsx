import { useEffect } from "react";
import { MapContainer, Polygon, Polyline, CircleMarker, Popup, Tooltip, TileLayer, ScaleControl, useMap } from "react-leaflet";
import "leaflet/dist/leaflet.css";
import { lonLatToLatLng, ringToLatLng } from "../services/api";
import { STATES, STATE_COLOUR, stateColour, stateLabel } from "../utils/states";
import { UNAVAILABLE, formatCoord, formatMetres } from "../utils/format";

// Optional: point VITE_TILE_URL at a LOCAL tile server to get a basemap offline.
// With no basemap the map still works: route, corridor and drones on a plain background.
const TILE_URL = import.meta.env.VITE_TILE_URL;

function FitToRoute({ bounds, version }) {
  const map = useMap();
  useEffect(() => {
    if (bounds) map.fitBounds(bounds, { padding: [30, 30], animate: false });
    // only re-fit when the route itself changes, not on every live update
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [version]);
  return null;
}

export default function RouteMap({ routeData, stretches, drones, height = 460 }) {
  const imported = routeData?.imported;
  const geometry = routeData?.stretches || [];
  const stateById = Object.fromEntries((stretches || []).map((s) => [s.stretch_id, s]));
  const corridors = routeData?.corridor?.features || [];
  const bounds = imported?.bounds;
  const version = routeData?.config?.route_id ? `${routeData.config.route_id}-${routeData.generated_at_utc}` : imported?.import_id;

  return (
    <div className="map-wrap" style={{ minHeight: height }}>
      <MapContainer bounds={bounds || [[19.4, 72.7], [19.5, 72.9]]} className="map-canvas"
                    zoomSnap={0.25} attributionControl={false}>
        {TILE_URL && <TileLayer url={TILE_URL} />}
        <ScaleControl metric imperial={false} />
        <FitToRoute bounds={bounds} version={version} />

        {/* imported route, shown before stretches exist */}
        {imported && !geometry.length && (
          <Polyline positions={imported.coordinates_lonlat.map(lonLatToLatLng)} pathOptions={{ color: STATE_COLOUR.planned, weight: 4 }} />
        )}

        {corridors.map((f) => {
          const st = stateById[f.properties.stretch_id];
          return (
            <Polygon key={`c${f.properties.stretch_id}`} positions={ringToLatLng(f.geometry.coordinates[0])}
                     pathOptions={{ color: stateColour(st?.state), weight: 1, fillOpacity: 0.18 }} interactive={false} />
          );
        })}

        {geometry.map((g) => {
          const st = stateById[g.stretch_id];
          const state = st?.state || g.state;
          return (
            <Polyline key={g.stretch_id} positions={g.centreline_points} pathOptions={{ color: stateColour(state), weight: 5 }}>
              <Popup>
                <strong>Stretch {g.stretch_id}</strong><br />
                {stateLabel(state)}<br />
                Chainage {formatMetres(g.start_chainage_m)} to {formatMetres(g.end_chainage_m)}<br />
                {st && <>Railway km {st.start_km_label} to {st.end_km_label}<br />Drone {st.drone_id || UNAVAILABLE}, trip {st.trip ?? UNAVAILABLE}</>}
              </Popup>
            </Polyline>
          );
        })}

        {(drones || []).filter((d) => d.latitude != null && d.longitude != null).map((d) => (
          <CircleMarker key={d.drone_id} center={[d.latitude, d.longitude]} radius={8}
                        pathOptions={{ color: "#fff", weight: 2, fillColor: "#0B1626", fillOpacity: 1,
                                       dashArray: d.position_freshness === "current" ? undefined : "3 3" }}>
            <Tooltip direction="top" permanent={false}>
              {d.name || d.drone_id}: position {d.position_freshness}
            </Tooltip>
            <Popup>
              <strong>{d.name || d.drone_id}</strong><br />
              {formatCoord(d.latitude)}, {formatCoord(d.longitude)}<br />
              Position freshness: {d.position_freshness}<br />Communication: {d.heartbeat_freshness}
            </Popup>
          </CircleMarker>
        ))}
      </MapContainer>
      {!imported && <div className="map-empty">No route yet. Import a route or load the demo route.</div>}
      <div className="map-legend" aria-label="Map legend">
        <span className="map-legend-heading">Ledger states</span>
        <div className="map-legend-items">
          {STATES.map((state) => (
            <span className="map-legend-item" key={state}>
              <i style={{ background: stateColour(state) }} aria-hidden="true" />{stateLabel(state)}
            </span>
          ))}
          <span className="map-legend-item"><i className="map-drone-key" aria-hidden="true" />Drone position</span>
        </div>
      </div>
    </div>
  );
}
