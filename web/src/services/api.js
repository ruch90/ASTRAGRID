import axios from "axios";

const KEY = "astragrid.apiBase";
export const DEFAULT_BASE = "http://127.0.0.1:8000";

export const getStoredBase = () => {
  try { return localStorage.getItem(KEY) || DEFAULT_BASE; } catch { return DEFAULT_BASE; }
};
export const storeBase = (url) => {
  try { localStorage.setItem(KEY, url); } catch { /* storage unavailable */ }
};

export const normaliseBase = (url) => (url || DEFAULT_BASE).trim().replace(/\/+$/, "");
export const wsUrl = (base) => normaliseBase(base).replace(/^http/, "ws") + "/ws/dashboard";

// Turns any axios/FastAPI error into one readable sentence.
export function errorMessage(err) {
  const d = err?.response?.data?.detail;
  if (typeof d === "string") return d;
  if (d && typeof d === "object" && !Array.isArray(d) && d.message) return d.message;
  if (Array.isArray(d)) return d.map((x) => `${(x.loc || []).slice(1).join(".")}: ${x.msg}`).join("; ");
  if (err?.code === "ERR_NETWORK" || !err?.response) return "Cannot reach the AstraGrid server. Is it running?";
  return err?.message || "Something went wrong.";
}

export function makeApi(base) {
  const http = axios.create({ baseURL: normaliseBase(base), timeout: 120000 });
  return {
    base: normaliseBase(base),
    health: () => http.get("/api/health", { timeout: 4000 }).then((r) => r.data),
    getRoute: () => http.get("/api/route").then((r) => r.data),
    uploadRoute: (file) => {
      const fd = new FormData();
      fd.append("file", file);
      return http.post("/api/route/upload", fd).then((r) => r.data);
    },
    generateStretches: (cfg) => http.post("/api/route/stretches", cfg).then((r) => r.data),
    loadDemo: () => http.post("/api/demo/load").then((r) => r.data),
    getDashboard: () => http.get("/api/dashboard").then((r) => r.data),
    importEvidence: (files, droneId) => {
      const fd = new FormData();
      files.forEach((f) => fd.append("files", f));
      if (droneId !== null && droneId !== undefined && droneId !== "") fd.append("drone_id", String(droneId));
      return http.post("/api/evidence/import", fd).then((r) => r.data);
    },
    listEvidence: () => http.get("/api/evidence").then((r) => r.data.records),
    submitEvidenceToBrain: (evidenceId) => http.post(`/api/brain/evidence/${encodeURIComponent(evidenceId)}`).then((r) => r.data),
    getBrainEvidence: (evidenceId) => http.get(`/api/brain/evidence/${encodeURIComponent(evidenceId)}`).then((r) => r.data),
    listBrainEvidence: () => http.get("/api/brain/evidence").then((r) => r.data),
    // Downloads a report and saves it with the server-provided filename.
    downloadReport: async (fmt) => {
      const r = await http.get(`/api/reports/${fmt}`, { responseType: "blob" });
      const cd = r.headers["content-disposition"] || "";
      const name = (cd.match(/filename="?([^";]+)"?/) || [])[1] || `astragrid-report.${fmt}`;
      const url = URL.createObjectURL(r.data);
      const a = document.createElement("a");
      a.href = url; a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      return name;
    },
  };
}

// GeoJSON is [lon, lat]; Leaflet wants [lat, lon]. This is the ONE place that flips it.
export const lonLatToLatLng = (c) => [c[1], c[0]];
export const ringToLatLng = (ring) => ring.map(lonLatToLatLng);
