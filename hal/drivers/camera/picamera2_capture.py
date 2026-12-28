"""System-Python MJPEG capture with a pause between autofocus cycles.

Run this as a child of RpicamVideoCaptureDevice, rather than importing the
system libcamera bindings into HAL's virtual environment. Only the JPEG output
is written to stdout; optional status contains focus metadata, never images.
Hardware imports are deferred so the scheduler and control mapping are testable
on computers without Picamera2.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time


logger = logging.getLogger(__name__)
_SCAN_TIMEOUT_S = 15.0
_SCAN_FRAME_BUDGET = 120
_POLL_INTERVAL_S = 0.1


def capture_controls(settings: dict, fps: int, available: dict, enums,
                     sensor_hdr: bool = False) -> dict:
    """Map rpicam settings to the same public libcamera controls.

    Missing automatic defaults can use the camera's own defaults, as rpicam
    does. A missing explicitly selected control must fail visibly instead of
    changing exposure, flicker correction, or HDR behind the user's back.
    IMX708 HDR is selected before opening the camera, not by HdrMode.
    """
    result = {}

    def put(key, value, required=False):
        if key in available:
            result[key] = value
        elif required:
            raise RuntimeError(f"Camera does not support requested {key} control")

    for key in ("AfMode", "AfTrigger"):
        if key not in available:
            raise RuntimeError(f"Camera does not support interval autofocus: missing {key}")
    frame_us = 1_000_000 // fps
    put("FrameDurationLimits", (frame_us, frame_us), required=True)
    put("AfMode", enums.AfModeEnum.Auto, required=True)
    if "AfRange" in available:
        put("AfRange", enums.AfRangeEnum.Normal)
    if "AfSpeed" in available:
        put("AfSpeed", enums.AfSpeedEnum.Normal)

    put("AeEnable", True)
    ev = settings.get("exposure_compensation", 0)
    put("ExposureValue", ev, required=ev != 0)
    exposure = settings.get("exposure_mode", "normal")
    put("AeExposureMode", {"normal": enums.AeExposureModeEnum.Normal,
                           "sport": enums.AeExposureModeEnum.Short}[exposure],
        required=exposure != "normal")
    metering = settings.get("metering", "centre")
    put("AeMeteringMode", {"centre": enums.AeMeteringModeEnum.CentreWeighted,
                           "spot": enums.AeMeteringModeEnum.Spot,
                           "average": enums.AeMeteringModeEnum.Matrix}[metering],
        required=metering != "centre")

    # New libcamera exposes independent auto/manual selectors. Older releases
    # select manual shutter/gain from a nonzero ExposureTime/AnalogueGain.
    shutter = settings.get("shutter_us", 0)
    gain = settings.get("gain", 0)
    if "ExposureTimeMode" in available:
        put("ExposureTimeMode", enums.ExposureTimeModeEnum.Manual if shutter
            else enums.ExposureTimeModeEnum.Auto)
    if "AnalogueGainMode" in available:
        put("AnalogueGainMode", enums.AnalogueGainModeEnum.Manual if gain
            else enums.AnalogueGainModeEnum.Auto)
    if shutter:
        put("ExposureTime", shutter, required=True)
    if gain:
        put("AnalogueGain", gain, required=True)

    put("AwbEnable", True)
    awb = settings.get("awb", "auto")
    put("AwbMode", {"auto": enums.AwbModeEnum.Auto,
                    "indoor": enums.AwbModeEnum.Indoor,
                    "daylight": enums.AwbModeEnum.Daylight}[awb],
        required=awb != "auto")
    flicker = settings.get("flicker_hz", 0)
    if flicker:
        put("AeFlickerMode", enums.AeFlickerModeEnum.Manual, required=True)
        put("AeFlickerPeriod", round(1_000_000 / (2 * flicker)), required=True)
    elif "AeFlickerMode" in available:
        put("AeFlickerMode", enums.AeFlickerModeEnum.Off)

    hdr = settings.get("hdr", "off")
    if hdr == "auto" and not sensor_hdr:
        if "HdrMode" not in available or not hasattr(enums, "HdrModeEnum"):
            raise RuntimeError("Camera does not support requested HDR mode")
        put("HdrMode", enums.HdrModeEnum.SingleExposure, required=True)
    elif "HdrMode" in available:
        put("HdrMode", enums.HdrModeEnum.Off)
    return result


def _set_imx708_sensor_hdr(enable: bool) -> None:
    """Use Raspberry Pi's device lookup, then verify its public HDR operation."""
    import fcntl
    from picamera2.devices.imx708 import IMX708
    from videodev2 import VIDIOC_G_CTRL, v4l2_control

    with IMX708(0) as sensor:
        sensor.set_sensor_hdr_mode(enable)
        # The upstream helper prints ioctl errors rather than raising them.
        # Read back the setting so an unsuccessful change cannot be silent.
        control = v4l2_control()
        control.id = 0x009A0915  # V4L2_CID_WIDE_DYNAMIC_RANGE
        fcntl.ioctl(sensor.device_fd, VIDIOC_G_CTRL, control)
        if control.value != int(enable):
            raise RuntimeError("IMX708 sensor did not accept the requested HDR mode")


