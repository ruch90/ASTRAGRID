import { useCallback, useEffect, useState } from "react";
import { Empty, ErrorBox, Loading } from "../components/StatusViews";
import { errorMessage } from "../services/api";
import { UNAVAILABLE, formatBytes, formatCoord, formatLocalTime, orUnavailable } from "../utils/format";

const STATUS = {
  complete: "Complete", partial: "Partial", no_metadata: "No metadata",
  reader_unavailable: "Reader unavailable",
};

export default function EvidenceImport({ api }) {
  const [records, setRecords] = useState(null);
  const [files, setFiles] = useState([]);
  const [droneId, setDroneId] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [result, setResult] = useState(null);

  const load = useCallback(() => api.listEvidence().then(setRecords).catch((e) => setError(errorMessage(e))), [api]);
  useEffect(() => { load(); }, [load]);

  const submit = async () => {
    setBusy(true); setError(null); setResult(null);
    const parsedDroneId = droneId.trim() === "" ? null : Number(droneId);
    if (parsedDroneId !== null && (!Number.isInteger(parsedDroneId) || parsedDroneId < 1 || parsedDroneId > 255)) {
      setError("Drone ID must be an integer from 1 to 255, or left blank.");
      setBusy(false);
      return;
    }
    try { setResult(await api.importEvidence(files, parsedDroneId)); setFiles([]); await load(); }
    catch (e) {
      const rej = e?.response?.data?.detail?.rejected;
      setResult(rej ? { accepted: [], rejected: rej } : null);
      setError(errorMessage(e));
    } finally { setBusy(false); }
  };

  return (
    <div className="page">
      <h1>Photo and video import</h1>
      <p className="lead">Import evidence files and read the metadata they carry. Files are not analysed and are not matched to trips here.</p>

      <section className="panel">
        <div className="row wrap">
          <input type="file" multiple accept=".jpg,.jpeg,.png,.mp4,.mov" aria-label="Evidence files"
                 onChange={(e) => setFiles([...e.target.files])} />
          <label className="field inline">Drone ID (optional)
            <input type="number" step="1" min="1" max="255" value={droneId} onChange={(e) => setDroneId(e.target.value)} placeholder="MAVLink system ID" />
          </label>
          <button className="btn primary" disabled={!files.length || busy} onClick={submit}>
            {busy ? "Importing..." : `Import ${files.length || ""} file${files.length === 1 ? "" : "s"}`}
          </button>
        </div>
        <p className="muted small">JPG, JPEG, PNG up to 50 MB; MP4, MOV up to 1 GB. Original files are kept unchanged.</p>
        {error && <ErrorBox title="Import problem" message={error} />}
        {result && (
          <div className="notice" role="status">
            Imported {result.accepted.length} file(s){result.rejected.length ? `, rejected ${result.rejected.length}` : ""}.
            {result.rejected.map((r) => <p key={r.filename} className="small">{r.filename}: {r.error}</p>)}
          </div>
        )}
      </section>

      <section className="panel">
        <h2 className="panel-title">Imported evidence</h2>
        {!records ? <Loading /> : records.length === 0 ? (
          <Empty title="Nothing imported yet">Choose photos or videos above.</Empty>
        ) : (
          <div className="table-scroll">
            <table className="table">
              <thead>
                <tr><th>File</th><th>Type</th><th>Captured (local)</th><th>Latitude</th><th>Longitude</th><th>Camera</th>
                    <th className="num">Size</th><th>Drone</th><th>Source</th><th>Imported (local)</th><th>Metadata</th></tr>
              </thead>
              <tbody>
                {records.map((r) => (
                  <tr key={r.evidence_id}>
                    <td>{r.original_filename}{r.is_sample && <span className="tag">demo</span>}
                      <details><summary>Details</summary>
                        <dl className="kv small">
                          <dt>Evidence ID</dt><dd>{r.evidence_id}</dd>
                          <dt>Capture time (UTC)</dt><dd>{orUnavailable(r.capture_timestamp_utc)}</dd>
                          <dt>Raw camera time</dt><dd>{orUnavailable(r.capture_time_raw)}</dd>
                          <dt>Time basis</dt><dd>{orUnavailable(r.timestamp_basis)}</dd>
                          <dt>Drone ID source</dt><dd>{orUnavailable(r.drone_id_source)}</dd>
                          <dt>SHA-256</dt><dd className="break">{orUnavailable(r.sha256)}</dd>
                          <dt>Notes</dt><dd>{(r.metadata_warnings || []).join(" ") || "None"}</dd>
                        </dl>
                      </details></td>
                    <td>{r.evidence_type}</td>
                    <td>{formatLocalTime(r.capture_timestamp_utc)}</td>
                    <td>{formatCoord(r.latitude)}</td><td>{formatCoord(r.longitude)}</td>
                    <td>{orUnavailable(r.camera_model)}</td>
                    <td className="num">{formatBytes(r.file_size_bytes)}</td>
                    <td>{orUnavailable(r.drone_id)}</td>
                    <td>{r.evidence_source}</td>
                    <td>{formatLocalTime(r.import_timestamp_utc)}</td>
                    <td><span className={`chip chip-${r.validation_status}`}>{STATUS[r.validation_status] || UNAVAILABLE}</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
