import { useCallback, useEffect, useRef, useState } from "react";
import { wsUrl } from "../services/api";

// Live dashboard data: WebSocket first, automatic fallback to polling.
export function useDashboard(api, enabled) {
  const [snapshot, setSnapshot] = useState(null);
  const [error, setError] = useState(null);
  const [link, setLink] = useState("connecting"); // connecting | live | polling | error
  const wsRef = useRef(null);

  const refresh = useCallback(async () => {
    try {
      const data = await api.getDashboard();
      setSnapshot(data); setError(null);
    } catch (e) {
      setError(e);
    }
    if (wsRef.current?.readyState === WebSocket.OPEN) wsRef.current.send("refresh");
  }, [api]);

  useEffect(() => {
    if (!enabled) return undefined;
    let closed = false, retry, poll;

    const startPolling = () => {
      setLink("polling");
      clearInterval(poll);
      poll = setInterval(() => api.getDashboard().then((d) => { setSnapshot(d); setError(null); }).catch(setError), 5000);
    };

    const connect = () => {
      let ws;
      try { ws = new WebSocket(wsUrl(api.base)); } catch { startPolling(); return; }
      wsRef.current = ws;
      ws.onopen = () => { clearInterval(poll); setLink("live"); };
      ws.onmessage = (ev) => {
        const msg = JSON.parse(ev.data);
        if (msg.error) { setError({ response: { data: { detail: msg.error } } }); return; }
        setSnapshot(msg); setError(null);
      };
      ws.onclose = () => {
        if (closed) return;
        startPolling();
        retry = setTimeout(connect, 8000);
      };
      ws.onerror = () => ws.close();
    };

    api.getDashboard().then((d) => setSnapshot(d)).catch(setError);
    connect();
    return () => { closed = true; clearTimeout(retry); clearInterval(poll); wsRef.current?.close(); };
  }, [api, enabled]);

  return { snapshot, error, link, refresh };
}
