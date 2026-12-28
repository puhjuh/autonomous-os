"""Interval AF cadence and camera/session behavior without camera hardware."""
import io
import json
import os
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hal.drivers.camera import picamera2_capture as helper


ENUMS = SimpleNamespace(
    AfModeEnum=SimpleNamespace(Auto=1),
    AfRangeEnum=SimpleNamespace(Normal=0),
    AfSpeedEnum=SimpleNamespace(Normal=0),
    AeExposureModeEnum=SimpleNamespace(Normal=0, Short=1),
    AeMeteringModeEnum=SimpleNamespace(CentreWeighted=0, Spot=1, Matrix=2),
    ExposureTimeModeEnum=SimpleNamespace(Auto=0, Manual=1),
    AnalogueGainModeEnum=SimpleNamespace(Auto=0, Manual=1),
    AwbModeEnum=SimpleNamespace(Auto=0, Indoor=4, Daylight=5),
    AeFlickerModeEnum=SimpleNamespace(Off=0, Manual=1),
    HdrModeEnum=SimpleNamespace(Off=0, SingleExposure=3),
)
AVAILABLE = {key: None for key in (
    "FrameDurationLimits", "AfMode", "AfTrigger", "AfRange", "AfSpeed",
    "AeEnable", "ExposureValue", "AeExposureMode", "AeMeteringMode",
    "ExposureTimeMode", "AnalogueGainMode", "ExposureTime", "AnalogueGain",
    "AwbEnable", "AwbMode", "AeFlickerMode", "AeFlickerPeriod", "HdrMode")}


class Clock:
    now = 100.0
    def __call__(self):
        return self.now


class Job:
    def __init__(self):
        self.finished = False
        self.success = True
        self.error = None
        self.polls = 0
    def get_result(self, timeout):
        assert timeout == 0
        self.polls += 1
        if self.error:
            raise self.error
        if not self.finished:
            raise TimeoutError()
        return self.success


@pytest.fixture
def scheduled():
    clock = Clock()
    camera = Mock()
    camera.autofocus_cycle.side_effect = lambda **kwargs: Job()
    stop = threading.Event()
    scheduler = helper.AutofocusScheduler(camera, 5, stop, clock=clock)
    return scheduler, camera, stop, clock


def test_completed_scan_holds_lens_for_entire_interval(scheduled):
    scheduler, camera, _, clock = scheduled
    scheduler.tick()
    camera.autofocus_cycle.assert_called_once_with(wait=False)
    assert scheduler.snapshot()["cycles_started"] == 1
    scheduler.observe_metadata({"LensPosition": 2.5, "AfState": 1})
    assert scheduler.snapshot()["autofocus_state"] == "scanning"
    clock.now = 102
    scheduler._job.finished = True
    scheduler.tick()
    assert scheduler.snapshot() == {
        "autofocus_state": "focused", "lens_position": 2.5,
        "cycles_started": 1, "last_scan_started_monotonic": 100,
        "last_scan_finished_monotonic": 102, "next_scan_monotonic": 107}
    clock.now = 106.99
    scheduler.tick()
    camera.autofocus_cycle.assert_called_once()
    camera.set_controls.assert_not_called()
    clock.now = 107
    scheduler.tick()
    assert camera.autofocus_cycle.call_count == 2
    assert scheduler.snapshot()["next_scan_monotonic"] is None


def test_pending_scan_does_not_overlap_even_after_interval_elapsed(scheduled):
    scheduler, camera, _, clock = scheduled
    scheduler.tick()
    for now in (103, 106, 110, 114.9):
        clock.now = now
        scheduler.tick()
    assert camera.autofocus_cycle.call_count == 1
    assert scheduler.snapshot()["last_scan_finished_monotonic"] is None


@pytest.mark.parametrize("success,state", [(True, "focused"), (False, "failed")])
def test_success_and_failure_both_start_interval_at_completion(scheduled, success, state):
    scheduler, camera, _, clock = scheduled
    scheduler.tick()
    scheduler._job.finished = True
    scheduler._job.success = success
    clock.now = 104
    scheduler.tick()
    assert scheduler.snapshot()["autofocus_state"] == state
    assert scheduler.snapshot()["next_scan_monotonic"] == 109
    assert camera.autofocus_cycle.call_count == 1


