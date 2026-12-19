import { useEffect, useState } from "react";
import StateBadge from "../components/StateBadge";
import RouteMap from "../components/RouteMap";
import { DemoBanner, ErrorBox } from "../components/StatusViews";
import { errorMessage } from "../services/api";
import { formatBytes, formatKm, formatMetres } from "../utils/format";

export default function RouteImport({ api, routeData, snapshot, onChanged }) {
  const [file, setFile] = useState(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState(null);
  const [form, setForm] = useState({ route_name: "", start_chainage_km: "0", stretch_length_m: "500", width_m: "30" });

  const imported = routeData?.imported;
  useEffect(() => {
    const c = routeData?.config;
    if (c) {
      setForm({ route_name: c.route_name, start_chainage_km: String(c.start_chainage_km),
                stretch_length_m: String(c.stretch_length_m), width_m: String(c.width_m) });
    } else if (imported) {
      setForm((f) => ({ ...f, route_name: imported.route_name }));
    }
  }, [imported?.import_id, routeData?.generated_at_utc]); // eslint-disable-line react-hooks/exhaustive-deps

  const run = async (label, fn) => {
    setBusy(label); setError(null);
    try { await fn(); await onChanged(); } catch (e) { setError(errorMessage(e)); } finally { setBusy(""); }
  };

  const stateOf = Object.fromEntries((snapshot?.stretches || []).map((s) => [s.stretch_id, s.state]));
  const set = (k) => (e) => setForm({ ...form, [k]: e.target.value });
  const num = (v) => (v.trim() === "" ? NaN : Number(v));
  const rows = routeData?.stretch_table || [];
  const cfg = routeData?.config;

  return (
    <div className="page">
      <h1>Route and stretches</h1>
      <p className="lead">Import a route file, then split it into stretches.</p>
      <DemoBanner ledger={snapshot?.ledger} telemetrySource={snapshot?.telemetry_source || (snapshot?.ledger?.is_simulated ? "simulated" : "unavailable")} />

      <section className="panel">
        <h2 className="panel-title">1. Import route</h2>
        <div className="row wrap">
          <input type="file" accept=".geojson,.json,.kml" aria-label="Route file" onChange={(e) => setFile(e.target.files[0] || null)} />
          <button className="btn primary" disabled={!file || !!busy} onClick={() => run("upload", () => api.uploadRoute(file))}>
            {busy === "upload" ? "Importing..." : "Import route"}
          </button>
          <button className="btn" disabled={!!busy} onClick={() => run("demo", () => api.loadDemo())}>
            {busy === "demo" ? "Loading..." : "Load demo route (fictional)"}
          </button>
        </div>
        <p className="muted small">Accepted: GeoJSON or KML containing one LineString. Branches are not supported yet.</p>
        {error && <ErrorBox title="Could not complete that" message={error} />}

        {imported && (
          <dl className="kv">
            <dt>Route name</dt><dd>{imported.route_name}</dd>
            <dt>Route length</dt><dd>{formatMetres(imported.length_m)} ({formatKm(imported.length_m)})</dd>
            <dt>Points</dt><dd>{imported.point_count}</dd>
            <dt>File</dt><dd>{imported.file_name} - {imported.file_format.toUpperCase()} - {formatBytes(imported.file_size_bytes)}</dd>
            {imported.warnings.length > 0 && (<><dt>Warnings</dt><dd>{imported.warnings.join(" ")}</dd></>)}
          </dl>
        )}
      </section>

      {imported && (
        <>
          <section className="panel">
            <h2 className="panel-title">2. Generate stretches</h2>
            <div className="form-grid">
              <label className="field">Route name<input value={form.route_name} onChange={set("route_name")} /></label>
              <label className="field">Starting railway kilometre marker (km)
                <input type="number" step="any" min="0" value={form.start_chainage_km} onChange={set("start_chainage_km")} /></label>
              <label className="field">Stretch length (m)
                <input type="number" step="any" min="1" value={form.stretch_length_m} onChange={set("stretch_length_m")} /></label>
              <label className="field">Total corridor width (m)
                <input type="number" step="any" min="1" value={form.width_m} onChange={set("width_m")} /></label>
            </div>
            <button className="btn primary" disabled={!!busy} onClick={() => run("gen", () => api.generateStretches({
              route_name: form.route_name, start_chainage_km: num(form.start_chainage_km),
              stretch_length_m: num(form.stretch_length_m), width_m: num(form.width_m) }))}>
              {busy === "gen" ? "Generating..." : "Generate stretches"}
            </button>
            <p className="muted small">Internal chainage always starts at 0 m. The kilometre marker is the real railway marker at the start of the route. Width is the total corridor width, centred on the line.</p>
          </section>

          <section className="panel flush">
            <h2 className="panel-title">Route preview</h2>
            <RouteMap routeData={routeData} stretches={snapshot?.stretches} drones={[]} height={340} />
          </section>
        </>
      )}

      {cfg && rows.length > 0 && (
        <section className="panel">
          <h2 className="panel-title">3. Stretches</h2>
          <p><strong>{rows.length}</strong> stretches covering <strong>{formatMetres(cfg.total_length_m)}</strong> ({formatKm(cfg.total_length_m)}), starting at km {cfg.start_chainage_km}.</p>
          <div className="table-scroll">
            <table className="table">
              <thead>
                <tr><th>Stretch</th><th className="num">Start (m)</th><th className="num">End (m)</th><th>Start km</th><th>End km</th><th className="num">Length (m)</th><th>Status</th></tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.stretch_id}>
                    <td>{r.stretch_id}</td>
                    <td className="num">{r.start_chainage_m.toFixed(1)}</td>
                    <td className="num">{r.end_chainage_m.toFixed(1)}</td>
                    <td>{r.start_km_label}</td><td>{r.end_km_label}</td>
                    <td className="num">{r.length_m.toFixed(1)}</td>
                    <td><StateBadge state={stateOf[r.stretch_id] || r.state} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="muted small">Status is read from the ledger; this screen never changes it. Km labels read kilometre+metres (123+400 = km 123.400).</p>
        </section>
      )}
    </div>
  );
}
