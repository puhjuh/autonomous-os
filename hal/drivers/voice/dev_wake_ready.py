"""Wake-only ready signal; retains IDs and deadlines, never speech content."""
import re
import threading
import time


def is_bare_wake(text, phrases, excluded=()):
    """Match only an exact normalized wake phrase, never an attached command."""
    def normalize(value):
        return ' '.join(re.sub(r'[^\w\s]', '', value.casefold()).split())
    if not isinstance(text, str):
        return False
    candidate = normalize(text)
    if not candidate or candidate in {normalize(x) for x in excluded}:
        return False
    return candidate in {normalize(x) for x in phrases if isinstance(x, str)}


class WakeReady:
    """A pending capture becomes ready only when the caller rearms the mic."""
    def __init__(self, timeout=20., clock=time.monotonic):
        self._lock = threading.Lock()
        self._clock = clock
        self._timeout = max(0., float(timeout))
        self._session = self._pending = self._ready = None
        self._until = 0.
        self._duration = 0.

    def clear(self):
        with self._lock:
            self._session = self._pending = self._ready = None
            self._until = 0.
            self._duration = 0.

    def cancel(self, capture_id):
        """Invalidate only the observed generation, never a newer capture."""
        with self._lock:
            if not capture_id or capture_id != self._session:
                return False
            self._session = self._pending = self._ready = None
            self._until = 0.
            self._duration = 0.
            return True

    def begin(self, capture_id):
        with self._lock:
            self._session = capture_id
            self._pending = self._ready = None
            self._until = 0.
            self._duration = 0.

    def prepare(self, capture_id):
        with self._lock:
            if capture_id != self._session or not capture_id:
                return False
            self._pending = capture_id
            return True

    def arm(self, allowed, focus_remaining=None):
        """Called only after finalization, cooldown, and mic rearm checks."""
        with self._lock:
            duration = self._timeout if focus_remaining is None else min(self._timeout, max(0., focus_remaining))
            if not allowed or duration <= 0 or self._pending != self._session or not self._pending:
                self._pending = self._ready = None
                self._until = 0.
                self._duration = 0.
                return None
            self._ready, self._pending = self._pending, None
            self._duration = duration
            self._until = self._clock() + duration
            return self._ready

    def snapshot(self, allowed=True):
        with self._lock:
            if not allowed or self._clock() >= self._until:
                self._ready = None
                self._until = 0.
                self._duration = 0.
            return self._ready

    def countdown(self, capture_id, focus_remaining):
        """Actual remaining ready/focus time for one generation, never a new timer."""
        with self._lock:
            remaining = min(self._until - self._clock(), max(0., focus_remaining))
            if not capture_id or capture_id != self._ready or remaining <= 0 or self._duration <= 0:
                return None
            return remaining, self._duration
