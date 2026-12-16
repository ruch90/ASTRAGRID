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

export function DemoBanner({ ledger }) {
  if (!ledger?.is_simulated) return null;
  return (
    <div className="demo-banner" role="note">
      <strong>Demo data.</strong> {ledger.label}. Drone positions, states and events on this screen are
      simulated and are not real telemetry or a real flight.
    </div>
  );
}
