const ITEMS = [
  ["dashboard", "Dashboard", "◫"],
  ["route", "Route and stretches", "⌁"],
  ["evidence", "Photo and video import", "▧"],
  ["reports", "Reports", "▤"],
  ["server", "Server connection", "⌘"],
];

export default function Sidebar({ page, onNavigate, server }) {
  const ok = server.state === "connected";
  return (
    <nav className="sidebar" aria-label="Main">
      <div className="brand">
        <span className="brand-mark" aria-hidden="true" />
        <div>
          <div className="brand-name">AstraGrid</div>
          <div className="brand-sub">Route, screen and output</div>
        </div>
      </div>
      <div className="nav-label">Operations</div>
      <ul>
        {ITEMS.map(([id, label, icon]) => (
          <li key={id}>
            <button className={`nav-item ${page === id ? "active" : ""}`} aria-current={page === id ? "page" : undefined}
                    onClick={() => onNavigate(id)}>
              <span className="nav-icon" aria-hidden="true">{icon}</span><span>{label}</span>
            </button>
          </li>
        ))}
      </ul>
      <div className="sidebar-foot">
        <div className="sidebar-foot-label">API connection</div>
        <div className="server-pill" title={server.error || ""}>
          <span className={`dot ${ok ? "ok" : server.state === "checking" ? "wait" : "bad"}`} aria-hidden="true" />
          {ok ? "Server connected" : server.state === "checking" ? "Checking server" : "Server not connected"}
        </div>
      </div>
    </nav>
  );
}
