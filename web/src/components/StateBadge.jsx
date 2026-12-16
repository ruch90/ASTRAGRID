import { stateColour, stateLabel } from "../utils/states";

export default function StateBadge({ state }) {
  return (
    <span className="badge">
      <span className="badge-dot" style={{ background: stateColour(state) }} aria-hidden="true" />
      {stateLabel(state)}
    </span>
  );
}
