"""In-memory counters for voice pipeline diagnosis; never stores sound or text."""
import threading


class VadDiagnostics:
    KEYS = ('frames', 'above_threshold', 'webrtc_checks', 'webrtc_passes',
            'holdoff_starts', 'holdoff_resets', 'holdoff_reached',
            'silero_checks', 'silero_passes', 'silero_rejections',
            'self_audio_frames', 'session_attempts', 'stt_connected',
            'stt_connect_failures', 'stt_connect_exceptions', 'capture_begun',
            'session_errors')

    def __init__(self):
        self._lock = threading.Lock()
        self._counts = dict.fromkeys(self.KEYS, 0)

    def add(self, key):
        if key not in self._counts:
            raise ValueError('Unknown diagnostic counter')
        with self._lock:
            self._counts[key] += 1

    def snapshot(self):
        with self._lock:
            return dict(self._counts)
