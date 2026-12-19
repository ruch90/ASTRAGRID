import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.drone.flight_log import extract_flight_log_positions


def main():
    if len(sys.argv) < 3:
        print("Usage: python scripts/read_flight_log.py <path_to_log.BIN> <drone_id>")
        sys.exit(1)

    log_path = Path(sys.argv[1])
    drone_id = int(sys.argv[2])

    records = extract_flight_log_positions(
        log_path,
        drone_id,
        source="flight_log",
        include_provenance=True,
    )

    print(f"Extracted {len(records)} position records from {log_path}")

    for record in records[:5]:
        print(json.dumps(record))


if __name__ == "__main__":
    main()
