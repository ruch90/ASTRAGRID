import {
  FRESHNESS_LABEL, UNAVAILABLE, formatAge, formatCoord, formatLocalTime, isMissing, orUnavailable,
} from "../utils/format";

// Communication (heartbeat) freshness and GPS position freshness are shown
// separately. A fresh heartbeat never makes an old position look current.
function Fresh({ kind, level, age, utc }) {
  return (
    <div className="fresh-row">
      <span className={`chip chip-${level}`}>{FRESHNESS_LABEL[level] || UNAVAILABLE}</span>
      <span>{kind}: {formatAge(age)}</span>
      <span className="muted small">{formatLocalTime(utc)}</span>
    </div>
  );
}

export default function DronePanel({ drones }) {
  if (!drones?.length) return <div className="notice notice-empty"><strong>No drones reported</strong><p>The ledger has not listed any drones yet.</p></div>;
  return (
    <div className="drone-list">
      {drones.map((d) => (
        <article className="drone" key={d.drone_id} aria-label={`Drone ${d.drone_id}`}>
          <header>
            <h3>{orUnavailable(d.name)}</h3>
            <span className="muted">{d.drone_id}</span>
          </header>
          <dl>
            <dt>Battery</dt><dd>{isMissing(d.battery_percent) ? UNAVAILABLE : `${d.battery_percent}%`}</dd>
            <dt>Communication health</dt><dd>{orUnavailable(d.comm_health)}</dd>
            <dt>Flight mode</dt><dd>{orUnavailable(d.flight_mode)}</dd>
            <dt>Latitude</dt><dd>{formatCoord(d.latitude)}</dd>
            <dt>Longitude</dt><dd>{formatCoord(d.longitude)}</dd>
            <dt>Altitude</dt><dd>{isMissing(d.altitude_m) ? UNAVAILABLE : `${d.altitude_m} m`}</dd>
          </dl>
          <Fresh kind="Last communication" level={d.heartbeat_freshness} age={d.heartbeat_age_s} utc={d.last_heartbeat_utc} />
          <Fresh kind="Last known position" level={d.position_freshness} age={d.position_age_s} utc={d.position_timestamp_utc} />
        </article>
      ))}
    </div>
  );
}
