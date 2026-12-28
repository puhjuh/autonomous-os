"""Linux UVC device inventory and hot-plug selection, independent of OpenCV."""
from dataclasses import dataclass
from pathlib import Path
import threading
import time


@dataclass(frozen=True)
class UsbCamera:
    id: str
    label: str
    node: str
    attached: int

    def payload(self):
        return {"id": self.id, "label": self.label, "node": self.node}


def discover_usb_cameras(by_id=Path("/dev/v4l/by-id"),
                         by_path=Path("/dev/v4l/by-path"),
                         sysfs=Path("/sys/class/video4linux")):
    """Deduplicate UVC capture nodes, excluding metadata and platform codecs."""
    devices = {}
    for directory in (by_id, by_path):
        try:
            links = sorted(directory.iterdir())
        except OSError:
            continue
        for link in links:
            if "usb" not in link.name.lower() or not link.name.endswith("-video-index0"):
                continue
            try:
                if not link.is_symlink():
                    continue
                node = link.resolve(strict=True)
                if not node.name.startswith("video") or not node.name[5:].isdigit():
                    continue
                if node in devices:
                    continue
                label = (sysfs / node.name / "name").read_text().strip()
                attached = link.lstat().st_mtime_ns
                devices[node] = UsbCamera(str(link), label or link.name, str(node), attached)
            except OSError:
                continue
    return sorted(devices.values(), key=lambda cam: (cam.attached, cam.id), reverse=True)


class UsbCameraSelection:
    """Auto means newest attached camera; a manual selection lasts while present."""
    def __init__(self, discover=discover_usb_cameras):
        self.discover = discover
        self.lock = threading.Lock()
        self.preferred = None
        self.active = None
        self.failed_until = {}

    def select(self, camera_id):
        with self.lock:
            if camera_id is not None and camera_id not in {c.id for c in self.discover()}:
                raise ValueError("Choose an attached USB camera or Auto")
            self.preferred = camera_id
            self.failed_until.clear()

    def desired(self):
        now = time.monotonic()
        with self.lock:
            cameras = self.discover()
            available = {c.id for c in cameras}
            if self.preferred not in available:
                self.preferred = None
            self.failed_until = {key: until for key, until in self.failed_until.items()
                                 if until > now and key[0] in available}
            if self.preferred:
                cameras.sort(key=lambda c: c.id != self.preferred)
            return next((c for c in cameras if (c.id, c.attached) not in self.failed_until), None)

    def failed(self, camera):
        with self.lock:
            self.failed_until[(camera.id, camera.attached)] = time.monotonic() + 15

    def set_active(self, camera):
        with self.lock:
            self.active = camera.id if camera else None

    def status(self):
        with self.lock:
            cameras = self.discover()
            return {"supported": True, "selected": self.preferred,
                    "active": self.active,
                    "devices": [c.payload() for c in cameras]}
