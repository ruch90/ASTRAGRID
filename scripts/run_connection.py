import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.drone.config import load_config
from app.drone.link import DroneLink

config = load_config()
links = [DroneLink(d, config["settings"]) for d in config["drones"]]
for link in links:
    link.start()

try:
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
        link.running = False
    for link in links:
        link.stop()
    print("stopped")
