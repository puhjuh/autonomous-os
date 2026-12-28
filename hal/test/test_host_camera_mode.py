"""Regression: Linux USB cameras must not remain in bandwidth-limited YUYV."""
from unittest.mock import Mock
import pytest
pytest.importorskip('cv2')
from hal.drivers.camera import host_capture_device as host
from hal.drivers.camera.models import VideoCaptureDeviceInfo

@pytest.mark.parametrize('system', ['Linux', 'Darwin'])
def test_host_mode_negotiation(monkeypatch, system):
    cv = host.cv2
    values = {cv.CAP_PROP_FRAME_WIDTH: 640, cv.CAP_PROP_FRAME_HEIGHT: 480,
              cv.CAP_PROP_FPS: 10, cv.CAP_PROP_FOURCC: 0}
    cap = Mock()
    cap.isOpened.return_value = True
    def set_value(key, value):
        values[key] = value
        if key in (cv.CAP_PROP_FRAME_WIDTH, cv.CAP_PROP_FRAME_HEIGHT):
            values[cv.CAP_PROP_FOURCC] = 0
        return True
    cap.set.side_effect = set_value
    cap.get.side_effect = lambda key: values.get(key, 0)
    monkeypatch.setattr(host.platform, 'system', lambda: system)
    monkeypatch.setattr(cv, 'VideoCapture', lambda *args: cap)
    device = host.HostVideoCaptureDevice(VideoCaptureDeviceInfo(
        device_id='/dev/v4l/by-id/test-video-index0', max_width=1280, max_height=720))
    assert device._open() is cap
    assert (device.actual_width, device.actual_height) == (1280, 720)
    if system == 'Linux':
        assert values[cv.CAP_PROP_FOURCC] == cv.VideoWriter_fourcc(*'MJPG')
        assert device.actual_fps == 30
        values[cv.CAP_PROP_FOURCC] = 0
        device._open()
        assert values[cv.CAP_PROP_FOURCC] == cv.VideoWriter_fourcc(*'MJPG')
    else:
        assert values[cv.CAP_PROP_FOURCC] == 0
        assert device.actual_fps == 10


def test_mount_orientation_precedes_frame_delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(host.Path, "home", lambda: tmp_path)
    device = host.HostVideoCaptureDevice(VideoCaptureDeviceInfo(device_id=0))
    raw = host.np.arange(4 * 6 * 3, dtype=host.np.uint8).reshape(4, 6, 3)
    assert device._orient(raw, 1.) is raw
    device._mount_file.parent.mkdir(parents=True)
    device._mount_file.write_text("180")
    cam = Mock()
    cam.read.return_value = (True, raw)
    device._open = lambda: cam
    received = []
    def on_frame(info, response):
        received.append(response.frame)
        device._stopped.set()
    device.callbacks.add(on_frame)
    device.acquire_consumer()
    device._loop()
    assert device.applied_mount == 180
    for frame in (device.last_frame, device.last_frame_snapshot[0], received[0]):
        host.np.testing.assert_array_equal(frame, raw[::-1, ::-1])
    with device._mount_file.open("w") as f:
        f.write("90")
    host.np.testing.assert_array_equal(device._orient(raw, device._mount_check+1), raw[::-1, ::-1])
    device._mount_file.write_text("0")
    assert device._orient(raw, device._mount_check+1) is raw
