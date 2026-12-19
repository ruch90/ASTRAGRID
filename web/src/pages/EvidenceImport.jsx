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
  const [brainBusyId, setBrainBusyId] = useState(null);
  const [brainRecords, setBrainRecords] = useState({});
  const [brainEvidence, setBrainEvidence] = useState(null);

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

  const submitToBrain = async (record) => {
    setBrainBusyId(record.evidence_id); setError(null);
    try {
      const submitted = await api.submitEvidenceToBrain(record.evidence_id);
      let readback = submitted.authoritative_record;
      if (!readback) readback = (await api.getBrainEvidence(record.evidence_id)).authoritative_record;
      setBrainRecords((current) => ({ ...current, [record.evidence_id]: readback }));
      await load();
    } catch (e) { setError(errorMessage(e)); }
    finally { setBrainBusyId(null); }
  };

  const refreshBrainRecord = async (record) => {
    setBrainBusyId(record.evidence_id); setError(null);
    try {
      const response = await api.getBrainEvidence(record.evidence_id);
      setBrainRecords((current) => ({ ...current, [record.evidence_id]: response.authoritative_record }));
    } catch (e) { setError(errorMessage(e)); }
    finally { setBrainBusyId(null); }
  };

  const loadBrainEvidence = async () => {
    setBusy(true); setError(null);
    try { setBrainEvidence(await api.listBrainEvidence()); }
    catch (e) { setError(errorMessage(e)); }
    finally { setBusy(false); }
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
                    <th className="num">Size</th><th>Drone</th><th>Source</th><th>Imported (local)</th><th>Metadata</th><th>Brain record</th></tr>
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
                    <td>
                      {r.brain_evidence_id ? (
                        <>
                          <span className="tag">BRAIN #{r.brain_evidence_id}</span>
                          <button className="btn small" disabled={brainBusyId === r.evidence_id} onClick={() => refreshBrainRecord(r)}>
                            {brainBusyId === r.evidence_id ? "Reading..." : "Refresh record"}
                          </button>
                          {brainRecords[r.evidence_id] && (
                            <details>
                              <summary>Authoritative record and association</summary>
                              <dl className="kv small">
                                <dt>Brain status</dt><dd>{brainRecords[r.evidence_id].validation_status}</dd>
                                <dt>Drone / UTC</dt><dd>{orUnavailable(brainRecords[r.evidence_id].drone_id)} / {orUnavailable(brainRecords[r.evidence_id].time_utc)}</dd>
                                <dt>Association recorded by Brain</dt><dd>{brainRecords[r.evidence_id].association?.recorded?.outcome || "None"}</dd>
                                <dt>Association computed by Brain</dt><dd>{brainRecords[r.evidence_id].association?.computed?.outcome || "Not eligible / unavailable"}</dd>
                                <dt>Association note</dt><dd>{brainRecords[r.evidence_id].association?.recorded?.reason || brainRecords[r.evidence_id].association?.computed?.reason || "No association recorded"}</dd>
                              </dl>
                            </details>
                          )}
                        </>
                      ) : r.evidence_source === "operator_upload" && !r.is_sample ? (
                        <button className="btn small" disabled={brainBusyId === r.evidence_id} onClick={() => submitToBrain(r)}>
                          {brainBusyId === r.evidence_id ? "Submitting..." : "Submit to Brain"}
                        </button>
                      ) : <span className="muted">Local only</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <section className="panel">
        <div className="row wrap">
          <h2 className="panel-title">Authoritative Brain evidence</h2>
          <button className="btn" disabled={busy} onClick={loadBrainEvidence}>
            {busy ? "Reading..." : "Load selected job evidence"}
          </button>
        </div>
        <p className="muted small">Read-only view of Brain records and Brain-computed associations. Local uploads and simulated fixtures are not included unless Brain has accepted them.</p>
        {brainEvidence && (
          <>
            <p className="tag">BRAIN · job {brainEvidence.job_id} · {brainEvidence.records.length} records</p>
            {brainEvidence.records.length === 0 ? <Empty title="No Brain evidence">The selected Brain job has no evidence arrivals.</Empty> : (
              <div className="table-scroll">
                <table className="table">
                  <thead><tr><th>Brain ID</th><th>Type</th><th>Drone</th><th>Captured UTC</th><th>Source</th><th>Validation</th><th>Recorded association</th><th>Computed association</th></tr></thead>
                  <tbody>{brainEvidence.records.map((record) => (
                    <tr key={record.evidence_id}>
                      <td>{record.evidence_id}</td><td>{orUnavailable(record.type)}</td>
                      <td>{orUnavailable(record.drone_id)}</td><td>{orUnavailable(record.time_utc)}</td>
                      <td>{orUnavailable(record.source)}</td><td>{record.validation_status}</td>
                      <td>{record.association?.recorded?.outcome || "None"}</td>
                      <td>{record.association?.computed?.outcome || "None / not eligible"}</td>
                    </tr>
                  ))}</tbody>
                </table>
              </div>
            )}
          </>
        )}
      </section>
    </div>
  );
}
