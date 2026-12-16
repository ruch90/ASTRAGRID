// The seven ledger states, exactly as agreed. Colours are display-only.
export const STATES = [
  "planned", "assigned", "in_progress", "confirmed", "not_sure", "refly_needed", "reassigned",
];

export const STATE_COLOUR = {
  planned: "#6E7F99",
  assigned: "#8F7CF2",
  in_progress: "#3CC8E8",
  confirmed: "#34C27A",
  not_sure: "#F2B632",
  refly_needed: "#EF5350",
  reassigned: "#E07BD1",
};

export const stateLabel = (s) => (s ? s.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase()) : "Unavailable");
export const stateColour = (s) => STATE_COLOUR[s] || "#6E7F99";
