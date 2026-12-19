import { UNAVAILABLE } from "../utils/format";

export default function SimulatedEvidenceFeed({ records }) {
  if (!records?.length) {
    return <div className="notice notice-empty"><strong>No simulated evidence records</strong></div>;
  }
  return (
    <>
      <div className="notice notice-empty">
        <strong>Fixture metadata only.</strong> These records are not media files, Brain events,
        or authoritative evidence associations. Source timestamps are shown raw and are not used
        as heartbeat or GPS freshness.
      </div>
      <ol className="events">
        {records.map((record) => (
          <li key={record.record_id}>
            <div className="event-time">Raw source time: {record.source_timestamp_raw}</div>
            <div>
              <div>{record.evidence_type.replace(/_/g, " ")}</div>
              <div className="muted small">
                simulated · drone {record.drone_id} · source {record.source}
                {record.file ? ` · ${record.file}` : ""}
                {record.waypoint !== null && record.waypoint !== undefined ? ` · waypoint ${record.waypoint}` : ""}
                {record.duration_s !== null && record.duration_s !== undefined ? ` · ${record.duration_s}s` : ""}
                {record.latitude === null || record.longitude === null ? ` · position ${UNAVAILABLE}` : ""}
              </div>
            </div>
          </li>
        ))}
      </ol>
    </>
  );
}
