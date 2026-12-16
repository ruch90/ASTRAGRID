import { useState } from "react";
import { DemoBanner, Empty, ErrorBox } from "../components/StatusViews";
import { errorMessage } from "../services/api";

const REPORTS = [
  ["pdf", "PDF proof report", "Route details, distance summary, coloured map, stretch table and event timeline."],
  ["csv", "CSV table", "One row per stretch. Opens in Excel and other spreadsheet software."],
  ["geojson", "GeoJSON map", "Stretch lines with state and chainage, for GIS tools."],
  ["kml", "KML map", "Coloured stretches for Google Earth and similar viewers."],
];

export default function Reports({ api, snapshot, onNavigate }) {
  const [busy, setBusy] = useState("");
  const [msg, setMsg] = useState(null);
  const [error, setError] = useState(null);
  const ready = (snapshot?.stretches?.length || 0) > 0;

  const download = async (fmt) => {
    setBusy(fmt); setError(null); setMsg(null);
    try { setMsg(`Saved ${await api.downloadReport(fmt)}`); }
    catch (e) {
      // blob error bodies need decoding
      let text = errorMessage(e);
      try { const j = JSON.parse(await e.response.data.text()); text = j.detail?.message || text; } catch { /* keep text */ }
      setError(text);
    } finally { setBusy(""); }
  };

  return (
    <div className="page">
      <h1>Reports</h1>
      <p className="lead">Download the inspection proof for the current route. States come from the ledger; reports never decide them.</p>
      <DemoBanner ledger={snapshot?.ledger} />
      {!ready && (
        <Empty title="No stretches to report" action={<button className="btn primary" onClick={() => onNavigate("route")}>Go to route import</button>}>
          Generate stretches first.
        </Empty>
      )}
      {error && <ErrorBox title="Report failed" message={error} />}
      {msg && <div className="notice" role="status">{msg}</div>}
      <div className="grid-reports">
        {REPORTS.map(([fmt, title, text]) => (
          <section className="panel" key={fmt}>
            <h2 className="panel-title">{title}</h2>
            <p className="muted">{text}</p>
            <button className="btn primary" disabled={!ready || !!busy} onClick={() => download(fmt)}>
              {busy === fmt ? "Preparing..." : `Download ${fmt.toUpperCase()}`}
            </button>
          </section>
        ))}
      </div>
    </div>
  );
}
