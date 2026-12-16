export const UNAVAILABLE = "Unavailable";

// null / undefined / "" are shown as "Unavailable" - never as 0.
export const isMissing = (v) => v === null || v === undefined || v === "";
export const orUnavailable = (v, fmt = (x) => String(x)) => (isMissing(v) ? UNAVAILABLE : fmt(v));

export const formatMetres = (m) =>
  isMissing(m) ? UNAVAILABLE : `${Number(m).toLocaleString(undefined, { maximumFractionDigits: 1 })} m`;

export const formatKm = (m) =>
  isMissing(m) ? UNAVAILABLE : `${(Number(m) / 1000).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 3 })} km`;

export const formatPercent = (v) => (isMissing(v) ? UNAVAILABLE : `${Number(v).toFixed(0)}%`);

export const formatCoord = (v) => (isMissing(v) ? UNAVAILABLE : Number(v).toFixed(5));

export const formatBytes = (n) => {
  if (isMissing(n)) return UNAVAILABLE;
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
};

// Stored times are UTC ("...Z"). They are shown in the operator's local time.
export const formatLocalTime = (utc) => {
  if (isMissing(utc)) return UNAVAILABLE;
  const d = new Date(utc);
  if (Number.isNaN(d.getTime())) return UNAVAILABLE;
  return d.toLocaleString(undefined, {
    year: "numeric", month: "short", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", timeZoneName: "short",
  });
};

export const formatAge = (seconds) => {
  if (isMissing(seconds)) return UNAVAILABLE;
  const s = Math.round(seconds);
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  return `${Math.floor(s / 3600)} h ago`;
};

export const FRESHNESS_LABEL = {
  live: "Live", delayed: "Delayed", lost: "Lost",
  current: "Current", aging: "Aging", stale: "Stale", unavailable: UNAVAILABLE,
};
