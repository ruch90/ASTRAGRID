import { formatKm, formatMetres } from "../utils/format";

export default function OverviewStrip({ totals }) {
  const items = [
    ["Total route distance", formatKm(totals.total_route_m), formatMetres(totals.total_route_m)],
    ["Confirmed distance", formatKm(totals.confirmed_m), `${totals.progress_percent}% of route`],
    ["Planned distance", formatKm(totals.planned_m), "state: planned"],
    ["Not-sure distance", formatKm(totals.not_sure_m), "needs a decision"],
    ["Re-fly distance", formatKm(totals.refly_m), "state: refly needed"],
    ["Total stretches", String(totals.total_stretches), "along the route"],
    ["Drones", String(totals.drone_count), "reported by the ledger"],
  ];
  return (
    <section className="strip" aria-label="Overview">
      {items.map(([label, value, note]) => (
        <div className="strip-item" key={label}>
          <div className="strip-label">{label}</div>
          <div className="strip-value">{value}</div>
          <div className="strip-note">{note}</div>
        </div>
      ))}
    </section>
  );
}
