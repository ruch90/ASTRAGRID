import { useCallback, useEffect, useMemo, useState } from "react";
import Sidebar from "./components/Sidebar";
import ConnectServer from "./pages/ConnectServer";
import Dashboard from "./pages/Dashboard";
import RouteImport from "./pages/RouteImport";
import EvidenceImport from "./pages/EvidenceImport";
import Reports from "./pages/Reports";
import { errorMessage, getStoredBase, makeApi, normaliseBase, storeBase } from "./services/api";
import { useDashboard } from "./hooks/useDashboard";

export default function App() {
  const [base, setBase] = useState(getStoredBase());
  const api = useMemo(() => makeApi(base), [base]);
  const [page, setPage] = useState("dashboard");
  const [server, setServer] = useState({ state: "checking", info: null, error: null });
  const [routeData, setRouteData] = useState(null);

  const check = useCallback(async () => {
    try { setServer({ state: "connected", info: await api.health(), error: null }); }
    catch (e) { setServer({ state: "disconnected", info: null, error: errorMessage(e) }); }
  }, [api]);

  useEffect(() => {
    setServer((s) => ({ ...s, state: "checking" }));
    check();
    const t = setInterval(check, 10000);
    return () => clearInterval(t);
  }, [check]);

  const connected = server.state === "connected";
  const { snapshot, error, link, refresh } = useDashboard(api, connected);

  const loadRoute = useCallback(() => api.getRoute().then(setRouteData).catch(() => setRouteData(null)), [api]);
  useEffect(() => { if (connected) loadRoute(); }, [connected, loadRoute]);

  const onChanged = useCallback(async () => { await loadRoute(); await refresh(); }, [loadRoute, refresh]);
  const connect = (url) => { const b = normaliseBase(url); storeBase(b); setBase(b); };
  const pageTitle = { dashboard: "Operational overview", route: "Route and chainage", evidence: "Evidence intake", reports: "Mission reports", server: "System connection" }[page] || "Operational overview";

  let content;
  if (page === "server" || !connected) {
    content = <ConnectServer server={server} base={base} onConnect={connect} />;
  } else if (page === "route") {
    content = <RouteImport api={api} routeData={routeData} snapshot={snapshot} onChanged={onChanged} />;
  } else if (page === "evidence") {
    content = <EvidenceImport api={api} />;
  } else if (page === "reports") {
    content = <Reports api={api} snapshot={snapshot} onNavigate={setPage} />;
  } else {
    content = <Dashboard snapshot={snapshot} error={error} link={link} routeData={routeData} onRefresh={refresh} onNavigate={setPage} />;
  }

  return (
    <div className="shell">
      <Sidebar page={page} onNavigate={setPage} server={server} />
      <div className="workspace">
        <header className="topbar">
          <div className="topbar-context">
            <span className="topbar-kicker">Railway operations / Person C</span>
            <span className="topbar-title">{pageTitle}</span>
          </div>
          <div className="topbar-meta">
            <span className="connection-tag" title={server.error || api.base}>
              <span className={`dot ${connected ? "ok" : server.state === "checking" ? "wait" : "bad"}`} aria-hidden="true" />
              <span className="connection-label">{connected ? "API online" : server.state === "checking" ? "Checking API" : "API offline"}</span>
            </span>
          </div>
        </header>
        <main className="main">{content}</main>
      </div>
    </div>
  );
}
