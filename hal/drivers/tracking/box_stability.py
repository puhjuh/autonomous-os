"""Target box/center easing and frame-matched detector corrections."""
from dataclasses import dataclass
import math


class BoxSmoother:
    """Ease center/size and confirm jumps over elapsed time before relocation.

    Raw boxes remain separate for the motor safety gates.
    ``smoothing_time_s`` approximates the time to settle 95% of a position step.
    """
    def __init__(self, time_constant=None, *, easing="exponential",
                 smoothing_time_s=0.3, jump_debounce_s=0.1):
        # Retain the old constructor's optional exponential time constant.
        if time_constant is not None:
            if isinstance(time_constant, bool) or not isinstance(time_constant, (int, float)):
                raise ValueError("time_constant must be a nonnegative finite number")
            smoothing_time_s = 3 * time_constant
        self.easing = self.smoothing_time_s = self.jump_debounce_s = None
        self.reset()
        self.configure(easing, smoothing_time_s, jump_debounce_s)

    def configure(self, easing, smoothing_time_s, jump_debounce_s):
        """Update follower behavior without snapping the existing eased box."""
        if not isinstance(easing, str) or easing not in {"off", "exponential", "smooth_damp"}:
            raise ValueError("easing must be off, exponential, or smooth_damp")
        for name, value in (("smoothing_time_s", smoothing_time_s),
                            ("jump_debounce_s", jump_debounce_s)):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                raise ValueError(f"{name} must be a nonnegative finite number")
        configured = (easing, float(smoothing_time_s), float(jump_debounce_s))
        if configured == (self.easing, self.smoothing_time_s, self.jump_debounce_s):
            return
        self.easing, self.smoothing_time_s, self.jump_debounce_s = configured
        self.time_constant = self.smoothing_time_s / 3
        self.pending = self.pending_since = None
        self.velocity = (0.0,) * 4

    def reset(self):
        self.value = self.timestamp = self.pending = None
        self.target = self.pending_since = None
        self.velocity = (0.0,) * 4

    @staticmethod
    def _distant(a, b):
        distance = math.hypot(a[0] - b[0], a[1] - b[1])
        scale = max(a[2] / b[2], b[2] / a[2], a[3] / b[3], b[3] / a[3])
        return distance > max(80, min(b[2], b[3])) or scale > 1.8

    def update(self, bbox, now):
        try:
            x, y, w, h = (float(v) for v in bbox)
            now = float(now)
        except (TypeError, ValueError, OverflowError):
            return self._box() if self.value is not None else None
        measured = (x + w / 2, y + h / 2, w, h)
        if (not math.isfinite(now) or not all(math.isfinite(v) for v in measured)
                or w <= 0 or h <= 0):
            return self._box() if self.value is not None else None
        if self.timestamp is not None and now < self.timestamp:
            # An old observation must not move the clock backwards or contribute
            # additional elapsed time to smoothing or jump confirmation.
            return self._box()
        if self.value is None or now - self.timestamp > 0.5:
            self.value = self.target = measured
            self.pending = self.pending_since = None
            self.velocity = (0.0,) * 4
            self.timestamp = now
            return self._box()

        dt = now - self.timestamp
        if self._distant(measured, self.target):
            if self.jump_debounce_s > 0:
                if self.pending is None or self._distant(measured, self.pending):
                    self.pending_since = now
                    self.pending = measured
                    self.timestamp = now
                    return self._box()
                # Follow a moving candidate without resetting its elapsed timer.
                self.pending = measured
                if now - self.pending_since + 1e-9 < self.jump_debounce_s:
                    self.timestamp = now
                    return self._box()
            # A confirmed relocation gets a new target, not a visible snap.
            # Previous motion's velocity is obsolete after the held jump.
            self.velocity = (0.0,) * 4
        self.pending = self.pending_since = None
        # Gate against accepted measurements, rather than the lagging display.
        # This prevents a confirmed jump from repeatedly re-entering debounce.
        self.target = measured
        self._ease(dt)
        self.timestamp = now
        return self._box()

    def _ease(self, dt):
        if self.easing == "off" or self.smoothing_time_s == 0:
            self.value = self.target
            self.velocity = (0.0,) * 4
            return
        if dt <= 0:
            return
        if self.easing == "exponential":
            alpha = -math.expm1(-3 * dt / self.smoothing_time_s)
            self.value = tuple((1 - alpha) * a + alpha * b
                               for a, b in zip(self.value, self.target))
            return

        # Exact critically damped response for a target held over this interval.
        # (1 + omega*T)*exp(-omega*T) == 0.05 at omega*T ~= 4.7438645.
        ratio = 4.743864518390579 * dt / self.smoothing_time_s
        if ratio > 50:
            self.value = self.target
            self.velocity = (0.0,) * 4
            return
        decay = math.exp(-ratio)
        weight = (1 + ratio) * decay
        positions, velocities = [], []
        for current, target, velocity in zip(self.value, self.target, self.velocity):
            position = weight * current + (1 - weight) * target + velocity * dt * decay
            updated_velocity = (velocity * (1 - ratio)
                                - (current - target) * ratio * ratio / dt) * decay
            if not math.isfinite(position) or not math.isfinite(updated_velocity):
                position = weight * current + (1 - weight) * target
                updated_velocity = 0.0
            # Carried velocity must not overshoot or move away after retargeting.
            low, high = sorted((current, target))
            if position < low or position > high or current == target:
                position = min(high, max(low, position))
                updated_velocity = 0.0
            positions.append(position)
            velocities.append(updated_velocity)
        self.value, self.velocity = tuple(positions), tuple(velocities)

    def _box(self):
        cx, cy, w, h = self.value
        return round(cx - w / 2), round(cy - h / 2), max(1, round(w)), max(1, round(h))


@dataclass(frozen=True)
class DetectionResult:
    bbox: object
    frame: object
    captured_at: float


def corrected_tracker(detection, current_frame, create, initialize, update, now):
    """Seed on the detection frame, then advance to the current image."""
    if detection.bbox is None or now - detection.captured_at > 2.0:
        return None
    tracker = create()
    if tracker is None:
        return None
    try:
        if initialize(tracker, detection.frame, detection.bbox) is False:
            return None
        ok, bbox = update(tracker, current_frame)
        if not ok or not all(math.isfinite(v) for v in bbox) or bbox[2] <= 0 or bbox[3] <= 0:
            return None
        return tracker, tuple(int(v) for v in bbox)
    except Exception:
        return None
