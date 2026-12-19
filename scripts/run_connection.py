"""Start Person A's managed links, optionally serving Person C in-process.

Default mode preserves A's newline-delimited stdout feed. ``--web`` passes the
same managed DroneLink objects to C; it does not create a second link manager.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.drone.config import load_config
from app.drone.link import DroneLink


def create_web_app(links: Sequence[DroneLink], *, data_dir: Path | None = None):
    """Mount C over these A links and enable B publishing only with an explicit DB/job selection."""
    from app.route_report.brain_runtime import BrainRuntimeBridge
    from app.route_report.server import create_app

    return create_app(data_dir=data_dir, drone_links=links,
                      telemetry_publisher=BrainRuntimeBridge.from_environment())


def _make_links(config: dict) -> list[DroneLink]:
    return [DroneLink(drone, config["settings"]) for drone in config["drones"]]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--web", action="store_true",
        help="serve Person C's FastAPI app using these same A DroneLink instances",
    )
    parser.add_argument("--host", default="127.0.0.1", help="web bind address (with --web)")
    parser.add_argument("--port", type=int, default=8000, help="web port (with --web)")
    args = parser.parse_args(argv)

    config = load_config()
    links = _make_links(config)
    try:
        for link in links:
            link.start()
        if args.web:
            import uvicorn

            uvicorn.run(create_web_app(links), host=args.host, port=args.port)
        else:
            while True:
                for link in links:
                    print(json.dumps(link.update()), flush=True)
                for link in links:
                    for record in link.take_evidence():
                        print(json.dumps(record), flush=True)
                time.sleep(config["settings"]["print_every_s"])
    except KeyboardInterrupt:
        pass
    finally:
        for link in links:
            link.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
