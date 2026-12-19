import time
from app.drone.relay import LinkRelay

SETTINGS = {
    "link_cut_s": 0.25,
    "suspect_after_s": 0.1,
    "lost_after_s": 0.3,
    "low_battery_pct": 20.0,
}


def test_cut_link_drops_messages_then_recovers():
    relay = LinkRelay(SETTINGS)
    relay.cut_link(1, duration_s=0.15)
    assert relay.forward_message(1, {"type": "HEARTBEAT"}) is None
    time.sleep(0.18)
    assert relay.forward_message(1, {"type": "HEARTBEAT"}) == {"type": "HEARTBEAT"}


def test_health_transitions_fine_to_suspect_to_lost():
    relay = LinkRelay(SETTINGS)
    assert relay.evaluate_health(1, 0.0) == "fine"
    assert relay.evaluate_health(1, SETTINGS["suspect_after_s"]) == "suspect"
    assert relay.evaluate_health(1, SETTINGS["lost_after_s"]) == "lost"


def test_killed_drone_drops_messages_and_marks_lost():
    relay = LinkRelay(SETTINGS)
    relay.kill_drone(2)
    assert relay.forward_message(2, {"type": "GLOBAL_POSITION_INT"}) is None
    assert relay.evaluate_health(2, 0.0) == "lost"
    relay.revive_drone(2)
    assert relay.forward_message(2, {"type": "GLOBAL_POSITION_INT"}) is not None


def test_low_battery_override_flags_update():
    relay = LinkRelay(SETTINGS)
    update = relay.build_update(1, "fine", 85.0, -35.363, 149.165, 30.0)
    assert update["low_battery"] is False

    relay.set_battery_override(1, 12.0)
    low_update = relay.build_update(1, "fine", 85.0, -35.363, 149.165, 30.0)
    assert low_update["battery_percent"] == 12.0
    assert low_update["low_battery"] is True


def test_dead_zone_polygon_drops_inside_and_resumes_outside():
    relay = LinkRelay(SETTINGS)
    # Box around (-35.3625, 149.1652)
    zone = [
        (-35.3628, 149.1650),
        (-35.3628, 149.1655),
        (-35.3622, 149.1655),
        (-35.3622, 149.1650),
    ]
    relay.set_dead_zones([zone])

    # Inside polygon -> dropped
    assert relay.forward_message(1, {"type": "HEARTBEAT"}, lat=-35.3625, lon=149.1652) is None
    # Outside polygon -> forwarded again
    assert relay.forward_message(1, {"type": "HEARTBEAT"}, lat=-35.3615, lon=149.1652) == {"type": "HEARTBEAT"}
