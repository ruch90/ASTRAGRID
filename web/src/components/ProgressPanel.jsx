import { STATES, stateColour, stateLabel } from "../utils/states";
import { formatKm, formatMetres } from "../utils/format";

export default function ProgressPanel({ totals, stretches }) {
  const total = totals.total_route_m || 1;
  return (
    <div>
      <p className="progress-line">
        <strong>{formatKm(totals.confirmed_m)}</strong> confirmed of <strong>{formatKm(totals.total_route_m)}</strong>
        <span className="progress-pct"> {totals.progress_percent}%</span>
      </p>
      {/* One segment per stretch, sized by length, like a track diagram */}
      <div className="ribbon" role="img" aria-label={`${totals.progress_percent}% of the route is confirmed`}>
        {stretches.map((s) => (
          <span key={s.stretch_id} className="ribbon-seg"
                style={{ width: `${(s.length_m / total) * 100}%`, background: stateColour(s.state) }}
                title={`Stretch ${s.stretch_id}: ${stateLabel(s.state)}`} />
        ))}
      </div>
      <table className="table compact">
        <thead><tr><th>State</th><th className="num">Stretches</th><th className="num">Distance</th></tr></thead>
        <tbody>
          {STATES.map((st) => (
            <tr key={st}>
              <td><span className="badge"><span className="badge-dot" style={{ background: stateColour(st) }} />{stateLabel(st)}</span></td>
              <td className="num">{totals.by_state[st].count}</td>
              <td className="num">{formatMetres(totals.by_state[st].length_m)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
