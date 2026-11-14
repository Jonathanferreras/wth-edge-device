import numpy as np
import pytest

from wth_edge import config as cfgmod
from wth_edge.detectors.stages import StageInputs, StageMachine


def run(m, steps, dt=1.0, t0=0.0):
    """steps: list of (seconds, StageInputs). Returns stage events and the end time."""
    events, t = [], t0
    for secs, s in steps:
        for _ in range(int(secs / dt)):
            events += m.update(t, s)
            t += dt
    return events, t


MOVING = {"northbound": True, "southbound": True}
STOPPED = {"northbound": False, "southbound": False}


def cars(moving=True, leaves=None, boat=False):
    return StageInputs(dict(MOVING if moving else STOPPED), leaves, boat)


def machine(**over):
    return StageMachine(cfgmod.StagesSection(**over))


def test_flowing_traffic_stays_in_stage_one():
    m = machine()
    events, _ = run(m, [(120, cars())])
    assert events == [] and m.stage == "traffic" and not m.looks_at_leaves


def test_one_lane_still_moving_is_not_stopped():
    m = machine()
    events, _ = run(m, [(60, StageInputs({"northbound": False, "southbound": True}))])
    assert events == []


def test_stopped_traffic_moves_to_watch_after_15s():
    m = machine()
    events, _ = run(m, [(5, cars()), (20, cars(False))])
    assert [e["stage"] for e in events] == ["watch"]
    assert events[0]["at"] == pytest.approx(20) and events[0]["reason"] == "traffic_stopped"
    assert m.looks_at_leaves and m.looks_for_boats


def test_quiet_bridge_bounces_between_traffic_and_watch():
    m = machine()
    events, _ = run(m, [(5, cars()), (100, cars(False, leaves="flat"))])
    # 15 s to watch, 30 s quiet back to traffic, 15 s, 30 s...
    assert [e["stage"] for e in events] == ["watch", "traffic", "watch", "traffic"]
    assert [e["at"] for e in events] == [20, 50, 65, 95]
    assert events[1]["reason"] == "bridge_quiet"


def test_boat_keeps_the_watch_longer():
    m = machine(boat_quiet_s=120)
    events, t = run(m, [(5, cars()), (16, cars(False, "flat")), (10, cars(False, "flat", boat=True)),
                        (100, cars(False, "flat"))])
    assert [e["stage"] for e in events] == ["watch"]  # a plain watch would have ended at 50 s
    assert m.boat_seen
    events, _ = run(m, [(30, cars(False, "flat"))], t0=t)
    assert [e["stage"] for e in events] == ["traffic"]
    assert events[0]["at"] == pytest.approx(30 + 120)  # 120 s after the last sighting


def test_cars_moving_again_ends_the_watch():
    m = machine(resume_s=5)
    events, _ = run(m, [(5, cars()), (20, cars(False, "flat")), (10, cars(True, "flat"))])
    assert [(e["stage"], e["reason"]) for e in events] == [("watch", "traffic_stopped"), ("traffic", "traffic_moving")]
    assert events[1]["at"] == pytest.approx(25 + 5)


def test_full_opening_walks_all_three_stages():
    m = machine()
    events, _ = run(m, [
        (5, cars()),
        (20, cars(False, "flat", boat=True)),
        (120, cars(False, "active", boat=True)),   # lifting, up, lowering
        (20, cars(False, "flat")),                 # down: back to watching the bridge
        (10, cars(True, "flat")),                  # cars move: back to traffic
    ])
    assert [(e["stage"], e["reason"]) for e in events] == [
        ("watch", "traffic_stopped"), ("track", "leaves_moving"), ("watch", "bridge_lowered"), ("traffic", "traffic_moving")]


def test_track_holds_through_a_lost_leaf_then_gives_up():
    m = machine(lost_s=30)
    events, t = run(m, [(20, cars(False, "flat")), (5, cars(False, "active")), (20, cars(False, None))])
    assert m.stage == "track"
    events, _ = run(m, [(15, cars(False, None))], t0=t)
    assert [e["stage"] for e in events] == ["watch"] and events[0]["reason"] == "leaves_lost"


