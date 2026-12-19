export function Loading({ text = "Loading..." }) {
  return <div className="notice" role="status"><span className="spinner" aria-hidden="true" /> {text}</div>;
}

export function ErrorBox({ title = "Something went wrong", message, onRetry }) {
  return (
    <div className="notice notice-error" role="alert">
      <strong>{title}</strong>
      {message && <p>{message}</p>}
      {onRetry && <button className="btn" onClick={onRetry}>Try again</button>}
    </div>
  );
}

export function Empty({ title, children, action }) {
  return (
    <div className="notice notice-empty">
      <strong>{title}</strong>
      {children && <p>{children}</p>}
      {action}
    </div>
  );
}

export function DemoBanner({ ledger, telemetrySource }) {
  if (!ledger?.is_simulated) return null;
  const telemetryText = telemetrySource === "live"
    ? "Drone cards use live read-only telemetry; route states and events remain fictional."
    : "Drone positions, states and events are simulated; this is not real telemetry or a real flight.";
  return (
    <div className="demo-banner" role="note">
      <strong>Demo ledger.</strong> {ledger.label}. {telemetryText} Any displayed evidence metadata
      is simulated; it is not real media or an authoritative Brain association.
    </div>
  );
}
