import json
from pathlib import Path

CONFIG_PATH = Path(__file__).with_name("drone_config.json")


def load_config():
    with open(CONFIG_PATH) as f:
        return json.load(f)
