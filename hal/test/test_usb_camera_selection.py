from pathlib import Path
from unittest.mock import Mock

import pytest

from hal.drivers.camera.usb_devices import UsbCamera, UsbCameraSelection, discover_usb_cameras


def test_inventory_excludes_metadata_and_deduplicates(tmp_path):
    node = tmp_path / "video0"
    node.touch()
    meta = tmp_path / "video1"
    meta.touch()
    by_id, by_path, sysfs = (tmp_path / n for n in ("by-id", "by-path", "sysfs"))
    for d in (by_id, by_path, sysfs):
        d.mkdir()
    (sysfs / node.name).mkdir()
    (sysfs / node.name / "name").write_text("Camera A")
    (by_id / "usb-camera-video-index0").symlink_to(node)
    (by_id / "usb-camera-video-index1").symlink_to(meta)
    (by_path / "pci-usb-video-index0").symlink_to(node)
    (by_path / "platform-codec-video-index0").symlink_to(meta)
    cameras = discover_usb_cameras(by_id, by_path, sysfs)
    assert len(cameras) == 1
    assert cameras[0].label == "Camera A"
    assert cameras[0].id == str(by_id / "usb-camera-video-index0")


def test_auto_manual_disconnect_replug_and_failed_camera():
    a = UsbCamera("A", "Camera A", "/dev/video0", 1)
    b = UsbCamera("B", "Camera B", "/dev/video2", 2)
    cameras = [a]
    manager = UsbCameraSelection(lambda: list(cameras))
    assert manager.desired() == a
    cameras[:] = [b, a]
    assert manager.desired() == b
    manager.select("A")
    assert manager.desired() == a
    manager.set_active(a)
    assert manager.status()["active"] == "A"
    with pytest.raises(ValueError):
        manager.select("/not/a/camera")
    cameras[:] = [b]
    assert manager.desired() == b
    assert manager.status()["selected"] is None
    cameras[:] = [b, a]
    manager.failed(b)
    assert manager.desired() == a
    replug = UsbCamera("B", "Camera B", "/dev/video4", 3)
    cameras[:] = [replug, a]
    assert manager.desired() == replug
    manager.select(None)
    cameras.clear()
    assert manager.desired() is None


def test_host_loop_switches_device_without_restart(monkeypatch):
    pytest.importorskip("cv2")
    from hal.drivers.camera import host_capture_device as host
    from hal.drivers.camera.models import VideoCaptureDeviceInfo
    monkeypatch.setenv("HAL_USB_CAMERA_AUTO", "1")
    monkeypatch.setattr(host.platform, "system", lambda: "Linux")
    device = host.HostVideoCaptureDevice(VideoCaptureDeviceInfo(device_id=0))
    a = UsbCamera("A", "First", "/dev/video0", 1)
    b = UsbCamera("B", "Second", "/dev/video2", 2)
    devices = [a]
    device._usb_selection = UsbCameraSelection(lambda: list(devices))
    caps = []
    frames = []
    clock = iter(range(1000))
    monkeypatch.setattr(host.time, "monotonic", lambda: float(next(clock)))
    def open_camera():
        cap = Mock()
        cap.read.return_value = (True, host.np.zeros((4, 6, 3), dtype=host.np.uint8))
        caps.append((device._open_device, cap))
        return cap
    monkeypatch.setattr(device, "_open", open_camera)
    def frame_callback(info, frame):
        frames.append(device.camera_devices()["active"])
        if len(frames) == 1:
            devices[:] = [b, a]
        else:
            device._stopped.set()
    device.callbacks.add(frame_callback)
    device.acquire_consumer()
    device._loop()
    assert frames == ["A", "B"]
    assert [name for name, _ in caps] == ["A", "B"]
    assert all(cap.release.called for _, cap in caps)
    assert device.last_frame is None
