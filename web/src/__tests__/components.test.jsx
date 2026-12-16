import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import DronePanel from "../components/DronePanel";
import EventFeed from "../components/EventFeed";
import ConnectServer from "../pages/ConnectServer";
import { DemoBanner } from "../components/StatusViews";

const drone = (o) => ({ drone_id: 1, name: "Demo 1", battery_percent: 50, comm_health: "good", latitude: 19.1, longitude: 72.8,
  altitude_m: 40, flight_mode: "AUTO", heartbeat_freshness: "live", heartbeat_age_s: 2, last_heartbeat_utc: "2026-12-10T04:30:00.000Z",
  position_freshness: "current", position_age_s: 3, position_timestamp_utc: "2026-12-10T04:30:00.000Z", ...o });

describe("DronePanel", () => {
  it("shows null values as Unavailable, not zero", () => {
    render(<DronePanel drones={[drone({ battery_percent: null, latitude: null, longitude: null, altitude_m: null,
      flight_mode: null, comm_health: null, heartbeat_freshness: "unavailable", position_freshness: "unavailable",
      heartbeat_age_s: null, position_age_s: null, last_heartbeat_utc: null, position_timestamp_utc: null })]} />);
    const card = screen.getByLabelText("Drone 1");
    expect(within(card).getAllByText("Unavailable").length).toBeGreaterThanOrEqual(8);
    expect(card.textContent).not.toMatch(/\b0%|0\.00000/);
  });

  it("shows communication and position freshness separately", () => {
    render(<DronePanel drones={[drone({ position_freshness: "stale", position_age_s: 240 })]} />);
    const card = screen.getByLabelText("Drone 1");
    expect(within(card).getByText("Live")).toBeInTheDocument();     // heartbeat fresh
    expect(within(card).getByText("Stale")).toBeInTheDocument();    // position old
    expect(card.textContent).toMatch(/Last communication: 2 s ago/);
    expect(card.textContent).toMatch(/Last known position: 4 min ago/);
  });

  it("shows an empty state", () => {
    render(<DronePanel drones={[]} />);
    expect(screen.getByText("No drones reported")).toBeInTheDocument();
  });
});

describe("EventFeed", () => {
  it("shows description, drone and stretch, with unavailable placeholders", () => {
    render(<EventFeed events={[{ event_id: "1", timestamp_utc: "2026-12-10T04:30:00.000Z", event_type: "state_change", description: "Stretch 1 state changed.", drone_id: null, stretch_id: 1 }]} />);
    expect(screen.getByText("Stretch 1 state changed.")).toBeInTheDocument();
    expect(screen.getByText(/drone Unavailable - stretch 1/)).toBeInTheDocument();
  });
  it("shows an empty state", () => {
    render(<EventFeed events={[]} />);
    expect(screen.getByText("No events yet")).toBeInTheDocument();
  });
});

describe("ConnectServer", () => {
  it("explains how to start the server when disconnected and calls onConnect", async () => {
    const onConnect = vi.fn();
    render(<ConnectServer server={{ state: "disconnected", info: null, error: "Cannot reach" }} base="http://127.0.0.1:8000" onConnect={onConnect} />);
    expect(screen.getByText("Not connected")).toBeInTheDocument();
    expect(screen.getByText(/uvicorn app.route_report.server:app/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Connect" }));
    expect(onConnect).toHaveBeenCalledWith("http://127.0.0.1:8000");
  });
  it("shows server details when connected", () => {
    const info = { service: "astragrid-route-report", version: "0.1.0", ledger_provider: { name: "sample", is_simulated: true }, ffprobe_available: false, time_utc: "x" };
    render(<ConnectServer server={{ state: "connected", info, error: null }} base="b" onConnect={() => {}} />);
    expect(screen.getByText("Connected to the local server")).toBeInTheDocument();
    expect(screen.getByText(/sample \(demo data\)/)).toBeInTheDocument();
    expect(screen.getByText(/Not installed/)).toBeInTheDocument();
  });
});

describe("DemoBanner", () => {
  it("is shown only for simulated ledgers", () => {
    const { rerender, container } = render(<DemoBanner ledger={{ is_simulated: true, label: "SAMPLE LEDGER" }} />);
    expect(screen.getByRole("note")).toHaveTextContent("not real telemetry");
    rerender(<DemoBanner ledger={{ is_simulated: false, label: "x" }} />);
    expect(container).toBeEmptyDOMElement();
  });
});