def test_stuck_scan_times_out_without_enqueuing_another(scheduled):
    scheduler, camera, _, clock = scheduled
    scheduler.tick()
    clock.now = 115
    with pytest.raises(TimeoutError, match="completion deadline"):
        scheduler.tick()
    assert scheduler.snapshot()["autofocus_state"] == "timeout"
    assert scheduler.snapshot()["next_scan_monotonic"] is None
    assert camera.autofocus_cycle.call_count == 1
    scheduler.stop()
    assert scheduler.snapshot()["autofocus_state"] == "timeout"
    scheduler._job.finished = True
    clock.now = 200
    scheduler.tick()
    assert scheduler.snapshot()["autofocus_state"] == "timeout"
    assert camera.autofocus_cycle.call_count == 1


def test_job_error_is_exposed_without_retrying_inside_session(scheduled):
    scheduler, camera, _, _ = scheduled
    scheduler.tick()
    scheduler._job.error = RuntimeError("sensor error")
    with pytest.raises(RuntimeError, match="sensor error"):
        scheduler.tick()
    assert scheduler.snapshot()["autofocus_state"] == "error"
    assert camera.autofocus_cycle.call_count == 1


@pytest.mark.parametrize("during_scan", [False, True])
def test_stop_never_triggers_or_waits_for_focus(scheduled, during_scan):
    scheduler, camera, stop, clock = scheduled
    if during_scan:
        scheduler.tick()
    stop.set()
    clock.now = 200
    scheduler.tick()
    assert scheduler.snapshot()["autofocus_state"] == "stopped"
    assert scheduler.snapshot()["next_scan_monotonic"] is None
    assert camera.autofocus_cycle.call_count == int(during_scan)
    if during_scan:
        assert scheduler._job.polls == 0


@pytest.mark.parametrize("interval", [0, -1, 31, 2.5, True])
def test_scheduler_rejects_invalid_or_zero_intervals(interval):
    with pytest.raises(ValueError):
        helper.AutofocusScheduler(Mock(), interval, threading.Event())


def test_automatic_controls_and_camera_rate_match_rpicam_defaults():
    actual = helper.capture_controls({}, 30, AVAILABLE, ENUMS)
    assert actual == {
        "FrameDurationLimits": (33333, 33333), "AfMode": 1,
        "AfRange": 0, "AfSpeed": 0, "AeEnable": True,
        "ExposureValue": 0, "AeExposureMode": 0, "AeMeteringMode": 0,
        "ExposureTimeMode": 0, "AnalogueGainMode": 0,
        "AwbEnable": True, "AwbMode": 0, "AeFlickerMode": 0, "HdrMode": 0}
    assert "LensPosition" not in actual
    assert "AfTrigger" not in actual


def test_explicit_controls_preserve_partial_manual_exposure_and_sport_mode():
    settings = {"exposure_compensation": -1.25, "exposure_mode": "sport",
                "shutter_us": 12000, "gain": 2.5, "awb": "indoor"}
    actual = helper.capture_controls(settings, 20, AVAILABLE, ENUMS)
    assert actual["ExposureValue"] == -1.25
    assert actual["AeExposureMode"] == 1
    assert actual["ExposureTime"] == 12000
    assert actual["ExposureTimeMode"] == 1
    assert actual["AnalogueGain"] == 2.5
    assert actual["AnalogueGainMode"] == 1
    assert actual["AwbMode"] == 4
    actual = helper.capture_controls({"gain": 2.5}, 20, AVAILABLE, ENUMS)
    assert actual["ExposureTimeMode"] == 0
    assert "ExposureTime" not in actual
    assert actual["AnalogueGainMode"] == 1
    older = {key: value for key, value in AVAILABLE.items()
             if key not in {"ExposureTimeMode", "AnalogueGainMode"}}
    actual = helper.capture_controls(settings, 20, older, ENUMS)
    assert actual["ExposureTime"] == 12000
    assert actual["AnalogueGain"] == 2.5


@pytest.mark.parametrize("metering,expected", [("centre", 0), ("spot", 1), ("average", 2)])
def test_metering_mapping(metering, expected):
    assert helper.capture_controls({"metering": metering}, 30, AVAILABLE, ENUMS)["AeMeteringMode"] == expected


@pytest.mark.parametrize("awb,expected", [("auto", 0), ("indoor", 4), ("daylight", 5)])
def test_white_balance_mapping(awb, expected):
    assert helper.capture_controls({"awb": awb}, 30, AVAILABLE, ENUMS)["AwbMode"] == expected


@pytest.mark.parametrize("hz,period", [(50, 10000), (60, 8333)])
def test_flicker_mapping_uses_half_period_microseconds(hz, period):
    actual = helper.capture_controls({"flicker_hz": hz}, 30, AVAILABLE, ENUMS)
    assert actual["AeFlickerMode"] == 1
    assert actual["AeFlickerPeriod"] == period


