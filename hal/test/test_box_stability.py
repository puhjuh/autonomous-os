import math

import pytest

from hal.drivers.tracking.box_stability import BoxSmoother, DetectionResult, corrected_tracker


def test_jitter_smooths_position_and_size():
    s = BoxSmoother()
    assert s.update((100, 100, 100, 100), 0) == (100, 100, 100, 100)
    x, y, w, h = s.update((112, 108, 120, 110), 1 / 30)
    assert 100 < x < 112 and 100 < y < 108
    assert 100 < w < 120 and 100 < h < 110


def test_single_teleport_is_held_but_confirmed_motion_eases_to_new_location():
    s = BoxSmoother()
    original = s.update((100, 100, 100, 100), 0)
    assert s.update((600, 100, 300, 300), 0.03) == original
    assert s.update((100, 100, 100, 100), 0.06) == original
    assert s.update((600, 100, 100, 100), 0.09) == original
    assert s.update((605, 100, 100, 100), 0.12) == original
    assert s.update((606, 100, 100, 100), 0.189) == original
    assert 100 < s.update((607, 100, 100, 100), 0.19)[0] < 607
    previous = s.value[0]
    s.update((608, 100, 100, 100), 0.2)
    assert s.pending is None
    assert s.value[0] > previous


def test_smoothing_is_frame_rate_independent():
    def sample(fps):
        s = BoxSmoother()
        s.update((0, 0, 100, 100), 0)
        for n in range(1, fps + 1):
            box = s.update((30, 30, 120, 120), n / fps)
        return box
    assert sample(15) == sample(30)


@pytest.mark.parametrize("easing", ["exponential", "smooth_damp"])
@pytest.mark.parametrize("fps", [5, 15, 30, 120])
def test_step_settles_95_percent_in_selected_time_independent_of_fps(easing, fps):
    s = BoxSmoother(easing=easing, smoothing_time_s=0.4)
    s.update((0, 0, 100, 100), 0)
    # Width 100 keeps this 40-pixel step inside the jump gate.
    for n in range(1, int(0.4 * fps) + 1):
        s.update((40, 40, 100, 100), n / fps)
    moved_fraction = (s.value[0] - 50) / 40
    expected = 1 - math.exp(-3) if easing == "exponential" else 0.95
    assert moved_fraction == pytest.approx(expected, abs=1e-8)


@pytest.mark.parametrize("easing", ["exponential", "smooth_damp"])
def test_every_frame_retargets_moving_subject_without_stalling(easing):
    s = BoxSmoother(easing=easing, smoothing_time_s=0.3)
    s.update((0, 0, 100, 100), 0)
    previous = s.value[0]
    for n in range(1, 101):
        s.update((n * 4, 0, 100, 100), n / 30)
        assert previous < s.value[0] <= 50 + n * 4
        assert s.pending is None
        previous = s.value[0]
    assert s.value[0] > 400


@pytest.mark.parametrize("easing", ["exponential", "smooth_damp"])
def test_confirmed_jump_keeps_advancing_while_display_remains_far(easing):
    s = BoxSmoother(easing=easing, smoothing_time_s=1, jump_debounce_s=0.1)
    original = s.update((0, 0, 100, 100), 0)
    assert s.update((500, 0, 100, 100), 0.05) == original
    assert s.update((505, 0, 100, 100), 0.1) == original
    assert s.update((510, 0, 100, 100), 0.15)[0] < 100
    for n in range(4, 31):
        previous = s.value[0]
        s.update((510, 0, 100, 100), n * 0.05)
        assert previous < s.value[0] <= 560
        assert s.pending is None
    assert s.value[0] > 500


@pytest.mark.parametrize("fps", [10, 30, 120])
def test_jump_confirmation_requires_elapsed_time_not_sample_count(fps):
    s = BoxSmoother(easing="off", jump_debounce_s=0.2)
    original = s.update((0, 0, 100, 100), 0)
    for n in range(1, int(0.2 * fps) + 1):
        assert s.update((400, 0, 100, 100), n / fps) == original
    # First candidate arrives at 1/fps, so completion is one sample later.
    assert s.update((400, 0, 100, 100), 0.2 + 1 / fps) == (400, 0, 100, 100)


def test_inconsistent_jump_restarts_timer_and_return_clears_candidate():
    s = BoxSmoother(easing="off", jump_debounce_s=0.1)
    original = s.update((0, 0, 100, 100), 0)
    assert s.update((400, 0, 100, 100), 0.02) == original
    assert s.update((700, 0, 100, 100), 0.1) == original
    assert s.update((705, 0, 100, 100), 0.15) == original
    assert s.update((0, 0, 100, 100), 0.2) == original
    assert s.pending is s.pending_since is None
    assert s.update((700, 0, 100, 100), 0.21) == original
    assert s.update((700, 0, 100, 100), 0.31) == (700, 0, 100, 100)


