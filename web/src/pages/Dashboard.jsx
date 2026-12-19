import RouteMap from "../components/RouteMap";
import OverviewStrip from "../components/OverviewStrip";
import DronePanel from "../components/DronePanel";
import EventFeed from "../components/EventFeed";
import SimulatedEvidenceFeed from "../components/SimulatedEvidenceFeed";
import ProgressPanel from "../components/ProgressPanel";
import { DemoBanner, Empty, ErrorBox, Loading } from "../components/StatusViews";
import { errorMessage } from "../services/api";

const LINK = { live: "Live updates", polling: "Updating every 5 s", connecting: "Connecting", error: "Offline" };

export default function Dashboard({ snapshot, error, link, routeData, onRefresh, onNavigate }) {
  if (!snapshot && !error) return <div className="page"><h1>Dashboard</h1><Loading text="Loading dashboard..." /></div>;
  if (!snapshot) return <div className="page"><h1>Dashboard</h1><ErrorBox title="Dashboard unavailable" message={errorMessage(error)} onRetry={onRefresh} /></div>;

  const telemetrySource = snapshot.telemetry_source || (snapshot.ledger.is_simulated ? "simulated" : "unavailable");
  const hasStretches = snapshot.stretches.length > 0;
  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Dashboard</h1>
          <p className="lead">{snapshot.route ? `${snapshot.route.route_name} - starts at km ${snapshot.route.start_chainage_km}` : "No route generated yet"}</p>
        </div>
        <div className="row">
          <span className="muted small">{LINK[link]}</span>
          <button className="btn" onClick={onRefresh}>Refresh</button>
        </div>
      </div>

      <DemoBanner ledger={snapshot.ledger} telemetrySource={telemetrySource} />
      {error && <ErrorBox title="Latest update failed" message={errorMessage(error)} />}
      {snapshot.ledger.unmatched_stretch_ids.length > 0 && (
        <div className="notice">The ledger lists stretch IDs that are not on this route: {snapshot.ledger.unmatched_stretch_ids.join(", ")}.</div>
      )}

      <OverviewStrip totals={snapshot.totals} />

      {!hasStretches && (
        <Empty title="No stretches yet" action={<button className="btn primary" onClick={() => onNavigate("route")}>Go to route import</button>}>
          Import a route and generate stretches to see them on the map.
        </Empty>
      )}

      <div className="grid-main">
        <section className="panel flush">
          <h2 className="panel-title">Route map</h2>
          <RouteMap routeData={routeData} stretches={snapshot.stretches} drones={snapshot.drones} />
        </section>
        <section className="panel">
          <h2 className="panel-title">Drone health · {telemetrySource === "live" ? "LIVE" : telemetrySource === "simulated" ? "SIMULATED" : "UNAVAILABLE"}</h2>
          <DronePanel drones={snapshot.drones} />
        </section>
      </div>

      <div className="grid-two">
        <section className="panel">
          <h2 className="panel-title">Route progress</h2>
          {hasStretches ? <ProgressPanel totals={snapshot.totals} stretches={snapshot.stretches} /> : <p className="muted">Waiting for stretches.</p>}
        </section>
        <section className="panel">
          <h2 className="panel-title">Operational events</h2>
          <EventFeed events={snapshot.events} />
        </section>
        {snapshot.ledger.source === "offline_feed" && (
          <section className="panel">
            <h2 className="panel-title">Simulated evidence metadata</h2>
            <SimulatedEvidenceFeed records={snapshot.simulated_evidence} />
          </section>
        )}
      </div>
    </div>
  );
}
