import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.drone.flight_log import extract_flight_log_positions


def main() -> None:
    if len(sys.argv) < 4:
        print("Usage: python scripts/read_flight_log.py <path_to_log.BIN> <drone_id> <source>")
        sys.exit(1)
    log_path = sys.argv[1]
    drone_id = int(sys.argv[2])
    source = sys.argv[3]
    records = extract_flight_log_positions(log_path, drone_id, source=source)
    print(f"extracted {len(records)} position records from {log_path}")
    for rec in records[:5]:
        print(json.dumps(rec))


if __name__ == "__main__":
    main()
