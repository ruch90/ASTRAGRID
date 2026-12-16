import { UNAVAILABLE, formatLocalTime } from "../utils/format";

export default function EventFeed({ events }) {
  if (!events?.length) {
    return <div className="notice notice-empty"><strong>No events yet</strong><p>Events from the ledger will appear here.</p></div>;
  }
  return (
    <ol className="events">
      {events.map((e) => (
        <li key={e.event_id}>
          <div className="event-time">{formatLocalTime(e.timestamp_utc)}</div>
          <div>
            <div>{e.description}</div>
            <div className="muted small">
              {e.event_type.replace(/_/g, " ")} - drone {e.drone_id ?? UNAVAILABLE} - stretch {e.stretch_id ?? UNAVAILABLE}
            </div>
          </div>
        </li>
      ))}
    </ol>
  );
}