def test_hdr_prefers_sensor_hdr_and_otherwise_uses_single_exposure():
    actual = helper.capture_controls({"hdr": "auto"}, 30, AVAILABLE, ENUMS)
    assert actual["HdrMode"] == 3
    actual = helper.capture_controls({"hdr": "auto"}, 30, AVAILABLE, ENUMS, sensor_hdr=True)
    assert actual["HdrMode"] == 0


@pytest.mark.parametrize("missing,settings", [
    ("AfMode", {}), ("AfTrigger", {}), ("FrameDurationLimits", {}),
    ("ExposureValue", {"exposure_compensation": 1}),
    ("AeExposureMode", {"exposure_mode": "sport"}),
    ("AeMeteringMode", {"metering": "spot"}),
    ("ExposureTime", {"shutter_us": 1000}),
    ("AnalogueGain", {"gain": 2}), ("AwbMode", {"awb": "daylight"}),
    ("AeFlickerMode", {"flicker_hz": 60}),
    ("AeFlickerPeriod", {"flicker_hz": 50}), ("HdrMode", {"hdr": "auto"}),
])
def test_unsupported_requested_controls_fail_explicitly(missing, settings):
    available = {key: value for key, value in AVAILABLE.items() if key != missing}
    with pytest.raises(RuntimeError):
        helper.capture_controls(settings, 30, available, ENUMS)


def test_missing_optional_auto_defaults_use_hardware_defaults():
    available = {key: None for key in ("AfMode", "AfTrigger", "FrameDurationLimits")}
    assert helper.capture_controls({}, 5, available, ENUMS) == {
        "FrameDurationLimits": (200000, 200000), "AfMode": 1}


@pytest.mark.parametrize("hdr,enable", [("off", False), ("auto", True)])
def test_imx708_sensor_hdr_is_set_before_camera_construction(monkeypatch, hdr, enable):
    picamera = Mock()
    picamera.global_camera_info.return_value = [{"Num": 0, "Model": "imx708_wide"}]
    setter = Mock()
    monkeypatch.setattr(helper, "_set_imx708_sensor_hdr", setter)
    assert helper.configure_sensor_hdr({"hdr": hdr}, picamera) is True
    setter.assert_called_once_with(enable)
    picamera.assert_not_called()


def test_other_sensors_skip_imx708_operation(monkeypatch):
    picamera = Mock()
    picamera.global_camera_info.return_value = [{"Num": 0, "Model": "imx219"}]
    setter = Mock()
    monkeypatch.setattr(helper, "_set_imx708_sensor_hdr", setter)
    assert helper.configure_sensor_hdr({"hdr": "auto"}, picamera) is False
    setter.assert_not_called()


def test_status_is_atomic_rate_limited_and_contains_no_image(tmp_path, monkeypatch):
    clock = Clock()
    path = tmp_path / "focus/status.json"
    writer = helper.AtomicStatusWriter(path, clock=clock)
    replace = Mock(wraps=os.replace)
    monkeypatch.setattr(helper.os, "replace", replace)
    assert writer.write({"autofocus_state": "scanning"}) is True
    clock.now = 100.99
    assert writer.write({"autofocus_state": "focused"}) is False
    assert json.loads(path.read_text())["autofocus_state"] == "scanning"
    clock.now = 101
    assert writer.write({"autofocus_state": "focused"}) is True
    assert json.loads(path.read_text()) == {
        "autofocus_state": "focused", "pid": os.getpid(), "updated_monotonic": 101}
    assert replace.call_count == 2
    assert not list(path.parent.glob(".camera-focus-*"))


class CaptureEvent:
    def __init__(self, clock, camera, timeout=False):
        self.clock = clock
        self.camera = camera
        self.timeout = timeout
        self.stopped = False
        self.waits = 0
    def set(self):
        self.stopped = True
    def is_set(self):
        return self.stopped
    def wait(self, seconds):
        self.waits += 1
        self.clock.now += 16 if self.timeout else 1
        if not self.timeout:
            self.camera.job.finished = True
        if self.waits == 3:
            self.set()


class Camera:
    camera_controls = AVAILABLE
    @classmethod
    def global_camera_info(cls):
        return [{"Num": 0, "Model": "test"}]
    def __init__(self):
        self.job = Job()
        self.create_video_configuration = Mock(return_value={})
        self.configure = Mock()
        self.start_recording = Mock()
        self.stop_recording = Mock()
        self.close = Mock()
        self.autofocus_cycle = Mock(return_value=self.job)


