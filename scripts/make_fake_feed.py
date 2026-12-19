import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "sample_data"
START = datetime(2026, 12, 2, 6, 0, 0, tzinfo=timezone.utc)
STEP_SECONDS = 5
STEPS = 12
DLAT = 0.000225  # about 25 m north per step
HOMES = {
    1: (-35.363262, 149.165237),
    2: (-35.363262, 149.165737),
    3: (-35.363262, 149.166237),
}
LAST_LIVE_STEP_DRONE2 = 6


def stamp(step):
    t = START + timedelta(seconds=step * STEP_SECONDS)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def position(drone, step):
    lat, lon = HOMES[drone]
    return round(lat + step * DLAT, 6), lon


updates = []
evidence = []

for step in range(STEPS + 1):
    for drone in (1, 2, 3):
        quiet = drone == 2 and step > LAST_LIVE_STEP_DRONE2
        shown = LAST_LIVE_STEP_DRONE2 if quiet else step
        if quiet:
            health = "suspect" if step <= 8 else "lost"
        else:
            health = "fine"
        lat, lon = position(drone, shown)
        updates.append({
            "drone_id": drone,
            "health": health,
            "battery_percent": 100 - shown,
            "lat": lat,
            "lon": lon,
            "alt_m": 30,
            "time_utc": stamp(step),
        })
        if step > 0 and step % 3 == 0 and not quiet:
            evidence.append({
                "type": "waypoint_reached",
                "drone_id": drone,
                "time_utc": stamp(step),
                "lat": lat,
                "lon": lon,
                "waypoint": step // 3,
                "source": "live",
            })
        if quiet:
            true_lat, true_lon = position(drone, step)
            evidence.append({
                "type": "position",
                "drone_id": drone,
                "time_utc": stamp(step),
                "lat": true_lat,
                "lon": true_lon,
                "source": "flight_log",
            })

for drone in (1, 2, 3):
    lat, lon = HOMES[drone]
    evidence.append({
        "type": "footage",
        "drone_id": drone,
        "time_utc": stamp(0),
        "lat": lat,
        "lon": lon,
        "file": f"drone{drone}_clip1.mp4",
        "duration_s": 45 if drone == 2 else 60,
        "source": "video_file",
    })

evidence.sort(key=lambda e: (e["time_utc"], e["drone_id"]))

with open(OUT / "drone_updates.jsonl", "w") as f:
    for row in updates:
        f.write(json.dumps(row) + "\n")

with open(OUT / "evidence_records.jsonl", "w") as f:
    for row in evidence:
        f.write(json.dumps(row) + "\n")

print(f"wrote {len(updates)} drone updates and {len(evidence)} evidence records")
