from app.drone.link import DroneLink

SETTINGS = {"suspect_after_s": 3, "lost_after_s": 8}


def make_link():
    return DroneLink({"drone_id": 2, "port": 5770}, SETTINGS)


def test_waypoint_reached_makes_one_live_evidence_record():
    link = make_link()
    link.lat, link.lon = -35.363, 149.165
    link.record_waypoint_reached(3)
    records = link.take_evidence()
    assert len(records) == 1
    record = records[0]
    assert record["type"] == "waypoint_reached"
    assert record["drone_id"] == 2
    assert record["waypoint"] == 3
    assert record["source"] == "live"
    assert (record["lat"], record["lon"]) == (-35.363, 149.165)
    assert record["time_utc"].endswith("Z")


def test_taking_evidence_clears_the_list():
    link = make_link()
    link.record_waypoint_reached(1)
    assert len(link.take_evidence()) == 1
    assert link.take_evidence() == []


def test_position_is_null_before_a_gps_fix():
    link = make_link()
    link.record_waypoint_reached(1)
    record = link.take_evidence()[0]
    assert record["lat"] is None and record["lon"] is None
