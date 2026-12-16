import { describe, expect, it } from "vitest";
import { UNAVAILABLE, formatAge, formatBytes, formatCoord, formatKm, formatLocalTime, formatMetres, orUnavailable } from "../utils/format";
import { STATES, STATE_COLOUR, stateLabel } from "../utils/states";
import { errorMessage, lonLatToLatLng, normaliseBase, wsUrl } from "../services/api";

describe("unavailable values", () => {
  it("never shows null as zero", () => {
    expect(formatMetres(null)).toBe(UNAVAILABLE);
    expect(formatKm(undefined)).toBe(UNAVAILABLE);
    expect(formatCoord(null)).toBe(UNAVAILABLE);
    expect(formatBytes(null)).toBe(UNAVAILABLE);
    expect(formatAge(null)).toBe(UNAVAILABLE);
    expect(orUnavailable(null)).toBe(UNAVAILABLE);
    expect(formatLocalTime(null)).toBe(UNAVAILABLE);
  });
  it("keeps a real zero as zero", () => {
    expect(orUnavailable(0)).toBe("0");
    expect(formatCoord(0)).toBe("0.00000");
  });
});

describe("formatting", () => {
  it("formats local time from UTC and rejects junk", () => {
    expect(formatLocalTime("2026-12-10T04:30:00.000Z")).toMatch(/2026/);
    expect(formatLocalTime("not a date")).toBe(UNAVAILABLE);
  });
  it("formats ages", () => {
    expect(formatAge(3)).toBe("3 s ago");
    expect(formatAge(240)).toBe("4 min ago");
    expect(formatAge(7200)).toBe("2 h ago");
  });
});

describe("states", () => {
  it("uses exactly the seven agreed state names", () => {
    expect(STATES).toEqual(["planned", "assigned", "in_progress", "confirmed", "not_sure", "refly_needed", "reassigned"]);
    expect(Object.keys(STATE_COLOUR)).toEqual(STATES);
    expect(stateLabel("refly_needed")).toBe("Refly needed");
  });
});

describe("api helpers", () => {
  it("flips GeoJSON [lon,lat] into Leaflet [lat,lon]", () => expect(lonLatToLatLng([72.8, 19.4])).toEqual([19.4, 72.8]));
  it("builds the WebSocket address", () => expect(wsUrl("http://127.0.0.1:8000/")).toBe("ws://127.0.0.1:8000/ws/dashboard"));
  it("normalises the base address", () => expect(normaliseBase(" http://x:1/// ")).toBe("http://x:1"));
  it("extracts readable error messages", () => {
    expect(errorMessage({ response: { data: { detail: { code: "x", message: "Bad file" } } } })).toBe("Bad file");
    expect(errorMessage({ response: { data: { detail: [{ loc: ["body", "width_m"], msg: "Field required" }] } } })).toBe("width_m: Field required");
    expect(errorMessage({ code: "ERR_NETWORK" })).toMatch(/Cannot reach/);
  });
});
