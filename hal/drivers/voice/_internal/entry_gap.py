"""Bounded continuity for short dips in the speech-entry energy gate."""

import time


class EntryGap:
    """Count audio time while allowing brief gaps in a candidate utterance.

    The caller still requires its normal voiced holdoff and speech classifier.
    Gaps cannot themselves satisfy the voiced holdoff.
    """

    MAX_GAP_SECONDS = 0.13
    MAX_CANDIDATE_SECONDS = 0.84

    def __init__(self):
        self.duration = 0.0
        self.gap = 0.0
        self.voiced_duration = 0.0
        self._first_voice = True
        self.started = time.monotonic()

    def _within_bounds(self):
        elapsed = time.monotonic() - self.started
        return (0 <= elapsed <= self.MAX_CANDIDATE_SECONDS
                and self.duration <= self.MAX_CANDIDATE_SECONDS)

    def voice(self, seconds):
        self.duration += seconds
        self.gap = 0.0
        # The original holdoff clock starts at the end of the first frame.
        # Count only later voiced frames, never scheduling delay or gaps.
        if self._first_voice:
            self._first_voice = False
        else:
            self.voiced_duration += seconds
        return self._within_bounds()

    def silence(self, seconds):
        self.duration += seconds
        self.gap += seconds
        return self.gap <= self.MAX_GAP_SECONDS and self._within_bounds()
