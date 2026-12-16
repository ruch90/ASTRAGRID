import { useState } from "react";
import { DEFAULT_BASE } from "../services/api";

export default function ConnectServer({ server, base, onConnect }) {
  const [value, setValue] = useState(base);
  const ok = server.state === "connected";
  const info = server.info;
  return (
    <div className="page">
      <h1>Server connection</h1>
      <p className="lead">The screens talk to a small local server (FastAPI) running on this computer. Everything works offline.</p>

      <section className="panel">
        <div className={`status-line ${ok ? "ok" : server.state === "checking" ? "wait" : "bad"}`} role="status">
          <span className="dot" aria-hidden="true" />
          {ok ? "Connected to the local server" : server.state === "checking" ? "Checking the server..." : "Not connected"}
        </div>
        {!ok && server.state !== "checking" && (
          <div className="notice notice-error">
            <strong>The server did not answer.</strong>
            <p>{server.error}</p>
            <p>Start it in a PowerShell window from the project folder:</p>
            <pre>python -m uvicorn app.route_report.server:app --host 127.0.0.1 --port 8000</pre>
          </div>
        )}
        <label className="field">Server address
          <input value={value} onChange={(e) => setValue(e.target.value)} spellCheck={false} />
        </label>
        <div className="row">
          <button className="btn primary" onClick={() => onConnect(value)}>Connect</button>
          <button className="btn" onClick={() => { setValue(DEFAULT_BASE); onConnect(DEFAULT_BASE); }}>Use default ({DEFAULT_BASE})</button>
        </div>
      </section>

      {ok && info && (
        <section className="panel">
          <h2>Server details</h2>
          <dl className="kv">
            <dt>Service</dt><dd>{info.service} v{info.version}</dd>
            <dt>Ledger source</dt><dd>{info.ledger_provider.name}{info.ledger_provider.is_simulated ? " (demo data)" : ""}</dd>
            <dt>Video metadata (ffprobe)</dt><dd>{info.ffprobe_available ? "Installed" : "Not installed - video metadata will be unavailable"}</dd>
            <dt>Server time (UTC)</dt><dd>{info.time_utc}</dd>
          </dl>
        </section>
      )}
    </div>
  );
}
