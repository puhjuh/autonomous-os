"""Live control validation, persistence, and face-confidence boundaries."""
import json
import math

import numpy as np
import pytest

from hal.drivers.tracking.controls import TrackingControlStore, TrackingControls
from hal.drivers.tracking import detection


@pytest.mark.parametrize("patch", [
    {"easing": "cubic"}, {"easing": 2}, {"smoothing_time_s": -0.1},
    {"smoothing_time_s": 2.01}, {"smoothing_time_s": math.nan},
    {"smoothing_time_s": math.inf}, {"smoothing_time_s": "0.3"},
    {"smoothing_time_s": True}, {"jump_debounce_s": -0.1},
    {"jump_debounce_s": 0.501}, {"jump_debounce_s": math.nan},
    {"extra": 1}, {"reset": 1},
])
def test_invalid_update_cannot_change_live_or_saved_controls(tmp_path, patch):
    store = TrackingControlStore(tmp_path / "controls.json")
    store.set({"smoothing_time_s": 0.6})
    previous = store.path.read_bytes()
    with pytest.raises(ValueError):
        store.set(patch)
    assert store.get().smoothing_time_s == 0.6
    assert store.path.read_bytes() == previous


def test_partial_updates_reload_and_reset(tmp_path):
    path = tmp_path / "controls.json"
    store = TrackingControlStore(path)
    store.set({"easing": "smooth_damp", "smoothing_time_s": 2})
    store.set({"jump_debounce_s": 0.5})
    restored = TrackingControlStore(path)
    assert restored.get().model_dump() == {
        "easing": "smooth_damp", "smoothing_time_s": 2, "jump_debounce_s": 0.5,
    }
    assert restored.set({"reset": True}) == TrackingControls()
    assert json.loads(path.read_text()) == TrackingControls().model_dump()
    restored.set({"easing": "off", "smoothing_time_s": 0, "jump_debounce_s": 0})
    assert restored.get().smoothing_time_s == 0


def test_save_failure_does_not_publish_new_values(tmp_path, monkeypatch):
    store = TrackingControlStore(tmp_path / "controls.json")
    store.set({"smoothing_time_s": 0.5})
    def fail_replace(*args):
        raise OSError("disk full")
    monkeypatch.setattr("hal.drivers.tracking.controls.os.replace", fail_replace)
    with pytest.raises(OSError):
        store.set({"smoothing_time_s": 1})
    assert store.get().smoothing_time_s == 0.5
    assert json.loads(store.path.read_text())["smoothing_time_s"] == 0.5
    assert list(tmp_path.iterdir()) == [store.path]


def test_invalid_saved_controls_fall_back_to_defaults(tmp_path):
    path = tmp_path / "controls.json"
    path.write_text('{"easing": "broken"}')
    store = TrackingControlStore(path)
    assert store.get() == TrackingControls()
    assert path.read_text() == '{"easing": "broken"}'


