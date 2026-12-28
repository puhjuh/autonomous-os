"""Short-lived development transcript; stored in memory only."""
import threading
import time


class TranscriptPreview:
    MAX_CHARS = 200
    MAX_AGE = 6.0

    def __init__(self):
        self._lock = threading.Lock()
        self._session = None
        self._text = ''
        self._final = False
        self._at = 0.0

    def begin(self, session):
        with self._lock:
            self._session = session
            self._text, self._final, self._at = '', False, 0.0

    def update(self, session, text, final=False, now=None):
        if not isinstance(text, str):
            return
        text = ' '.join(''.join(c if c.isprintable() else ' ' for c in text).split())
        if not text:
            return
        with self._lock:
            if session != self._session:
                return
            self._text = text[-self.MAX_CHARS:]
            self._final = bool(final)
            self._at = time.monotonic() if now is None else now

    def clear(self):
        with self._lock:
            self._session = None
            self._text, self._final, self._at = '', False, 0.0

    def snapshot(self, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            if not self._text or not 0 <= now - self._at <= self.MAX_AGE:
                self._text, self._final, self._at = '', False, 0.0
                return {'text': '', 'final': False}
            return {'text': self._text, 'final': self._final}