def configure_sensor_hdr(settings: dict, picamera_class) -> bool:
    """Match rpicam's preference for Camera Module 3 sensor HDR."""
    camera_info = picamera_class.global_camera_info()
    model = next((info.get("Model", "") for info in camera_info
                  if info.get("Num", 0) == 0), "")
    sensor_hdr = "imx708" in model.lower()
    if sensor_hdr:
        # This must precede construction: sensor modes are cached on opening.
        _set_imx708_sensor_hdr(settings.get("hdr", "off") == "auto")
    return sensor_hdr


class AutofocusScheduler:
    """One asynchronous AF scan followed by a full interval with the lens held."""

    def __init__(self, camera, interval_s: int, stop_event,
                 clock=time.monotonic, scan_timeout_s=_SCAN_TIMEOUT_S):
        if type(interval_s) is not int or not 1 <= interval_s <= 30:
            raise ValueError("Interval autofocus requires an integer from 1 to 30 seconds")
        self.camera = camera
        self.interval_s = interval_s
        self.stop_event = stop_event
        self.clock = clock
        self.scan_timeout_s = scan_timeout_s
        self.autofocus_state = "idle"
        self.cycles_started = 0
        self.last_scan_started_monotonic = None
        self.last_scan_finished_monotonic = None
        self.next_scan_monotonic = None
        self._job = None
        self._metadata_lock = threading.Lock()
        self._lens_position = None
        self._metadata_af_state = None
        self._metadata_sequence = 0
        self._scan_metadata_sequence = 0

    def observe_metadata(self, metadata: dict) -> None:
        """Called by Picamera2's event thread; never run AF or wait here."""
        with self._metadata_lock:
            if "LensPosition" in metadata:
                self._lens_position = float(metadata["LensPosition"])
            if "AfState" in metadata:
                # AfState's published values: Idle, Scanning, Focused, Failed.
                self._metadata_af_state = {0: "idle", 1: "scanning",
                                           2: "focused", 3: "failed"}.get(
                    int(metadata["AfState"]), "unknown")
            self._metadata_sequence += 1

    def tick(self) -> None:
        if self.stop_event.is_set():
            self.stop()
            return
        if self.autofocus_state in {"stopped", "timeout", "error"}:
            return
        now = self.clock()
        if self._job is not None:
            try:
                success = self._job.get_result(timeout=0)
            except TimeoutError:
                if now - self.last_scan_started_monotonic >= self.scan_timeout_s:
                    self.fail("timeout")
                    raise TimeoutError("Autofocus scan exceeded its completion deadline")
                return
            except Exception:
                self.fail("error")
                raise
            self._job = None
            self.autofocus_state = "focused" if success else "failed"
            self.last_scan_finished_monotonic = now
            self.next_scan_monotonic = now + self.interval_s
            return
        if self.next_scan_monotonic is not None and now < self.next_scan_monotonic:
            return
        if self.stop_event.is_set():
            self.stop()
            return
        with self._metadata_lock:
            self._scan_metadata_sequence = self._metadata_sequence
        self._job = self.camera.autofocus_cycle(wait=False)
        self.cycles_started += 1
        self.last_scan_started_monotonic = now
        self.next_scan_monotonic = None
        self.autofocus_state = "scanning"

    def fail(self, state="error") -> None:
        self.autofocus_state = state
        self.next_scan_monotonic = None

    def stop(self) -> None:
        if self.autofocus_state not in {"timeout", "error"}:
            self.autofocus_state = "stopped"
        self.next_scan_monotonic = None

    def snapshot(self) -> dict:
        state = self.autofocus_state
        with self._metadata_lock:
            lens = self._lens_position
            if (state == "scanning" and self._metadata_af_state is not None
                    and self._metadata_sequence > self._scan_metadata_sequence):
                state = self._metadata_af_state
        return {"autofocus_state": state, "lens_position": lens,
                "cycles_started": self.cycles_started,
                "last_scan_started_monotonic": self.last_scan_started_monotonic,
                "last_scan_finished_monotonic": self.last_scan_finished_monotonic,
                "next_scan_monotonic": self.next_scan_monotonic}