@pytest.mark.parametrize("easing,time", [("off", 0.3), ("exponential", 0), ("smooth_damp", 0)])
def test_interpolation_bypass_still_retains_explicit_jump_debounce(easing, time):
    s = BoxSmoother(easing=easing, smoothing_time_s=time, jump_debounce_s=0.1)
    s.update((0, 0, 100, 100), 0)
    assert s.update((20, 0, 100, 100), 0.03) == (20, 0, 100, 100)
    assert s.update((400, 0, 100, 100), 0.05) == (20, 0, 100, 100)
    assert s.update((405, 0, 100, 100), 0.15) == (405, 0, 100, 100)
    assert s.velocity == (0.0,) * 4


def test_zero_debounce_accepts_a_jump_immediately_without_disabling_easing():
    s = BoxSmoother(jump_debounce_s=0)
    s.update((0, 0, 100, 100), 0)
    assert 0 < s.update((400, 0, 100, 100), 0.03)[0] < 400
    assert s.pending is None


def test_size_jump_is_confirmed_before_easing_size():
    s = BoxSmoother()
    original = s.update((0, 0, 100, 100), 0)
    assert s.update((-100, -100, 300, 300), 0.02) == original
    assert s.update((-100, -100, 300, 300), 0.119) == original
    box = s.update((-100, -100, 300, 300), 0.12)
    assert 100 < box[2] < 300
    assert s.value[0] == s.value[1] == 50


def test_settings_change_preserves_value_but_discards_pending_and_velocity():
    s = BoxSmoother(easing="smooth_damp")
    s.update((0, 0, 100, 100), 0)
    s.update((40, 0, 100, 100), 0.03)
    assert s.velocity[0] > 0
    s.update((500, 0, 100, 100), 0.04)
    assert s.pending is not None
    value = s.value
    s.configure("exponential", 0.6, 0.2)
    assert s.value == value
    assert s.velocity == (0.0,) * 4
    assert s.pending is s.pending_since is None
    assert s.update((500, 0, 100, 100), 0.05) == s._box()
    assert s.value == value
    assert s.pending_since == 0.05


def test_identical_settings_do_not_reset_a_live_transition_or_jump_timer():
    s = BoxSmoother(easing="smooth_damp")
    s.update((0, 0, 100, 100), 0)
    s.update((40, 0, 100, 100), 0.03)
    velocity = s.velocity
    s.update((500, 0, 100, 100), 0.04)
    for now in (0.06, 0.1, 0.14):
        s.configure("smooth_damp", 0.3, 0.1)
        assert s.velocity == velocity
        s.update((500, 0, 100, 100), now)
    assert s.pending is None
    assert s.target[0] == 550


@pytest.mark.parametrize("configuration", [
    ("invalid", 0.3, 0.1), ("exponential", -0.1, 0.1),
    ("exponential", float("inf"), 0.1), ("exponential", float("nan"), 0.1),
    ("exponential", 0.3, -0.1), ("exponential", 0.3, float("nan")),
    ("exponential", True, 0.1), ("exponential", 0.3, "0.1"),
])
def test_invalid_configuration_leaves_existing_behavior_intact(configuration):
    s = BoxSmoother()
    s.update((0, 0, 100, 100), 0)
    before = (s.easing, s.smoothing_time_s, s.jump_debounce_s, s.value)
    with pytest.raises(ValueError):
        s.configure(*configuration)
    assert (s.easing, s.smoothing_time_s, s.jump_debounce_s, s.value) == before


@pytest.mark.parametrize("bbox", [None, (1, 2, 3), (1, 2, 3, 4, 5),
                                    (1, 2, 0, 4), (1, 2, 3, -1),
                                    (float("nan"), 2, 3, 4),
                                    (1, float("inf"), 3, 4),
                                    (1.7e308, 2, 1e308, 4), (object(), 2, 3, 4)])
def test_invalid_box_is_ignored_without_touching_clock_or_state(bbox):
    s = BoxSmoother()
    assert s.update(bbox, 0) is None
    original = s.update((0, 0, 100, 100), 0)
    assert s.update(bbox, 0.1) == original
    assert s.timestamp == 0
    assert s.pending is None


