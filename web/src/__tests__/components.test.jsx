import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import DronePanel from "../components/DronePanel";
import EventFeed from "../components/EventFeed";
import ConnectServer from "../pages/ConnectServer";
import { DemoBanner } from "../components/StatusViews";
import SimulatedEvidenceFeed from "../components/SimulatedEvidenceFeed";
import Dashboard from "../pages/Dashboard";
import RouteImport from "../pages/RouteImport";
import EvidenceImport from "../pages/EvidenceImport";

vi.mock("../components/RouteMap", () => ({ default: () => <div data-testid="route-map" /> }));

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

describe("SimulatedEvidenceFeed", () => {
  it("labels fixture metadata and preserves the raw time and unavailable position", () => {
    render(<SimulatedEvidenceFeed records={[{
      record_id: "offline-evidence-0001", evidence_type: "footage", drone_id: 1,
      source_timestamp_raw: "2026-12-02T06:00:00Z", source: "video_file",
      file: "clip.mp4", duration_s: 60, latitude: null, longitude: null, is_simulated: true,
    }]} />);
    expect(screen.getByText(/Fixture metadata only/)).toBeInTheDocument();
    expect(screen.getByText("Raw source time: 2026-12-02T06:00:00Z")).toBeInTheDocument();
    expect(screen.getByText(/simulated · drone 1 · source video_file · clip\.mp4 · 60s · position Unavailable/)).toBeInTheDocument();
  });

  it("is delivered into the dashboard for the offline feed provider", () => {
    render(<Dashboard
      snapshot={{
        route: null,
        ledger: { source: "offline_feed", is_simulated: true, label: "SIMULATED OFFLINE FEED", unmatched_stretch_ids: [] },
        totals: { total_route_m: 0, confirmed_m: 0, planned_m: 0, not_sure_m: 0, refly_m: 0,
          total_stretches: 0, drone_count: 0, progress_percent: 0,
          by_state: Object.fromEntries(["planned", "assigned", "in_progress", "confirmed", "not_sure", "refly_needed", "reassigned"]
            .map((state) => [state, { count: 0, length_m: 0 }])) },
        stretches: [], drones: [], events: [],
        simulated_evidence: [{ record_id: "offline-evidence-0001", evidence_type: "position", drone_id: 1,
          source_timestamp_raw: "2026-12-02T06:00:00Z", source: "flight_log", latitude: null,
          longitude: null, waypoint: null, file: null, duration_s: null, is_simulated: true }],
      }}
      error={null} link="polling" routeData={null} onRefresh={() => {}} onNavigate={() => {}}
    />);
    expect(screen.getByRole("heading", { name: "Simulated evidence metadata" })).toBeInTheDocument();
    expect(screen.getByText("Raw source time: 2026-12-02T06:00:00Z")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Drone health · SIMULATED" })).toBeInTheDocument();
  });

  it("labels route states as simulated when the dashboard uses a sample ledger", () => {
    render(<RouteImport api={{}} routeData={null} snapshot={{
      ledger: { source: "offline_feed", is_simulated: true, label: "SIMULATED OFFLINE FEED" },
      telemetry_source: "simulated",
    }} onChanged={() => {}} />);
    expect(screen.getByRole("note")).toHaveTextContent("SIMULATED OFFLINE FEED");
    expect(screen.getByRole("note")).toHaveTextContent("Drone positions, states and events are simulated");
  });
});

describe("EvidenceImport Brain handoff", () => {
  it("submits a local upload and displays the authoritative Brain read-back", async () => {
    const local = {
      evidence_id: "ev-local-1", original_filename: "survey.jpg", stored_filename: "ev-local-1_survey.jpg",
      evidence_type: "photo", capture_timestamp_utc: "2026-12-17T07:30:00.123Z",
      capture_time_raw: "2026:12:17 13:00:00", timestamp_basis: "exif_with_offset",
      latitude: null, longitude: null, camera_model: null, file_size_bytes: 1200,
      drone_id: 7, drone_id_source: "operator_entered", evidence_source: "operator_upload",
      import_timestamp_utc: "2026-12-17T07:31:00.000Z", validation_status: "complete",
      metadata_warnings: [], is_sample: false,
    };
    const authoritative = {
      evidence_id: 41, job_id: 2, type: "footage", source: "photo_file",
      validation_status: "valid", drone_id: 7,
      time_utc: "2026-12-17T07:30:00.123Z",
      association: { recorded: null, computed: null },
    };
    const api = {
      listEvidence: vi.fn().mockResolvedValueOnce([local]).mockResolvedValue([{ ...local, brain_evidence_id: 41 }]),
      submitEvidenceToBrain: vi.fn().mockResolvedValue({ authoritative_record: authoritative }),
      getBrainEvidence: vi.fn(),
      listBrainEvidence: vi.fn().mockResolvedValue({ job_id: 2, records: [authoritative] }),
    };
    render(<EvidenceImport api={api} />);

    await userEvent.click(await screen.findByRole("button", { name: "Submit to Brain" }));

    expect(api.submitEvidenceToBrain).toHaveBeenCalledWith("ev-local-1");
    expect(await screen.findByText("BRAIN #41")).toBeInTheDocument();
    await userEvent.click(screen.getByText("Authoritative record and association"));
    expect(screen.getByText("valid")).toBeInTheDocument();
    expect(screen.getByText("Not eligible / unavailable")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Load selected job evidence" }));
    expect(await screen.findByText("BRAIN · job 2 · 1 records")).toBeInTheDocument();
  });
});