def test_no_lane_boxes_means_watch_the_bridge():
    m = machine()
    events, _ = run(m, [(120, StageInputs({}, "flat"))])
    assert [(e["stage"], e["reason"]) for e in events] == [("watch", "no_lanes")]


def test_unreadable_lanes_fall_back_to_watching_and_stay():
    m = machine()
    blind = StageInputs({"northbound": None, "southbound": None}, "flat")
    events, _ = run(m, [(200, blind)])
    assert [(e["stage"], e["reason"]) for e in events] == [("watch", "traffic_unreadable")]


# ---------------- in the pipeline


def test_pipeline_skips_leaves_and_boats_while_traffic_flows():
    cv2 = pytest.importorskip("cv2")
    from wth_edge.camera import HiRes
    from wth_edge.detectors import Pipeline

    cfg = cfgmod.from_dict({
        "boat_detector": {"confirm": "motion"},
        "traffic_detector": {"standstill_s": 2, "hold_s": 1, "window_s": 2},
        "stages": {"stopped_s": 3},
        "site": {"rois": {"bridge": {"x": 0.3, "y": 0.3, "w": 0.4, "h": 0.5},
                          "boat": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 0.2},
                          "northbound": {"x": 0.0, "y": 0.8, "w": 0.2, "h": 0.2},
                          "southbound": {"x": 0.8, "y": 0.8, "w": 0.2, "h": 0.2}}},
    })
    pipe = Pipeline(cfg)
    h, w = 360, 640
    base = np.zeros((h, w, 3), np.uint8)
    cv2.line(base, (int(0.4 * w), int(0.7 * h)), (int(0.4 * w) + 150, int(0.7 * h) - 10), (255, 255, 255), 4)
    events = []
    for i in range(40):  # cars moving in both lanes
        img = base.copy()
        x = int((i * 7) % 120)
        cv2.rectangle(img, (x, 300), (x + 20, 340), (200, 200, 200), -1)
        cv2.rectangle(img, (520 + x % 100, 300), (540 + x % 100, 340), (200, 200, 200), -1)
        events += pipe.process(i * 0.2, img, HiRes(img, "rgb", (w, h)))
    st = pipe.state()
    assert st["stage"]["stage"] == "traffic"
    assert st["bridge"]["watching"] is False and st["bridge"]["angle_deg"] is None
    assert st["bridge"]["position"] == "closed" and st["bridge"]["assumed"] is True
    assert not any(e["type"] in ("bridge", "boat_started") for e in events)
    assert pipe.signals().leaf_angles == {}
    # A still queue: after the stop the leaves are measured.
    img = base.copy()
    cv2.rectangle(img, (0, 290), (128, 360), (200, 200, 200), -1)
    cv2.rectangle(img, (512, 290), (640, 360), (200, 200, 200), -1)
    for i in range(40, 200):
        events += pipe.process(i * 0.2, img, HiRes(img, "rgb", (w, h)))
    st = pipe.state()
    assert st["stage"]["stage"] == "watch" and st["stage"]["reason"] == "traffic_stopped"
    assert st["bridge"]["watching"] is True and st["bridge"]["position"] == "closed"
    assert any(e["type"] == "stage" for e in events) and any(e["type"] == "bridge" for e in events)


def test_stages_off_measures_everything():
    pytest.importorskip("cv2")
    from wth_edge.detectors import Pipeline

    cfg = cfgmod.from_dict({"stages": {"enabled": False}, "boat_detector": {"enabled": False}})
    pipe = Pipeline(cfg)
    assert pipe.stages is None and pipe.state()["stage"] is None