@pytest.mark.parametrize("now", [float("nan"), float("inf"), None, "bad", -1])
def test_invalid_or_older_time_does_not_accumulate_elapsed_time(now):
    s = BoxSmoother()
    original = s.update((0, 0, 100, 100), 0)
    assert s.update((40, 0, 100, 100), now) == original
    assert s.timestamp == 0
    assert s.target[0] == 50


@pytest.mark.parametrize("easing", ["exponential", "smooth_damp"])
def test_zero_elapsed_time_is_safe_and_step_does_not_overshoot(easing):
    s = BoxSmoother(easing=easing, smoothing_time_s=0.3)
    s.update((0, 0, 100, 100), 0)
    assert s.update((40, 0, 100, 100), 0) == (0, 0, 100, 100)
    for n in range(1, 61):
        target = 90 if n <= 30 else 30
        before = s.value[0]
        s.update((target - 50, 0, 100, 100), n / 30)
        assert min(before, target) <= s.value[0] <= max(before, target)
        assert all(math.isfinite(v) for v in s.velocity)


@pytest.mark.parametrize("easing", ["exponential", "smooth_damp"])
def test_tiny_settling_time_is_safe(easing):
    s = BoxSmoother(easing=easing, smoothing_time_s=1e-300)
    s.update((0, 0, 100, 100), 0)
    assert s.update((40, 0, 100, 100), 0.03) == (40, 0, 100, 100)
    assert all(math.isfinite(v) for v in s.velocity)


def test_reset_and_stale_gap_snap_to_measurement_and_clear_motion_state():
    s = BoxSmoother(easing="smooth_damp")
    s.update((0, 0, 100, 100), 0)
    s.update((40, 0, 100, 100), 0.03)
    s.update((500, 0, 100, 100), 0.04)
    assert s.update((600, 0, 100, 100), 0.55) == (600, 0, 100, 100)
    assert s.pending is s.pending_since is None
    assert s.velocity == (0.0,) * 4
    s.reset()
    assert s.value is s.timestamp is s.target is None
    assert s.pending is s.pending_since is None
    assert s.velocity == (0.0,) * 4
    assert s.update((900, 0, 100, 100), 1) == (900, 0, 100, 100)


def test_legacy_time_constant_constructor_keeps_its_exponential_response():
    s = BoxSmoother(time_constant=0.12)
    s.update((0, 0, 100, 100), 0)
    s.update((40, 0, 100, 100), 0.03)
    assert (s.value[0] - 50) / 40 == pytest.approx(1 - math.exp(-0.03 / 0.12))


def test_detection_initializes_source_then_updates_current():
    source, current, tracker = object(), object(), object()
    calls = []
    result = DetectionResult((1, 2, 30, 40), source, 10)
    def initialize(t, frame, box):
        calls.append((t, frame, box))
        return True
    def update(t, frame):
        assert t is tracker and frame is current
        return True, (8, 9, 30, 40)
    assert corrected_tracker(result, current, lambda: tracker, initialize, update, 10.1) == (tracker, (8, 9, 30, 40))
    assert calls == [(tracker, source, result.bbox)]


def test_stale_or_failed_detection_cannot_replace_tracker():
    detection = DetectionResult((0, 0, 20, 20), object(), 0)
    def forbidden():
        raise AssertionError('stale result must not construct a tracker')
    assert corrected_tracker(detection, object(), forbidden, None, None, 3) is None
    assert corrected_tracker(detection, object(), object, lambda *a: True, lambda *a: (False, (0, 0, 0, 0)), 1) is None


def test_status_publishes_smoothed_box_without_changing_raw_safety_box():
    from hal.drivers.tracking.tracker_service import TrackerService, TrackingState
    service = TrackerService()
    state = TrackingState(bbox=(0, 0, 200, 200), display_bbox=(10, 10, 100, 100))
    state.running.set()
    service._state = state
    assert service.status['bbox'] == [10, 10, 100, 100]
    assert state.bbox == (0, 0, 200, 200)
    state.running.clear()
    assert service.status['bbox'] is None


def test_tracking_keeps_camera_active_without_preview_and_releases_on_failure():
    import pytest
    from hal.drivers.tracking.tracker_service import TrackerService
    class Camera:
        consumers = 0
        def acquire_consumer(self):
            self.consumers += 1
        def release_consumer(self):
            self.consumers -= 1
    camera = Camera()
    service = TrackerService()
    def run(cam, animation):
        assert cam.consumers == 1
        raise RuntimeError("test failure")
    service._track_loop_active = run
    with pytest.raises(RuntimeError, match="test failure"):
        service._track_loop(camera, None)
    assert camera.consumers == 0
