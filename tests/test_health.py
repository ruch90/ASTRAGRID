import time

from app.drone.link import DroneLink

SETTINGS = {"suspect_after_s": 3, "lost_after_s": 8}


def make_link():
    return DroneLink({"drone_id": 1, "port": 5760}, SETTINGS)


def test_fine_when_heartbeat_is_fresh():
    link = make_link()
    link.last_heartbeat = time.monotonic()
    assert link.health() == "fine"


def test_suspect_when_quiet_for_a_few_seconds():
    link = make_link()
    link.last_heartbeat = time.monotonic() - 4
    assert link.health() == "suspect"


def test_lost_when_quiet_for_a_long_time():
    link = make_link()
    link.last_heartbeat = time.monotonic() - 10
    assert link.health() == "lost"