def test_boat_seen_in_the_near_box_only():
    cv2 = pytest.importorskip("cv2")
    from wth_edge.detectors import Pipeline

    cfg = cfgmod.from_dict({
        "boat_detector": {"confirm": "motion"},
        "site": {"rois": {"boat": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 0.3},
                          "boat_near": {"x": 0.5, "y": 0.7, "w": 0.5, "h": 0.3}}},
    })
    pipe = Pipeline(cfg)
    h, w = 360, 640
    events = []
    for i in range(60):
        img = np.full((h, w, 3), 40, np.uint8)
        if i >= 20:  # a boat moving right through the near box only
            x = 330 + (i - 20) * 6
            cv2.rectangle(img, (x, 290), (x + 40, 320), (220, 220, 220), -1)
        events += pipe.process(i * 0.2, img)
    started = [e for e in events if e["type"] == "boat_started"]
    assert started and started[0]["direction"] == "w2e"
    box = pipe.state()["boat"]["box"]
    assert box is not None and box[1] >= 0.7  # the sighting came from boat_near


def test_model_looks_only_where_something_moved():
    from wth_edge.detectors import Pipeline
    from wth_edge.detectors.boat import Sighting

    cfg = cfgmod.from_dict({"boat_detector": {"enabled": False},
                            "site": {"rois": {"boat": {"x": 0, "y": 0, "w": 1, "h": 0.3},
                                              "boat_near": {"x": 0.5, "y": 0.7, "w": 0.5, "h": 0.3}}}})
    pipe = Pipeline(cfg)
    looked = []

    class FakeYolo:
        def detect(self, src, roi):
            looked.append(roi.y)
            return Sighting((0.6, 0.8, 0.7, 0.9), 0.9, "yolo") if roi.y == 0.7 else None

    from wth_edge.detectors.boat import BoatTracker
    pipe.yolo, pipe.boats = FakeYolo(), BoatTracker(cfgmod.BoatDetectorSection())
    rois = ["boat", "boat_near"]
    pipe._yolo_look(0.0, None, rois)          # idle: one box per look, in turn
    pipe._yolo_look(1.0, None, rois)
    assert looked == [0.0, 0.7]
    looked.clear()
    pipe._box_motion_at["boat_near"] = 5.0    # motion in the near box only
    assert pipe._yolo_look(5.5, None, rois) is not None
    assert looked == [0.7] and pipe._crossing_box == "boat_near"


def test_leaves_do_not_count_while_cars_move():
    m = machine()
    events, _ = run(m, [(20, cars(False, "flat")), (4, cars(True, "active"))])
    # In watch, a leaf "up" with cars moving is a pole or a misread, not an opening.
    assert [e["stage"] for e in events] == ["watch"]


def test_traffic_flowing_both_ways_ends_track_whatever_the_leaves_say():
    m = machine(resume_s=5)
    events, _ = run(m, [(20, cars(False, "flat")), (10, cars(False, "active")), (10, cars(True, "active"))])
    assert [(e["stage"], e["reason"]) for e in events] == [
        ("watch", "traffic_stopped"), ("track", "leaves_moving"), ("traffic", "traffic_moving")]
    assert events[-1]["at"] == pytest.approx(30 + 5)


def test_one_lane_moving_does_not_end_track():
    m = machine(resume_s=5)
    run(m, [(20, cars(False, "flat")), (10, cars(False, "active")),
            (30, StageInputs({"northbound": True, "southbound": False}, "active"))])
    assert m.stage == "track"


def test_the_leaves_stay_watched_while_the_bridge_is_up():
    m = machine()
    # Stopped traffic, leaves unreadable (dark), but the state machine has the bridge raised.
    up = StageInputs(dict(STOPPED), None, False, None, True)
    events, t = run(m, [(5, cars()), (300, up)])
    assert [e["stage"] for e in events] == ["watch"] and events[0]["reason"] == "opening"
    assert m.looks_at_leaves
    # Opening over: back to the usual quiet timeout.
    events, _ = run(m, [(60, cars(False, leaves="flat"))], t0=t)
    assert [e["stage"] for e in events][:1] == ["traffic"]