class AtomicStatusWriter:
    """Atomically publish small focus metadata at most once per second."""

    def __init__(self, path, clock=time.monotonic):
        self.path = Path(path)
        self.clock = clock
        self._last_written = None

    def write(self, status: dict) -> bool:
        now = self.clock()
        if self._last_written is not None and now - self._last_written < 1:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".camera-focus-")
        try:
            with os.fdopen(fd, "w") as output:
                json.dump(status | {"pid": os.getpid(), "updated_monotonic": now}, output)
                output.flush()
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        self._last_written = now
        return True


def run_capture(args, stop_event, binary_output, picamera_class, encoder_class,
                output_class, enums, clock=time.monotonic) -> None:
    """Own one camera/video session; scheduler activity never restarts video."""
    if stop_event.is_set():
        return
    sensor_hdr = configure_sensor_hdr(args.settings, picamera_class)
    camera = picamera_class()
    # Raspberry Pi's AF tuning counts frames for lens settling and PDAF/CDAF
    # scans. Slow capture must get more wall time than the active 30 fps stream.
    scan_timeout_s = max(_SCAN_TIMEOUT_S, _SCAN_FRAME_BUDGET / args.fps)
    scheduler = AutofocusScheduler(camera, args.settings["autofocus_interval_s"],
                                   stop_event, clock=clock, scan_timeout_s=scan_timeout_s)
    status = AtomicStatusWriter(args.status_path, clock=clock)
    recording_attempted = False
    try:
        controls = capture_controls(args.settings, args.fps, camera.camera_controls,
                                    enums, sensor_hdr=sensor_hdr)
        configuration = camera.create_video_configuration(
            main={"size": (args.width, args.height), "format": "RGB888"},
            controls=controls, buffer_count=6)
        camera.configure(configuration)
        camera.pre_callback = lambda request: scheduler.observe_metadata(request.get_metadata())
        encoder = encoder_class(q=80, num_threads=2)
        output = output_class(binary_output)
        output.connectiondead = lambda error: stop_event.set()
        if stop_event.is_set():
            scheduler.stop()
            status.write(scheduler.snapshot())
            return
        recording_attempted = True
        camera.start_recording(encoder, output)
        while not stop_event.is_set():
            scheduler.tick()
            status.write(scheduler.snapshot())
            stop_event.wait(_POLL_INTERVAL_S)
        scheduler.stop()
        status.write(scheduler.snapshot())
    except Exception:
        if scheduler.autofocus_state != "timeout":
            scheduler.fail()
        status.write(scheduler.snapshot())
        raise
    finally:
        if recording_attempted:
            try:
                camera.stop_recording()
            except Exception:
                logger.exception("Could not stop Picamera2 recording cleanly")
        camera.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--width", required=True, type=int)
    parser.add_argument("--height", required=True, type=int)
    parser.add_argument("--fps", required=True, type=int)
    parser.add_argument("--settings-json", required=True)
    parser.add_argument("--status-path", required=True)
    args = parser.parse_args(argv)
    args.settings = json.loads(args.settings_json)
    if args.width <= 0 or args.height <= 0 or not 1 <= args.fps <= 40:
        parser.error("width/height must be positive and fps must be from 1 to 40")
    if (args.settings.get("autofocus_mode") != "continuous"
            or type(args.settings.get("autofocus_interval_s")) is not int
            or not 1 <= args.settings["autofocus_interval_s"] <= 30):
        parser.error("helper requires continuous autofocus and a 1–30 second interval")
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    stopped = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stopped.set())
    binary_output = sys.stdout.buffer
    try:
        # Libraries and IMX708 helpers may print diagnostics. Save the JPEG
        # destination first, then keep every ordinary print away from its pipe.
        with contextlib.redirect_stdout(sys.stderr):
            from libcamera import controls
            from picamera2 import Picamera2
            from picamera2.encoders import JpegEncoder
            from picamera2.outputs import FileOutput

            run_capture(args, stopped, binary_output, Picamera2, JpegEncoder,
                        FileOutput, controls)
        return 0
    except Exception:
        logger.exception("Interval autofocus capture failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
