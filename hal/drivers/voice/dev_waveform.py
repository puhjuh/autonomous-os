"""Ephemeral, authorized microphone waveform for the local Lampy display.

This is a visualization of a current captured frame, not an audio recording.
No ambient or unaddressed data is retained, and snapshots expire promptly.
"""
import math
import threading
import time

import numpy as np


class WaveformPreview:
    POINTS = 128
    MAX_AGE = .35

    def __init__(self):
        self._lock = threading.Lock()
        self._frame = None

    def clear(self):
        with self._lock:
            self._frame = None

    def publish(self, samples, capture_id, authorized, threshold, now=None):
        """Publish 128 signed shape samples only for the current authorized capture."""
        if not authorized or not isinstance(capture_id, str) or not capture_id:
            self.clear()
            return False
        try:
            threshold = float(threshold)
            data = np.asarray(samples, dtype=np.float32).reshape(-1)
            if not math.isfinite(threshold) or threshold <= 0 or not data.size:
                self.clear()
                return False
            data = np.nan_to_num(data, copy=True, nan=0., posinf=0., neginf=0.)
            # Remove DC offset, then average contiguous short bins. These are
            # actual samples from the existing capture, not a synthetic wave.
            data -= data.mean()
            if data.size >= self.POINTS:
                edges = np.linspace(0, data.size, self.POINTS + 1, dtype=np.int32)
                points = np.add.reduceat(data, edges[:-1]) / np.diff(edges)
            else:
                points = np.interp(np.linspace(0, data.size - 1, self.POINTS),
                                   np.arange(data.size), data)
            # VAD threshold adapts display gain to the configured microphone.
            points = np.clip(points / (threshold * 4.), -1., 1.)
            result = tuple(round(float(value), 4) for value in points)
            stamp = time.monotonic() if now is None else float(now)
            if not math.isfinite(stamp):
                self.clear()
                return False
        except (TypeError, ValueError, OverflowError):
            self.clear()
            return False
        with self._lock:
            self._frame = (capture_id, stamp, result)
        return True

    def snapshot(self, capture_id, authorized, now=None):
        """Return a current matching frame; never replay old or unaddressed audio."""
        if not authorized or not isinstance(capture_id, str) or not capture_id:
            return None
        stamp = time.monotonic() if now is None else float(now)
        with self._lock:
            frame = self._frame
        if (frame is None or frame[0] != capture_id or not math.isfinite(stamp)
                or not 0 <= stamp - frame[1] <= self.MAX_AGE):
            return None
        return list(frame[2])
