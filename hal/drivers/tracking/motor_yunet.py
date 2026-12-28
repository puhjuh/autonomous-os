"""Single low-priority YuNet worker. Private socket pair, no frame backlog or files."""
import atexit
import json
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import time
import threading


WIDTH = 384
SHAPE = struct.Struct("!HH")
SIZE = struct.Struct("!I")


def receive(sock, count):
    data = bytearray(count)
    view = memoryview(data)
    while view:
        n = sock.recv_into(view)
        if not n:
            raise EOFError
        view = view[n:]
    return data


def serve(fd, model, threshold):
    # Change scheduling and OpenCV settings only inside this child.
    if sys.platform.startswith("linux"):
        os.nice(8)
    import cv2
    import numpy as np
    cv2.setNumThreads(1)
    detector = cv2.FaceDetectorYN.create(model, "", (320, 320),
        score_threshold=float(threshold), nms_threshold=.3, top_k=50)
    with socket.socket(fileno=int(fd)) as channel:
        channel.sendall(b"R")
        while True:
            width, height = SHAPE.unpack(receive(channel, SHAPE.size))
            if not 0 < width <= WIDTH or not 0 < height <= 1024:
                raise ValueError("Invalid detector input")
            buf = receive(channel, width * height * 3)
            image = np.frombuffer(buf, dtype=np.uint8).reshape(height, width, 3)
            detector.setInputSize((width, height))
            _, rows = detector.detect(image)
            del image, buf
            result = json.dumps([] if rows is None else rows.tolist(), allow_nan=False).encode()
            channel.sendall(SIZE.pack(len(result)) + result)


class CameraDemand:
    """One consumer per camera, released after the motor reader goes quiet."""
    def __init__(self):
        self.lock = threading.Lock()
        self.camera = None
        self.until = 0.

    def renew(self, camera):
        with self.lock:
            self.until = time.monotonic() + .75
            if self.camera is camera:
                return
            if self.camera is not None:
                self.camera.release_consumer()
                self.camera = None
            if hasattr(camera, 'acquire_consumer') and hasattr(camera, 'release_consumer'):
                camera.acquire_consumer()
                self.camera = camera
                self._schedule(.75, camera)

    def _schedule(self, delay, camera):
        timer = threading.Timer(delay, self._expire, args=(camera,))
        timer.daemon = True
        timer.start()

    def _expire(self, camera):
        with self.lock:
            if self.camera is not camera:
                return
            remaining = self.until - time.monotonic()
            if remaining > 0:
                self._schedule(remaining, camera)
            else:
                camera.release_consumer()
                self.camera = None


class MotorDetector:
    """Caller holds the existing nonblocking inference lock for one request."""
    def __init__(self, model, threshold, *, blaze=False):
        self.blaze = blaze
        self.model = model
        self.threshold = threshold
        self.proc = self.channel = None
        self.retry = 0.
        self.started = None
        self.ready = False
        atexit.register(self.close)

    def close(self):
        if self.channel is not None:
            self.channel.close()
            self.channel = None
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=.1)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc.wait()
            self.proc = None
        self.ready = False

    def warm(self):
        now = time.monotonic()
        if self.proc is None:
            if now < self.retry:
                return False
            self.started = now
            self.retry = now + 5
            self.channel, child = socket.socketpair()
            try:
                with child:
                    self.proc = subprocess.Popen(
                        [sys.executable, "-B", "-u", str(Path(__file__).resolve().with_name("motor_blazeface.py") if self.blaze else Path(__file__).resolve()),
                         str(child.fileno()), str(self.model), str(self.threshold)],
                        pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL,
                        env=dict(os.environ, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1"))
                self.channel.settimeout(.20)
            except OSError:
                self.close()
                raise
        if self.proc.poll() is not None or (not self.ready and now-self.started > 5):
            self.close()
            return False
        if not self.ready and select.select([self.channel], [], [], 0)[0]:
            self.ready = self.channel.recv(1) == b"R"
        return self.ready

    def detect(self, frame):
        import cv2
        h, w = frame.shape[:2]
        if self.blaze:
            scale = 128 / max(w,h)
            width = max(1, round(w * scale))
        else:
            width = min(w, WIDTH)
            scale = width / w
        height = max(1, round(h * scale))
        if (width,height) != (w,h):
            frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
        if frame.shape != (height, width, 3) or frame.dtype.name != "uint8" or height > 1024:
            raise ValueError("Expected BGR8 camera image")
        try:
            self.channel.sendall(SHAPE.pack(width, height) + frame.tobytes())
            size, = SIZE.unpack(receive(self.channel, SIZE.size))
            if size > 65536:
                raise ValueError("Invalid detector result")
            rows = json.loads(receive(self.channel, size))
            if self.blaze:
                # Exact inverse of both rounded resize dimensions.
                return [[x*w/width,y*h/height,bw*w/width,bh*h/height,score]
                        for x,y,bw,bh,score in rows], 1.
            return rows, scale
        except (OSError, EOFError, ValueError):
            self.close()
            self.retry = time.monotonic()+2.
            raise


if __name__ == "__main__":
    try:
        serve(*sys.argv[1:])
    except (EOFError, BrokenPipeError, ConnectionResetError):
        pass