def test_durable_path_overrides(tmp_path, monkeypatch):
    monkeypatch.delenv("HAL_TRACKING_CONTROLS_PATH", raising=False)
    monkeypatch.delenv("HAL_STATE_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert TrackingControlStore().path == tmp_path / "lamp/tracking-controls.json"
    monkeypatch.setenv("HAL_STATE_DIR", str(tmp_path / "state"))
    assert TrackingControlStore().path == tmp_path / "state/tracking-controls.json"
    monkeypatch.setenv("HAL_TRACKING_CONTROLS_PATH", str(tmp_path / "override.json"))
    assert TrackingControlStore().path == tmp_path / "override.json"


def test_routes_update_controls_without_starting_camera_or_tracking(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hal.drivers.tracking.tracker_service import TrackerService
    from hal.routes import servo as routes
    monkeypatch.setenv("HAL_TRACKING_CONTROLS_PATH", str(tmp_path / "controls.json"))
    service = TrackerService()
    def forbidden(*args, **kwargs):
        raise AssertionError("editing controls must not start tracking")
    monkeypatch.setattr(service, "start", forbidden)
    monkeypatch.setattr(routes.state, "tracker_service", service)
    monkeypatch.setattr(routes.state, "_camera_disabled", True)
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app) as client:
        assert client.get("/servo/track/controls").json()["supported"]
        assert client.post("/servo/track/controls", json={"smoothing_time_s": 3}).status_code == 422
        response = client.post("/servo/track/controls", json={"easing": "smooth_damp"})
        assert response.status_code == 200
        assert response.json()["settings"]["easing"] == "smooth_damp"
        assert routes.state._camera_disabled
        assert not service.is_tracking
        monkeypatch.setattr(routes.state, "tracker_service", None)
        assert not client.get("/servo/track/controls").json()["supported"]
        assert client.post("/servo/track/controls", json={}).status_code == 503


@pytest.mark.parametrize("score,accepted", [(0.3999, False), (0.4, True),
                                            (0.5, True), (math.nan, False)])
def test_yunet_filters_score_before_largest_face_selection(monkeypatch, score, accepted):
    monkeypatch.setattr(detection, "_YUNET_CONF", 0.4)
    big = [0, 0, 300, 300] + [1] * 10 + [score]
    small = [320, 20, 80, 80] + [1] * 10 + [0.9]
    class Detector:
        def setInputSize(self, size):
            pass
        def detect(self, frame):
            return None, np.array([big, small], dtype=np.float64)
    monkeypatch.setattr(detection, "_get_yunet", lambda: Detector())
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    expected = (0, 0, 300, 300) if accepted else (320, 20, 80, 80)
    assert detection._detect_face_yunet(frame) == expected
    # Both bbox-only and landmark consumers must ignore rejected face rows.
    assert detection.detect_face_with_landmarks(frame)[0] == (320, 20, 80, 80)


@pytest.mark.parametrize("target", ["face", "human face", "khuôn mặt", "mặt"])
@pytest.mark.parametrize("score,accepted", [(0.3999, False), (0.4, True), (math.nan, False)])
def test_remote_face_fallback_uses_same_confidence_floor(monkeypatch, target, score, accepted):
    monkeypatch.setattr(detection, "_YUNET_CONF", 0.4)
    monkeypatch.setattr(detection.config, "DL_BACKEND_URL", "http://detector.invalid")
    result = [{"xywh": [100, 100, 80, 80], "confidence": score, "class_name": target}]
    class Response:
        status_code = 200
        def json(self):
            return result
    monkeypatch.setattr(detection.requests, "post", lambda *args, **kwargs: Response())
    detector = object.__new__(detection.ObjectDetector)
    detector._crypto = None
    detector._on_confidence = None
    assert (detector._detect_remote(np.zeros((240, 320, 3), dtype=np.uint8), target, 1)
            is not None) == accepted


def test_face_floor_does_not_raise_generic_object_floor(monkeypatch):
    monkeypatch.setattr(detection.config, "DL_BACKEND_URL", "http://detector.invalid")
    class Response:
        status_code = 200
        def json(self):
            return [{"xywh": [100, 100, 80, 80], "confidence": 0.2, "class_name": "cup"}]
    monkeypatch.setattr(detection.requests, "post", lambda *args, **kwargs: Response())
    detector = object.__new__(detection.ObjectDetector)
    detector._crypto = None
    detector._on_confidence = None
    assert detector._detect_remote(np.zeros((240, 320, 3), dtype=np.uint8), "cup", 1)


def test_active_loop_uses_eased_center_but_holds_for_raw_overflow(tmp_path, monkeypatch):
    from hal.drivers.tracking import tracker_service as module
    from hal.drivers.tracking.tracker_service import TrackerService, TrackingState
    from hal.drivers.motors.mock_service import MockMotionService
    monkeypatch.setenv("HAL_TRACKING_CONTROLS_PATH", str(tmp_path / "controls.json"))
    service = TrackerService()
    state = TrackingState(bbox=(100, 100, 100, 100), tracker=object())
    state.running.set()
    service._state = state
    measurements, commands, holds = [], [], []
    frames = iter([(100, 100, 100, 100), (140, 100, 100, 100), (0, 0, 640, 480)])
    current_box, clock = [None], [1.0]
    class Camera:
        @property
        def last_frame(self):
            try:
                current_box[0] = next(frames)
                clock[0] += 1 / 30
                return np.zeros((480, 640, 3), dtype=np.uint8)
            except StopIteration:
                state.running.clear()
                return None
    class CentroidFilter:
        vx = vy = 0
        def __init__(self, *args):
            pass
        def update(self, x, y, dt):
            measurements.append((x, y))
            return x, y, 0, 0, False
    class Follower:
        def read_initial_positions(self, service): pass
        def seed_goal_current(self): pass
        def start(self, service, running): pass
        def set_profile(self, *args): pass
        def command_fixed_camera(self, *args): commands.append(args)
        def hold(self): holds.append(state.bbox)
        def join(self, timeout): pass
        def clear_goal(self): pass
    service._follower = Follower()
    monkeypatch.setattr(module, "AlphaBetaFilter2D", CentroidFilter)
    monkeypatch.setattr(module, "vit_update", lambda *args: (True, current_box[0]))
    monkeypatch.setattr(module, "get_tracking_score", lambda *args: 0.9)
    monkeypatch.setattr(module.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    motion = MockMotionService()
    motion.start()
    try:
        service._track_loop_active(Camera(), motion)
    finally:
        motion.stop()
    assert measurements[0] == (150, 150)
    assert 150 < measurements[1][0] < 190
    assert len(commands) == 2
    assert holds == [(0, 0, 640, 480)]
    assert state.bbox == (0, 0, 640, 480)