@pytest.mark.parametrize("timeout", [False, True])
def test_capture_keeps_one_video_session_and_cleans_up_on_stop_or_timeout(tmp_path, timeout):
    clock = Clock()
    camera = Camera()
    camera_class = Mock(return_value=camera)
    camera_class.global_camera_info = Camera.global_camera_info
    event = CaptureEvent(clock, camera, timeout=timeout)
    args = SimpleNamespace(width=1280, height=720, fps=30,
                           settings={"autofocus_interval_s": 5},
                           status_path=tmp_path / "status.json")
    encoder = Mock()
    output = Mock()
    if timeout:
        with pytest.raises(TimeoutError):
            helper.run_capture(args, event, io.BytesIO(), camera_class,
                               encoder, output, ENUMS, clock=clock)
    else:
        helper.run_capture(args, event, io.BytesIO(), camera_class,
                           encoder, output, ENUMS, clock=clock)
    camera.configure.assert_called_once()
    camera.start_recording.assert_called_once()
    camera.stop_recording.assert_called_once()
    camera.close.assert_called_once()
    camera.autofocus_cycle.assert_called_once_with(wait=False)
    encoder.assert_called_once_with(q=80, num_threads=2)
    assert json.loads(args.status_path.read_text())["autofocus_state"] == ("timeout" if timeout else "stopped")


def test_configuration_failure_releases_camera(tmp_path):
    camera = Camera()
    camera.configure.side_effect = RuntimeError("bad configuration")
    camera_class = Mock(return_value=camera)
    camera_class.global_camera_info = Camera.global_camera_info
    args = SimpleNamespace(width=1280, height=720, fps=30,
                           settings={"autofocus_interval_s": 5},
                           status_path=tmp_path / "status.json")
    with pytest.raises(RuntimeError, match="bad configuration"):
        helper.run_capture(args, threading.Event(), io.BytesIO(), camera_class,
                           Mock(), Mock(), ENUMS)
    camera.start_recording.assert_not_called()
    camera.stop_recording.assert_not_called()
    camera.close.assert_called_once()
    assert json.loads(args.status_path.read_text())["autofocus_state"] == "error"


def test_partial_recording_failure_still_stops_encoder_and_closes_camera(tmp_path):
    camera = Camera()
    camera.start_recording.side_effect = RuntimeError("encoder failed")
    camera_class = Mock(return_value=camera)
    camera_class.global_camera_info = Camera.global_camera_info
    args = SimpleNamespace(width=1280, height=720, fps=30,
                           settings={"autofocus_interval_s": 5},
                           status_path=tmp_path / "status.json")
    with pytest.raises(RuntimeError, match="encoder failed"):
        helper.run_capture(args, threading.Event(), io.BytesIO(), camera_class,
                           Mock(), Mock(), ENUMS)
    camera.stop_recording.assert_called_once()
    camera.close.assert_called_once()
    camera.autofocus_cycle.assert_not_called()


def test_stopped_capture_does_not_open_camera_or_change_sensor(tmp_path):
    stop = threading.Event()
    stop.set()
    camera_class = Mock()
    args = SimpleNamespace(width=1280, height=720, fps=30,
                           settings={"autofocus_interval_s": 5},
                           status_path=tmp_path / "status.json")
    helper.run_capture(args, stop, io.BytesIO(), camera_class, Mock(), Mock(), ENUMS)
    camera_class.global_camera_info.assert_not_called()
    camera_class.assert_not_called()


def test_slow_capture_gives_frame_based_autofocus_time_to_finish(tmp_path):
    clock = Clock()
    camera = Camera()
    camera_class = Mock(return_value=camera)
    camera_class.global_camera_info = Camera.global_camera_info
    # Keep a scan pending for 48 seconds at 1 fps, then request shutdown.
    event = CaptureEvent(clock, camera, timeout=True)
    args = SimpleNamespace(width=1280, height=720, fps=1,
                           settings={"autofocus_interval_s": 5},
                           status_path=tmp_path / "status.json")
    helper.run_capture(args, event, io.BytesIO(), camera_class,
                       Mock(), Mock(), ENUMS, clock=clock)
    camera.autofocus_cycle.assert_called_once_with(wait=False)
    camera.close.assert_called_once()
    assert json.loads(args.status_path.read_text())["autofocus_state"] == "stopped"
