"""Short-lived follow-up focus for wake-word conversations."""

import threading
import time
from collections.abc import Callable


class WakeWordFocus:
    """Track a monotonic idle deadline shared by successive mic sessions."""

    def __init__(self, timeout_s: float, clock: Callable[[], float] = time.monotonic):
        self._timeout_s = max(0.0, timeout_s)
        self._clock = clock
        self._until = 0.0
        self._generation = 0
        self._lock = threading.Lock()

    def is_active(self) -> bool:
        with self._lock:
            if self._until <= self._clock():
                self._until = 0.0
                return False
            return True

    def remaining(self) -> float:
        """Remaining authorized idle time, read under the same focus lock."""
        with self._lock:
            return max(0.0, self._until - self._clock())

    def generation(self) -> int:
        """Identify grants so an older capture cannot shorten a newer one."""
        with self._lock:
            return self._generation

    def replace_if_generation(self, generation: int, timeout_s: float) -> bool:
        """Reset only the idle grant observed by a confirmed bare wake."""
        window = min(self._timeout_s, max(0.0, timeout_s))
        if window <= 0:
            return False
        with self._lock:
            if generation != self._generation:
                return False
            self._until = self._clock() + window
            self._generation += 1
            return True

    def clear_if_generation(self, generation: int) -> bool:
        """Revoke only the exact grant owned by a cancelled local wake."""
        with self._lock:
            if self._generation != generation:
                return False
            self._until = 0.0
            self._generation += 1
            return True

    def refresh(self, timeout_s: float | None = None) -> bool:
        """Extend focus from now; false when follow-up focus is disabled.

        `timeout_s` grants a SHORTER window than the default, for an opener
        that is inferred rather than deliberate. It never lengthens one: a
        wake word and a button click are explicit acts and keep the full
        window, while a gaze wake is a guess about intent and should not be
        able to claim more floor than the gestures it sits beside.
        """
        if self._timeout_s <= 0:
            return False
        window = self._timeout_s if timeout_s is None else min(self._timeout_s, max(0.0, timeout_s))
        if window <= 0:
            return False
        with self._lock:
            until = self._clock() + window
            # A later refresh must not SHORTEN a window already granted — a
            # deliberate wake mid-conversation would otherwise be cut back to a
            # gaze-sized one.
            self._until = max(self._until, until)
            self._generation += 1
        return True
