"""Vision-guided object tracking with servo follow — gimbal hybrid mode.

Workflow:
  1. Caller provides a target label (or bbox). A detector (detection.py) finds
     the object in the current frame and initialises a ViT local tracker
     (vit_tracker.py).
  2. A fast loop (FAST_LOOP_FPS) updates the tracker each frame, computes the
     pixel offset from frame center, runs it through an alpha-beta filter +
     PID + velocity feedforward (filters.py), and publishes a servo goal that
     a decoupled follow worker glides toward (servo_follow.py).
  3. A background YOLO thread fires every YOLO_REDETECT_S to correct tracker
     drift — it does NOT block the fast loop (non-freezing, queue-based).
  4. The session stops on ghost-lock (sliding-window low confidence), no
     detector confirm for STOP_NO_YOLO_S, retry exhaustion, or timeout.

Package layout: constants.py (tuning knobs), filters.py (math), frame_utils.py
(downscale/coord mapping), detection.py (YOLO/YuNet/YOLOWorld), vit_tracker.py
(OpenCV tracker backend), servo_follow.py (goal + follow worker), this file
(session lifecycle + the fast loop).
"""

import logging
import math
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional, Tuple

import cv2
import numpy as np
import numpy.typing as npt

from hal import app_state
from hal.config import YUNET_CONFIDENCE_THRESHOLD
from hal.drivers.tracking import constants as C
from hal.drivers.tracking.controls import TrackingControls, TrackingControlStore
from hal.drivers.tracking.affect import AffectState
from hal.safety.policy import cap_speed_dps
from hal.drivers.tracking.detection import ObjectDetector
from hal.drivers.tracking import face_selection
from hal.drivers.tracking.box_stability import BoxSmoother, DetectionResult, corrected_tracker
from hal.drivers.tracking.filters import AlphaBetaFilter2D, PID, soft_deadband
from hal.drivers.tracking.servo_follow import ServoFollower
from hal.drivers.tracking.vit_tracker import (
    create_tracker,
    get_tracking_score,
    vit_init,
    vit_update,
)

logger = logging.getLogger(__name__)

# Retries after the tracker+detector both lose the target (search sweep between).
MAX_TRACKING_RETRIES = 4
# A prior good result may remain visible while a new frame is processed.
# Its backend-arrival timestamp bounds how long it can be reused.
MAX_FACE_MEASUREMENT_AGE = 0.35
FACE_RELOCK_TIMEOUT_S = 2.5
FACE_PENDING_GRACE_S = 1.0


def _face_relock_due(elapsed, pending, in_flight):
    # Do not overlap a detector thread or interrupt a candidate confirmation.
    return (not in_flight and elapsed >= FACE_RELOCK_TIMEOUT_S
            and (not pending or elapsed >= FACE_RELOCK_TIMEOUT_S+FACE_PENDING_GRACE_S))

_TRACKING_MOTORS = ("base_yaw", "base_pitch", "elbow_pitch", "wrist_pitch")


def _face_measurement(bbox, width, height, confidence, captured, *, edge=False):
    """Construct a complete frame-bound observation, or reject bad input."""
    if not isinstance(bbox, (tuple, list)) or len(bbox) != 4:
        return None
    values = (*bbox, width, height, confidence, captured)
    if not all(type(v) in (int, float) and math.isfinite(v) for v in values):
        return None
    x, y, bw, bh = bbox
    if (width <= 0 or height <= 0 or bw <= 0 or bh <= 0 or captured <= 0
            or (not edge and (x < 0 or y < 0 or x + bw > width or y + bh > height))
            or not 0 <= confidence <= 1):
        return None
    return (tuple(bbox), width, height, confidence, captured)


def _trusted_face_measurement(state, bbox, width, height, confidence, captured,
                              bbox_ratio, bbox_untrusted, detector_age, *, edge=False):
    if (state.target_label != "face" or bbox_untrusted
            or not isinstance(confidence, (int, float)) or not math.isfinite(confidence)
            or confidence < C.SERVO_MIN_CONF or detector_age >= C.STOP_NO_YOLO_S
            or (bbox_ratio > 0.95 and detector_age >= 3.0)
            or (detector_age >= C.TRUST_TRACKER_S and confidence < C.TRACKER_TRUST_CONF)):
        return None
    return _face_measurement(bbox, width, height, confidence, captured, edge=edge)


def _aim_box(raw, display, width, height):
    """Keep the preview midpoint and raw size together on one capture."""
    for x, y, w, h in (raw, display):
        if not (0 < w <= width and 0 < h <= height and
                -.4*w <= x <= width-.6*w and -.4*h <= y <= height-.6*h):
            return None
    x, y, w, h = raw
    u, v, p, q = display
    # A jump under debounce can leave the preview at the previous face.
    if abs(x+w/2-u-p/2) > .5*min(w,p) or abs(y+h/2-v-q/2) > .5*min(h,q):
        return None
    return tuple(display)


def _invalidate_face_measurement(state):
    """Clear observations and prevent in-flight work from republishing them."""
    with state.measurement_lock:
        state.measurement_generation += 1
        state.face_measurement = None
        state.face_aim = None
        state.face_visible = False


def _publish_face_measurement(state, generation, sample, aim=None):
    """Reject an inference completed after loss or tracker reinitialization."""
    with state.measurement_lock:
        if state.measurement_generation == generation:
            state.face_measurement = sample
            state.face_aim = aim
            state.face_visible = aim is not None or sample is not None


def _capture_for_tracking(camera_capture):
    """Pair the frame with its timestamp, or mark an old backend untrusted."""
    snapshot = getattr(camera_capture, "last_frame_snapshot", None)
    if snapshot is not None:
        frame, timestamp = snapshot
        return frame, timestamp, True
    # Preserve existing simulator behavior for old backends, but do not
    # expose their independently-read values for physical motor control.
    timestamp = getattr(camera_capture, "last_frame_ts", 0.0)
    return camera_capture.last_frame, timestamp, False


@dataclass
class TrackingState:
    """Mutable state for the active tracking session."""
    target_label: str = ""
    tracker: Optional[cv2.Tracker] = None
    bbox: Optional[Tuple[int, int, int, int]] = None
    display_bbox: Optional[Tuple[int, int, int, int]] = None
    confidence: Optional[float] = None
    # One immutable observation ties the box to the frame that produced it.
    face_measurement: Optional[tuple] = None
    face_aim: Optional[tuple] = None
    face_visible: bool = False
    measurement_lock: threading.Lock = field(default_factory=threading.Lock)
    measurement_generation: int = 0
    low_confidence_frames: int = 0
    running: threading.Event = field(default_factory=threading.Event)
    thread: Optional[threading.Thread] = None


class TrackerService:
    """Manages a single object-tracking session with gimbal-style servo follow."""

    def __init__(self):
        self._state = TrackingState()
        self._recent_face = None
        self._face_stage = "idle"
        self._controls = TrackingControlStore()
        self._lock = threading.Lock()
        # Serializes start() so two near-simultaneous /servo/track requests don't
        # both enter detect_object (5-7s) and end up spawning two tracking
        # threads that fight over the same servo state.
        self._start_lock = threading.Lock()
        self._watch_stop = threading.Event()
        self._watch_stop.set()
        self._watch_wake = threading.Event()
        self._face_reacquire_generation = 0
        self._face_reacquire_applied = 0
        self._watch_thread = None
        self.last_error: str = ""
        self._yaw_pid = PID(C.PID_YAW_KP, C.PID_YAW_KI, C.PID_YAW_KD)
        self._pitch_pid = PID(C.PID_PITCH_KP, C.PID_PITCH_KI, C.PID_PITCH_KD)
        self._follower = ServoFollower()
        self._affect = AffectState()
        # Area (px²) of the last trusted bbox lock — baseline for bloat detection.
        self._track_init_area: float = 0.0
        # Remote detections mirror their confidence into the session status.
        self._detector = ObjectDetector(
            on_confidence=lambda c: setattr(self._state, "confidence", c)
        )

    @property
    def is_tracking(self) -> bool:
        return self._state.running.is_set() or not self._watch_stop.is_set()

    def get_controls(self) -> dict:
        return {"supported": True, "settings": self._controls.get().model_dump(),
                "defaults": TrackingControls().model_dump(),
                "face_detection_confidence": max(face_selection.ACQUIRE, YUNET_CONFIDENCE_THRESHOLD),
                "face_switch_seconds": face_selection.SWITCH_SECONDS,
                "face_lock_priority": True,
                "face_jump_guard": True,
                "face_acquisition": "yunet",
                "face_stage": self._face_stage,
                "face_person_check": face_selection.person_available(self._detector),
                "face_handoff_seconds": face_selection.HANDOFF_SECONDS}

    def set_controls(self, patch: dict) -> dict:
        self._controls.set(patch)
        return self.get_controls()

    def set_affect(self, name: str, intensity: float = 1.0,
                   transition_s: float = 0.5) -> None:
        """Set tracking style without starting tracking or changing its target."""
        self._affect.set(name, intensity, transition_s)

    def _apply_motion_profile(self, saccade_mode: bool) -> None:
        smooth_time, speed = self._affect.resolve(
            C.SACCADE_SMOOTH_TIME if saccade_mode else C.SERVO_SMOOTH_TIME,
            C.SACCADE_MAX_SPEED_DPS if saccade_mode else C.SERVO_MAX_SPEED_DPS,
        )
        self._follower.set_profile(
            smooth_time, cap_speed_dps(app_state.safety_policy, speed))

    @property
    def status(self) -> dict:
        s = self._state
        locked = s.running.is_set() and (s.target_label != "face" or s.face_visible)
        return {
            "tracking": self.is_tracking,
            "searching": self.is_tracking and not locked,
            "target": s.target_label or None,
            "bbox": list(s.display_bbox or s.bbox) if locked and s.bbox else None,
            "confidence": s.confidence if locked else None,
            "affect": self._affect.status,
        }

    @property
    def face_measurement(self) -> Optional[dict]:
        return self._measurement(False)

    @property
    def face_aim(self) -> Optional[dict]:
        return self._measurement(True)

    def _measurement(self, aim):
        """Return one atomic observation, with age measured on the Pi clock."""
        state = self._state
        with state.measurement_lock:
            sample = state.face_aim if aim else state.face_measurement
            if not state.running.is_set() or state.target_label != "face" or sample is None:
                return None
        if aim:
            sample, raw = sample
        bbox, width, height, confidence, captured = sample
        age = time.monotonic() - captured
        if (not math.isfinite(age) or age < 0 or age > MAX_FACE_MEASUREMENT_AGE
                or not state.running.is_set() or self._state is not state):
            return None
        return {**({"raw_bbox": list(raw)} if aim else {}),
                "bbox": list(bbox), "width": width, "height": height,
                "confidence": confidence, "captured_monotonic": captured,
                "age_seconds": age}

    def detect_object(self, frame: npt.NDArray[np.uint8], target: str,
                      strict: bool = True) -> Optional[Tuple[int, int, int, int]]:
        """Detect an object by name — see detection.ObjectDetector.detect."""
        if target == "face":
            return face_selection.detect(frame)
        return self._detector.detect(frame, target, strict=strict)

    def start(
        self,
        bbox: Optional[Tuple[int, int, int, int]] = None,
        target_label="",
        camera_capture=None,
        animation_service=None,
    ) -> bool:
        """Start tracking an object.

        If bbox is provided, use it directly. Otherwise, auto-detect via YOLOWorld.
        target_label accepts str or list[str] — first non-empty label is used.
        """
        if camera_capture is None or animation_service is None:
            self.last_error = "camera or animation service not available"
            logger.error("tracker start: %s", self.last_error)
            return False

        if isinstance(target_label, (list, tuple)):
            target_label = next((t for t in target_label if t), "")

        # Serialize concurrent /servo/track calls. detect_object can take 5-7s
        # (remote YOLOWorld or first-time local YOLO load). Without this lock,
        # two near-simultaneous calls both pass self.stop() (nothing to stop yet)
        # and spawn two tracking threads that race over servo state.
        if not self._start_lock.acquire(blocking=False):
            self.last_error = "another tracking session is initializing — ignoring duplicate request"
            logger.warning("tracker start: %s target='%s'", self.last_error, target_label)
            return False
        try:
            self.stop()
            if target_label.strip().lower() in {"face", "human face", "khuôn mặt", "mặt"}:
                self._state = TrackingState(target_label=target_label)
                self._watch_stop.clear()
                self._watch_wake.clear()
                self._watch_thread = threading.Thread(
                    target=self._watch_face,
                    args=(bbox, target_label, camera_capture, animation_service),
                    daemon=True, name="face-watch",
                )
                self._watch_thread.start()
                return True
            return self._start_locked(bbox, target_label, camera_capture, animation_service)
        finally:
            self._start_lock.release()

    def _watch_face(self, bbox, target_label, camera_capture, animation_service):
        """Reacquire after a completed session; never overlap tracker workers."""
        while not self._watch_stop.is_set():
            self._watch_wake.clear()
            with self._lock:
                generation = self._face_reacquire_generation
                if generation != self._face_reacquire_applied:
                    # External yaw changed the camera coordinate system. The
                    # old image anchor must not veto a new, verified face.
                    # The preceding worker has joined before this point.
                    self._recent_face = None
                    self._face_reacquire_applied = generation
            try:
                self._start_locked(bbox, target_label, camera_capture, animation_service)
            except Exception:
                logger.exception("Face acquisition failed; will retry")
            bbox = None
            with self._lock:
                state = self._state
                # A request during camera settle/initialization cannot reuse
                # a pre-turn snapshot. Stop that worker before starting again.
                if generation != self._face_reacquire_generation:
                    _invalidate_face_measurement(state)
                    state.running.clear()
                thread = state.thread
            if thread is not None:
                while thread.is_alive() and not self._watch_stop.is_set():
                    thread.join(timeout=0.2)
            if self._watch_stop.is_set():
                break
            self._watch_wake.wait(.75)

    def request_face_reacquire(self) -> bool:
        """Wake the existing face watcher, invalidating its old box only.

        No new tracking session or motor command is started by this request.
        The existing watcher serializes closure and fresh camera acquisition.
        """
        with self._lock:
            state = self._state
            if self._watch_stop.is_set() or state.target_label != "face":
                return False
            self._face_reacquire_generation += 1
            _invalidate_face_measurement(state)
            state.running.clear()
            self._watch_wake.set()
        logger.info("Face reacquisition requested after external yaw")
        return True

    def _start_locked(
        self,
        bbox: Optional[Tuple[int, int, int, int]],
        target_label: str,
        camera_capture,
        animation_service,
    ) -> bool:
        """Body of start() — runs while _start_lock is held."""

        # Freeze servos so YOLO + tracker init see a sharp, stable frame.
        # NOT capture_still (it unfreezes on return; the freeze must hold
        # through YOLO + tracker init so the scene can't shift under them).
        # Acquire a consumer: with none, the capture loop idles at ~0.5fps and
        # last_frame can be up to 2s old — captured BEFORE the freeze, blurred.
        settle_s = 0.30
        t_req = time.perf_counter()
        animation_service.freeze()
        try:
            camera_capture.acquire_consumer()
            try:
                last_write = animation_service.last_servo_write
                quiet_from = (last_write + settle_s) if last_write else 0.0
                deadline = time.monotonic() + 1.5
                frame = None
                while time.monotonic() < deadline:
                    ts = camera_capture.last_frame_ts
                    if ts and ts >= quiet_from:
                        frame = camera_capture.last_frame
                        if frame is not None:
                            break
                    time.sleep(0.03)
                if frame is None:
                    frame = camera_capture.last_frame  # best effort
            finally:
                camera_capture.release_consumer()
            t_after_settle = time.perf_counter()

            if frame is None:
                self.last_error = "no frame available from camera"
                logger.error("tracker start: %s", self.last_error)
                animation_service.unfreeze()
                return False
            frame = frame.copy()

            t_yolo_ms = 0.0
            if bbox is None:
                if not target_label:
                    self.last_error = "need either bbox or target label"
                    logger.error("tracker start: %s", self.last_error)
                    animation_service.unfreeze()
                    return False
                t_yolo0 = time.perf_counter()
                bbox = self.detect_object(frame, target_label)
                if target_label == "face":
                    self._face_stage = "initial box" if bbox else "no validated face"
                t_yolo_ms = (time.perf_counter() - t_yolo0) * 1000
                if bbox is None:
                    self.last_error = f"'{target_label}' not found in frame"
                    logger.info("[track-start] settle=%.0fms yolo=%.0fms result=missed target='%s'",
                                (t_after_settle - t_req) * 1000, t_yolo_ms, target_label)
                    animation_service.unfreeze()
                    return False
        except Exception:
            animation_service.unfreeze()
            raise

        tracker = create_tracker()
        if tracker is None:
            logger.error("No OpenCV tracker available")
            animation_service.unfreeze()
            return False

        t_init0 = time.perf_counter()
        try:
            ok = vit_init(tracker, frame, bbox)
        except Exception as e:
            logger.error("tracker init exception for bbox %s: %s", bbox, e)
            animation_service.unfreeze()
            return False
        if ok is False:
            logger.error("tracker init failed for bbox %s", bbox)
            animation_service.unfreeze()
            return False
        t_init_ms = (time.perf_counter() - t_init0) * 1000
        t_total_ms = (time.perf_counter() - t_req) * 1000
        logger.info(
            "[track-start] settle=%.0fms yolo=%.0fms init=%.0fms total=%.0fms bbox=%s target='%s'",
            (t_after_settle - t_req) * 1000, t_yolo_ms, t_init_ms, t_total_ms, bbox, target_label,
        )

        with self._lock:
            self._state = TrackingState(
                target_label=target_label,
                tracker=tracker,
                bbox=bbox,
            )
            self._state.running.set()
            self._state.thread = threading.Thread(
                target=self._track_loop,
                args=(camera_capture, animation_service),
                daemon=True,
                name="servo-tracker",
            )
            self._state.thread.start()

        animation_service.unfreeze()
        animation_service.dispatch("play", "tracking")
        logger.info("Tracking started: '%s' bbox=%s — playing tracking animation", target_label, bbox)
        return True

    def stop(self):
        """Stop the current tracking session."""
        self._watch_stop.set()
        self._watch_wake.set()
        watcher = self._watch_thread
        if watcher and watcher.is_alive():
            watcher.join(timeout=10.0)
            if watcher.is_alive():
                raise RuntimeError("face acquisition worker did not stop")
        self._watch_thread = None
        with self._lock:
            self._state.running.clear()
            t = self._state.thread

        if t and t.is_alive():
            # Tracking loop iterations can take up to ~250ms (tracker update +
            # frame settle). 10s gives ~40 iterations of headroom so we never
            # return while the old thread is still racing the servo with a new
            # session's commands.
            t.join(timeout=10.0)
            if t.is_alive():
                logger.error("[tracker.stop] previous tracking thread refused to exit after 10s")

        logger.info("Tracking stopped: '%s'", self._state.target_label)

    def update_bbox(self, bbox: Tuple[int, int, int, int], camera_capture=None) -> bool:
        """Re-init the active session's tracker to a caller-supplied bbox
        (x, y, w, h in original camera coords). Serves POST /servo/track/update."""
        if not self._state.running.is_set():
            return False
        if camera_capture is None:
            logger.warning("update_bbox: camera not available")
            return False
        state = self._state
        _invalidate_face_measurement(state)
        frame = camera_capture.last_frame
        if frame is None:
            logger.warning("update_bbox: no frame available")
            return False
        tracker = create_tracker()
        if tracker is None:
            return False
        bbox = tuple(int(v) for v in bbox)
        try:
            if vit_init(tracker, frame, bbox) is False:
                logger.warning("update_bbox: tracker init failed for %s", bbox)
                return False
        except Exception as e:
            logger.warning("update_bbox: tracker init exception for %s: %s", bbox, e)
            return False
        with state.measurement_lock:
            if state is not self._state or not state.running.is_set():
                return False
            state.measurement_generation += 1
            state.face_measurement = None
            state.face_aim = None
            state.face_visible = False
            state.tracker = tracker
            state.bbox = bbox
            state.display_bbox = None
        self._track_init_area = float(bbox[2] * bbox[3])
        logger.info("update_bbox: tracker re-initialized to %s", bbox)
        return True

    # --- Internal tracking loop ---

    def _track_loop(self, camera_capture, animation_service):
        """Keep capture at active FPS for the entire session, even without a UI."""
        acquire = getattr(camera_capture, "acquire_consumer", None)
        release = getattr(camera_capture, "release_consumer", None)
        managed = callable(acquire) and callable(release)
        if managed:
            acquire()
        try:
            self._track_loop_active(camera_capture, animation_service)
        finally:
            if managed:
                release()

    def _track_loop_active(self, camera_capture, animation_service):
        """Background loop: tracker update at FAST_LOOP_FPS + YOLO background correction."""
        state = self._state
        fixed_camera = getattr(animation_service, "tracking_fixed_camera", False)
        loop_fps = 30 if fixed_camera else C.FAST_LOOP_FPS
        if fixed_camera:
            from hal.presets import AIM_CENTER, AIM_PRESETS
            camera_reference = dict(AIM_PRESETS[AIM_CENTER])

        animation_service._hold_mode = True
        animation_service._tracking_active = True
        logger.info("Servo hold mode + tracking lock ON")

        try:
            with animation_service.bus_lock:
                # Always write the register, including zero (= unlimited), so
                # a prior return-to-zero or external command cannot leave a
                # stale hardware velocity cap on this tracking session.
                animation_service.robot.bus.sync_write(
                    "Goal_Velocity", {m: C.TRACKING_GOAL_VELOCITY for m in _TRACKING_MOTORS}
                )
                animation_service.robot.bus.sync_write(
                    "Acceleration", {m: C.TRACKING_ACCELERATION for m in _TRACKING_MOTORS}
                )
            logger.info("[tracking] Goal_Velocity=%d Acceleration=%d", C.TRACKING_GOAL_VELOCITY, C.TRACKING_ACCELERATION)
        except Exception as e:
            logger.warning("[tracking] Failed to set motor params: %s", e)

        # Read initial servo positions — the follower tracks them internally
        # after this. Reset PID state for a clean session.
        self._follower.read_initial_positions(animation_service)
        self._yaw_pid.reset()
        self._pitch_pid.reset()

        # Seed the servo goal with the current pose and start the follow worker
        # so it holds position until the vision loop publishes corrections.
        self._follower.seed_goal_current()
        self._follower.start(animation_service, state.running)

        # Baseline bbox area for bloat detection — the initial lock is trusted.
        self._track_init_area = float(state.bbox[2] * state.bbox[3]) if state.bbox else 0.0

        # Detection gating + reinit debounce state. A noisy YOLO/YuNet detection
        # (background face, glitch box) can make the correction bbox jump wildly
        # between frames. Reiniting the ViT tracker to every such box is the
        # main cause of jerky servo. Keep a short area history to reject outlier
        # detections, and rate-limit reinits.
        recent_yolo_areas: list[float] = []
        last_reinit_t: float = 0.0
        box_smoother = BoxSmoother()
        face_lock = None
        if state.target_label == "face":
            recent = getattr(self, "_recent_face", None)
            if recent is not None and time.monotonic()-recent.seen > face_selection.REACQUIRE_SECONDS:
                recent = None
            face_lock = face_selection.FaceLock(recent)
            self._recent_face = face_lock
            self._face_stage = "confirming"
        people = (face_selection.PersonCheck(self._detector)
                  if face_lock is not None and face_selection.person_available(self._detector) else None)
        face_scan_at = -math.inf
        last_capture_ts = 0.0

        # Alpha-beta centroid filter (smoothed, velocity-led, outlier-gated offset).
        ab_filter = AlphaBetaFilter2D(C.AB_ALPHA, C.AB_BETA, C.AB_GATE_PX)
        last_ab_t: Optional[float] = None   # perf_counter of previous filter update (dt source)
        prev_dx: Optional[float] = None   # offset from previous frame (direction arrow)
        prev_dy: Optional[float] = None
        motion_state = "INIT"
        last_servo_t: float = 0.0         # timestamp of last servo fire (for cooldown)
        miss_count = 0
        yolo_miss_count = 0   # consecutive YOLO misses — ghost tracking detection
        # Sliding window of below-threshold confidence flags (1 = low frame).
        low_conf_window: deque = deque(maxlen=C.LOW_CONF_WINDOW)
        saccade_mode = False   # profile state with hysteresis (see constants)
        retry_count = 0
        frame_count = 0
        t_csrt_acc = 0.0   # accumulated tracker-update time
        servo_count = 0    # frames where servo actually fired
        track_start_t = time.perf_counter()
        last_yolo_t = track_start_t
        # Detector-gated trust: skip servo if YOLO hasn't confirmed target recently.
        last_yolo_confirm_t = track_start_t
        fps_t0 = track_start_t

        # Queue for background YOLO results (maxsize=1 → latest result only).
        yolo_q: queue.Queue = queue.Queue(maxsize=1)
        yolo_running = threading.Event()

        def _do_retry() -> bool:
            """Try YOLO on a fresh frame, reinit tracker. Returns True to continue."""
            nonlocal retry_count, miss_count, yolo_miss_count, face_lock
            if face_lock is not None:
                face_lock = face_selection.FaceLock(face_lock)
                self._recent_face = face_lock
            nonlocal prev_dx, prev_dy, motion_state, last_yolo_t
            _invalidate_face_measurement(state)
            retry_count += 1
            if retry_count > MAX_TRACKING_RETRIES:
                logger.warning("[retry] exhausted %d retries, stopping", MAX_TRACKING_RETRIES)
                return False
            logger.info("[retry] attempt %d/%d (soft)", retry_count, MAX_TRACKING_RETRIES)
            self._yaw_pid.reset()
            self._pitch_pid.reset()
            # Try YOLO detect on fresh frame
            _f = camera_capture.last_frame
            if _f is not None:
                _bbox = self.detect_object(_f, state.target_label, strict=False)
                if _bbox is not None:
                    _t = create_tracker()
                    if _t is not None:
                        try:
                            if vit_init(_t, _f, _bbox) is not False:
                                state.tracker = _t
                                state.bbox = _bbox
                                box_smoother.reset()
                                state.display_bbox = None
                                self._track_init_area = float(_bbox[2] * _bbox[3])
                                logger.info("[retry] tracker reinit OK bbox=%s", _bbox)
                        except Exception as _e:
                            logger.warning("[retry] tracker init failed: %s", _e)
            # Reset per-attempt state
            miss_count = 0
            yolo_miss_count = 0
            low_conf_window.clear()   # fresh lock → stale conf history is meaningless
            state.low_confidence_frames = 0
            ab_filter.reset()   # tracker relocated → drop stale velocity/gate
            prev_dx = prev_dy = None
            motion_state = "INIT"
            last_yolo_t = 0  # force YOLO on next frame
            while True:  # drain stale YOLO queue
                try: yolo_q.get_nowait()
                except queue.Empty: break
            return True

        def _fire_yolo(frame_snap: npt.NDArray[np.uint8], captured_at: float, lock=None, hint=None, preference=None) -> None:
            t0_yolo = time.perf_counter()
            try:
                if lock is not None:
                    def check_candidate(box):
                        return lock.supports(box, captured_at, frame_snap, people)
                    result = face_selection.detect(frame_snap, hint, preference, check_candidate)
                else:
                    result = self.detect_object(frame_snap, state.target_label, strict=False)
                t_yolo_ms = (time.perf_counter() - t0_yolo) * 1000
                logger.info("[yolo-bg] detect=%.0fms result=%s bbox=%s target='%s'",
                            t_yolo_ms, "found" if result is not None else "missed", result, state.target_label)
                detection = DetectionResult(result, frame_snap, captured_at)
                yolo_q.put_nowait((lock, detection, hint) if lock is not None else detection)
            except queue.Full:
                pass
            except Exception:
                logger.exception("Background detection failed; keeping current tracker")
            finally:
                yolo_running.clear()

        try:
            while state.running.is_set():
                t0 = time.perf_counter()

                # This is a wall-clock session limit. Check before reading the
                # frame so a stalled camera cannot keep tracking alive forever.
                if not fixed_camera and time.perf_counter() - track_start_t > C.MAX_TRACK_DURATION_S:
                    logger.warning("Tracking timeout after %ds, stopping", C.MAX_TRACK_DURATION_S)
                    break

                # Skip duplicate captures rather than feeding ViT the same image.
                frame, capture_ts, atomic_capture = _capture_for_tracking(camera_capture)
                if capture_ts and capture_ts == last_capture_ts:
                    time.sleep(1.0 / loop_fps)
                    continue
                # Keep the last good sample while inference runs; its capture
                # time still expires. True loss clears it immediately below.
                with state.measurement_lock:
                    measurement_generation = state.measurement_generation
                if frame is None:
                    _invalidate_face_measurement(state)
                    time.sleep(1.0 / loop_fps)
                    continue

                last_capture_ts = capture_ts
                h_fr, w_fr = frame.shape[:2]
                t_csrt0 = time.perf_counter()
                ok, new_bbox = vit_update(state.tracker, frame)
                t_csrt_ms = (time.perf_counter() - t_csrt0) * 1000
                t_csrt_acc += t_csrt_ms

                # Confidence-based ghost-lock detection (ViT only) — sliding
                # window, so a single above-threshold flicker no longer resets
                # the count and keeps a ghost lock alive.
                confidence = get_tracking_score(state.tracker)
                state.confidence = confidence
                if ok:
                    low_conf_window.append(1 if confidence < C.CONFIDENCE_THRESHOLD else 0)
                    state.low_confidence_frames = sum(low_conf_window)
                    if state.low_confidence_frames >= C.LOW_CONF_STOP_COUNT:
                        _invalidate_face_measurement(state)
                        logger.warning("Tracker lost '%s' (conf=%.3f, %d/%d low in last %d frames) — stopping",
                                       state.target_label, confidence,
                                       state.low_confidence_frames, C.LOW_CONF_STOP_COUNT,
                                       len(low_conf_window))
                        break
                    if confidence < C.CONFIDENCE_THRESHOLD:
                        _invalidate_face_measurement(state)
                        logger.info("[conf] low %.3f (%d/%d in window) target='%s'",
                                    confidence, state.low_confidence_frames,
                                    C.LOW_CONF_STOP_COUNT, state.target_label)
                        # Don't glide on toward the stale goal while skipping.
                        self._follower.hold()
                        time.sleep(1.0 / loop_fps)
                        continue

                if not ok:
                    _invalidate_face_measurement(state)
                    miss_count += 1
                    logger.info("[search] tracker miss %d/%d target='%s'", miss_count, C.YOLO_MAX_MISS, state.target_label)
                    if miss_count == 1:
                        # First miss: force YOLO immediately instead of waiting for interval
                        last_yolo_t = 0
                    coast_speed = (ab_filter.vx ** 2 + ab_filter.vy ** 2) ** 0.5
                    if not fixed_camera and miss_count <= C.MISS_COAST_FRAMES and coast_speed > C.VFF_MOVING_MIN_PXS:
                        # Target was moving when ViT lost it (fast wave, motion
                        # blur) — coast along its last velocity to re-catch it
                        # instead of stopping dead, which guarantees it exits
                        # the frame before the redetect lands.
                        dt_c = 1.0 / loop_fps
                        deg_per_px = C.CAMERA_FOV_DEG / w_fr
                        _lim = C.PID_OUTPUT_MAX_DEG
                        self._follower.command_pid(
                            max(-_lim, min(_lim, C.VFF_GAIN * ab_filter.vx * deg_per_px * dt_c)),
                            max(-_lim, min(_lim, C.VFF_GAIN * ab_filter.vy * deg_per_px * dt_c)),
                        )
                        motion_state = "COAST"
                        logger.info("[coast] miss %d — panning along v=(%.0f,%.0f)px/s",
                                    miss_count, ab_filter.vx, ab_filter.vy)
                        time.sleep(1.0 / loop_fps)
                        continue
                    # Sweep base_yaw to search for object — alternates direction every 8 frames.
                    # Route through the servo goal so the follow worker drives it (one owner).
                    _sweep_dir = 1 if ((miss_count - 1) // 8) % 2 == 0 else -1
                    if fixed_camera:
                        # Moving the simulated body cannot search a fixed webcam.
                        self._follower.hold()
                    else:
                        self._follower.sweep_yaw(2.0 * _sweep_dir)
                    if miss_count >= C.YOLO_MAX_MISS:
                        if _do_retry():
                            continue
                        break
                    time.sleep(1.0 / loop_fps)
                    continue

                miss_count = 0
                raw_bbox = tuple(int(v) for v in new_bbox)
                if face_lock is not None:
                    # Compare each detector result with the tracker on that same
                    # capture, never with a newer frame of a moving face.
                    now_face = time.monotonic()
                    try:
                        owner, detected, hint = yolo_q.get_nowait()
                    except queue.Empty:
                        owner = None
                    if owner is face_lock:
                        decision = face_lock.observe(detected.bbox, hint, detected.captured_at, now_face)
                        if now_face-detected.captured_at > .5:
                            self._face_stage = "late detection"
                        elif detected.bbox is None:
                            self._face_stage = "no validated face"
                        else:
                            self._face_stage = "confirming" if decision is None else decision
                        if decision == "switch":
                            # Validate the relocation against the current frame
                            # before exposing the new box to the preview or MIT.
                            correction = corrected_tracker(
                                detected, frame, create_tracker, vit_init, vit_update, now_face)
                            if correction and face_selection.matches(correction[1], detected.bbox):
                                if measurement_generation != state.measurement_generation:
                                    continue
                                state.tracker, raw_bbox = correction
                                face_lock.accept(raw_bbox, detected.captured_at)
                                self._face_stage = "locked"
                                self._track_init_area = float(raw_bbox[2]*raw_bbox[3])
                                box_smoother.reset()
                                ab_filter.reset()
                                self._yaw_pid.reset()
                                self._pitch_pid.reset()
                                low_conf_window.clear()
                                confidence = get_tracking_score(state.tracker)
                                state.confidence = confidence
                                last_yolo_confirm_t = time.perf_counter()
                        elif decision == "keep":
                            last_yolo_confirm_t = time.perf_counter()
                    follows = face_lock.follows(raw_bbox, w_fr, h_fr, now_face)
                    if not follows and _face_relock_due(
                            time.perf_counter()-last_yolo_confirm_t,
                            face_lock.pending is not None,yolo_running.is_set()):
                        _invalidate_face_measurement(state)
                        self._follower.hold()
                        self._face_stage = "reacquiring"
                        logger.info("Face lock expired; requesting a fresh acquisition")
                        break
                    # Burst only for a candidate switch or missing confirmation.
                    interval = (.15 if not follows or face_lock.pending is not None
                                or now_face-face_lock.confirmed > .85 else .55)
                    if not yolo_running.is_set() and now_face-face_scan_at >= interval:
                        face_scan_at = now_face
                        yolo_running.set()
                        threading.Thread(target=_fire_yolo,
                            args=(frame.copy(), capture_ts or now_face, face_lock,
                                  raw_bbox if follows else None, face_lock.preference(now_face)),
                            daemon=True, name="face-check").start()
                    if not follows:
                        _invalidate_face_measurement(state)
                        self._follower.hold()
                        if time.perf_counter() - last_yolo_confirm_t > C.STOP_NO_YOLO_S:
                            break
                        time.sleep(max(0., 1.0/loop_fps-(time.perf_counter()-t0)))
                        continue
                    face_lock.anchor = raw_bbox
                state.bbox = raw_bbox
                controls = getattr(self, "_controls", None)
                if controls is not None:
                    box_smoother.configure(**controls.get().model_dump())
                display = box_smoother.update(raw_bbox, time.monotonic()) or raw_bbox
                state.display_bbox = display
                bx, by, bw, bh = raw_bbox

                frame_area = float(h_fr * w_fr)
                bbox_ratio = (bw * bh) / frame_area
                # "Object too close" stop removed intentionally — servo PID drives off
                # the centroid, not bbox size, so a person filling the frame can still
                # be tracked. Stopping just because they stood up close was killing
                # every session within 1–2s on the Pi. If they back away, bbox shrinks
                # naturally and tracking continues.

                # Ghost-lock: bbox shrunk to a sliver (typically locked on frame edge).
                if bbox_ratio < C.DETECT_MIN_AREA_RATIO:
                    _invalidate_face_measurement(state)
                    logger.warning("[bbox] ghost-lock: %dx%d area=%.2f%% — stopping",
                                   bw, bh, bbox_ratio * 100)
                    break

                # Bbox drifted large — fire YOLO to correct, but DON'T skip the frame.
                # Skipping creates a dead spiral: tracker keeps bloating each iteration
                # while YOLO misses, until bbox crosses the stop threshold. Letting the
                # loop continue keeps the servo chasing while YOLO works in background.
                if face_lock is None and bbox_ratio > C.DETECT_MAX_AREA_RATIO:
                    logger.warning("[bbox] large (%.1f%% > %.1f%%) — firing YOLO bg, keep tracking",
                                   bbox_ratio * 100, C.DETECT_MAX_AREA_RATIO * 100)
                    if not yolo_running.is_set() and state.target_label:
                        yolo_running.set()
                        snap = frame.copy()
                        threading.Thread(
                            target=_fire_yolo, args=(snap, capture_ts or time.monotonic()),
                        daemon=True, name="yolo-worker"
                        ).start()

                # Use the same eased center as the preview. Size/trust gates
                # above and below continue to inspect the raw tracker box.
                sx, sy, sw, sh = state.display_bbox or state.bbox
                cx_obj = sx + sw / 2.0
                cy_obj = sy + sh / 2.0

                # Alpha-beta filter on the centroid: predict → gate → correct.
                # dt is wall-clock between frames (variable on the Pi, so feed it
                # explicitly). The PID then drives off a smoothed, velocity-led,
                # outlier-gated offset rather than the jittery raw ViT bbox center.
                now_ab = time.perf_counter()
                ab_dt = 0.0 if last_ab_t is None else (now_ab - last_ab_t)
                last_ab_t = now_ab
                fx, fy, vx_f, vy_f, ab_gated = ab_filter.update(cx_obj, cy_obj, ab_dt)
                # Velocity feedforward: aim where the target will be in C.AB_LEAD_S,
                # not where it is now — cuts the lag on fast motion.
                lead_x = fx + vx_f * C.AB_LEAD_S
                lead_y = fy + vy_f * C.AB_LEAD_S
                dx = float(lead_x - w_fr / 2.0)
                dy = float(lead_y - h_fr / 2.0)
                if ab_gated:
                    logger.debug("[ab-gate] meas=(%.0f,%.0f) coast→(%.0f,%.0f) v=(%.0f,%.0f)px/s",
                                 cx_obj, cy_obj, fx, fy, vx_f, vy_f)

                # --- tracking_object log: position, motion, direction ---
                offset_mag = (dx ** 2 + dy ** 2) ** 0.5
                screen_x_pct = (cx_obj / w_fr) * 100
                screen_y_pct = (cy_obj / h_fr) * 100
                quadrant = ("TOP" if dy < 0 else "BOT") + "_" + ("LEFT" if dx < 0 else "RIGHT")
                if prev_dx is not None and prev_dy is not None:
                    ddx, ddy = dx - prev_dx, dy - prev_dy
                    if (ddx ** 2 + ddy ** 2) ** 0.5 > 2:
                        angle = ["→", "↗", "↑", "↖", "←", "↙", "↓", "↘"]
                        sector = int((math.degrees(math.atan2(-ddy, ddx)) + 180 + 22.5) / 45) % 8
                        direction = angle[sector]
                    else:
                        direction = "·"
                    moving_str = motion_state
                else:
                    direction, moving_str = "·", "INIT"
                logger.debug("[tracking_object] target='%s' pos=(%.0f%%,%.0f%%) quad=%s offset=(%.0f,%.0f) dist=%.0fpx state=%s dir=%s bbox_area=%.1f%% conf=%.2f yolo_age=%.1fs",
                            state.target_label, screen_x_pct, screen_y_pct, quadrant,
                            dx, dy, offset_mag, moving_str, direction, bbox_ratio * 100,
                            confidence, time.perf_counter() - last_yolo_confirm_t)

                # --- PID + velocity-feedforward continuous-fire with detector-gated trust ---
                now_t = time.perf_counter()
                # Saccade vs pursuit: big offset → snappy relocation profile;
                # small offset → heavy fluid-head pursuit profile. Hysteresis
                # so the boundary doesn't flip-flop the speed cap every frame.
                if saccade_mode:
                    if offset_mag < C.SACCADE_EXIT_FRAC * w_fr:
                        saccade_mode = False
                elif offset_mag > C.SACCADE_OFFSET_FRAC * w_fr:
                    saccade_mode = True
                # The tracking loop is a declared-bound path like any other: its
                # own pursuit/saccade ceilings (55/100 deg/s) are tuning, not
                # permission. A body that declares a lower motion.max_speed wins
                # — this is the only place the loop's speed is chosen, so it is
                # the whole gate.
                # Apply affect before the safety cap so style cannot raise it.
                self._apply_motion_profile(saccade_mode)
                # Tiered dead zone: true zero inside INNER, lazy creep toward
                # center up to the outer edge, full error beyond (continuous).
                err_dx = soft_deadband(dx, w_fr * C.DEAD_ZONE_INNER_PCT,
                                       w_fr * C.DEAD_ZONE_YAW_PCT, C.DEAD_ZONE_CREEP_GAIN)
                err_dy = soft_deadband(dy, h_fr * C.DEAD_ZONE_INNER_PCT,
                                       h_fr * C.DEAD_ZONE_PITCH_PCT, C.DEAD_ZONE_CREEP_GAIN)
                # Target pixel speed (alpha-beta velocity) — drives the feedforward
                # and keeps a centered-but-moving target being panned.
                speed_pxs = (vx_f ** 2 + vy_f ** 2) ** 0.5
                moving_ff = speed_pxs > C.VFF_MOVING_MIN_PXS
                centered = err_dx == 0.0 and err_dy == 0.0
                yolo_age = now_t - last_yolo_confirm_t
                # Bbox-trust guard: ViT bloated past its last trusted lock (or the
                # absolute ceiling) → centroid is garbage. Hold the servo instead
                # of chasing it; YOLO redetect / ghost-lock retry will relock.
                # Untrusted only when the bbox overflows the frame (ViT dissolved).
                # A real object — even a person standing close — is ≤ frame, so
                # this never freezes a legitimately large target.
                cur_area_px = bw * bh
                bloated_vs_trust = (
                    self._track_init_area > 0
                    and cur_area_px > self._track_init_area * C.BLOAT_HOLD_MULT
                )
                bbox_untrusted = bbox_ratio >= C.BBOX_FREEZE_RATIO or bloated_vs_trust
                # Publish the raw box and the *capture* time together, not
                # the later inference time or the separate preview box.
                sample = _trusted_face_measurement(
                    state, raw_bbox, w_fr, h_fr, confidence,
                    capture_ts if atomic_capture else 0.0,
                    bbox_ratio, bbox_untrusted, yolo_age)
                # Only the MIT aim stream can use a partially visible box.
                # Keep detector trust and capture time identical to the raw stream.
                aim = None
                box = _aim_box(raw_bbox, display, w_fr, h_fr)
                if box is not None:
                    observation = _trusted_face_measurement(
                        state, box, w_fr, h_fr, confidence,
                        capture_ts if atomic_capture else 0.0,
                        bbox_ratio, bbox_untrusted, yolo_age, edge=True)
                    if observation is not None:
                        aim = (observation, raw_bbox)
                _publish_face_measurement(state, measurement_generation, sample, aim)
                # Ghost-lock recovery: ViT sometimes reports ok=True with a bbox
                # larger than the frame (lock dissolved into background). If that
                # persists with no detector confirm, _do_retry instead of breaking
                # — gives one chance to relocate via YOLO/YuNet before giving up
                # the session.
                if bbox_ratio > 0.95 and yolo_age >= 3.0:
                    logger.warning("[ghost-lock] bbox=%.0f%% no-detect=%.1fs → forced retry",
                                   bbox_ratio * 100, yolo_age)
                    if _do_retry():
                        last_yolo_confirm_t = time.perf_counter()
                        continue
                    break
                if yolo_age >= C.STOP_NO_YOLO_S:
                    logger.warning("[yolo-trust] no YOLO confirm for %.1fs > %.1fs — stopping ghost",
                                   yolo_age, C.STOP_NO_YOLO_S)
                    break
                elif bbox_untrusted:
                    # Bloated/garbage bbox — hold position, reset PID so the
                    # integral doesn't wind up while we wait for a clean relock.
                    self._yaw_pid.reset()
                    self._pitch_pid.reset()
                    motion_state = "BLOAT-HOLD"
                    self._follower.hold()
                    if not yolo_running.is_set() and state.target_label:
                        last_yolo_t = 0  # force YOLO redetect ASAP to relock
                    logger.info("[bbox] untrusted (%s): area=%.0f%% cur_px=%.0f trust_px=%.0f — HOLD servo, await YOLO relock",
                                "overflow" if bbox_ratio >= C.BBOX_FREEZE_RATIO else "bloat>%.1fx" % C.BLOAT_HOLD_MULT,
                                bbox_ratio * 100, cur_area_px, self._track_init_area)
                elif centered and not moving_ff and not fixed_camera:
                    # Truly centered AND still — hold and let the integral clear.
                    # (A centered but MOVING target falls through to keep panning
                    # on feedforward so it never drifts out before the PID reacts.)
                    self._yaw_pid.reset()
                    self._pitch_pid.reset()
                    # A previous PID goal can still be several command units
                    # away. Retarget to the current pose; merely stopping new
                    # PID fires lets the follower overshoot that stale goal and
                    # then reverse on the next camera correction.
                    self._follower.hold()
                    motion_state = "CENTERED"
                elif confidence < C.SERVO_MIN_CONF:
                    # Tracker barely holding the lock — don't chase, even with a
                    # fresh detector confirm (conf 0.15–0.4 + confirm used to be
                    # a blind zone that kept the servo hunting ghosts). Tracker
                    # keeps updating; PID resumes once confidence recovers.
                    self._yaw_pid.reset()
                    self._pitch_pid.reset()
                    motion_state = "LOW-CONF-HOLD"
                    self._follower.hold()
                elif yolo_age >= C.TRUST_TRACKER_S and confidence < C.TRACKER_TRUST_CONF:
                    # Tracker AND detector both unsure — hold servo, don't chase
                    # phantom. If ViT confidence is high we trust the tracker
                    # even without detector confirm (face moving fast often makes
                    # YuNet miss while ViT keeps a good lock).
                    motion_state = "WAIT-YOLO"
                    self._follower.hold()
                elif fixed_camera:
                    self._follower.command_fixed_camera(dx, dy, w_fr, camera_reference)
                    motion_state = "FIXED-CAMERA"
                    servo_count += 1
                    last_servo_t = now_t
                elif (now_t - last_servo_t) >= C.SERVO_COOLDOWN_S:
                    motion_state = "SACCADE" if saccade_mode else "CHASING"
                    # Position PID on the soft-deadbanded error. Yaw sign: dx>0
                    # (object on right) → base_yaw must INCREASE to chase right
                    # (verified empirically vs legacy gimbal path).
                    yaw_pid = self._yaw_pid.update(err_dx)
                    pitch_pid = self._pitch_pid.update(err_dy)
                    # Velocity feedforward: convert target pixel velocity → a
                    # per-fire angular step so the camera pans at the target's
                    # speed with zero position error. deg_per_px is the same on
                    # both axes for square pixels (vert FOV = horiz FOV·h/w).
                    dt_fire = (min(C.VFF_MAX_DT_S, now_t - last_servo_t)
                               if last_servo_t > 0 else 1.0 / loop_fps)
                    deg_per_px = C.CAMERA_FOV_DEG / w_fr
                    yaw_ff = C.VFF_GAIN * vx_f * deg_per_px * dt_fire
                    pitch_ff = C.VFF_GAIN * vy_f * deg_per_px * dt_fire
                    # Combine and clamp to the PID output limit so ff + pid can't
                    # exceed the per-fire travel cap.
                    _lim = C.PID_OUTPUT_MAX_DEG
                    yaw_step = max(-_lim, min(_lim, yaw_pid + yaw_ff))
                    pitch_correction = max(-_lim, min(_lim, pitch_pid + pitch_ff))
                    logger.info("[pid-fire] offset=(%.0f,%.0f) v=(%.0f,%.0f)px/s → yaw=%.2f(ff%.2f) pitch=%.2f(ff%.2f) target='%s'",
                                dx, dy, vx_f, vy_f,
                                yaw_step, yaw_ff, pitch_correction, pitch_ff, state.target_label)
                    self._follower.command_pid(yaw_step, pitch_correction)
                    servo_count += 1
                    last_servo_t = now_t
                prev_dx, prev_dy = dx, dy

                # Drain YOLO result queue — re-init tracker ONLY when it has
                # clearly diverged. Blindly reiniting on every YOLO confirm causes
                # ViT to bbox-bloat after re-init, which "teleports" the centroid
                # and lurches the servo (the main cause of jerky tracking).
                try:
                    if face_lock is not None:
                        raise queue.Empty  # Face confirmations were processed before publication.
                    detection = yolo_q.get_nowait()
                    # Stale detections cannot confirm the current lock or move it.
                    if time.monotonic() - detection.captured_at > 2.0:
                        raise queue.Empty
                    yolo_bbox = detection.bbox
                    if yolo_bbox is not None:
                        miss_count = 0
                        last_yolo_confirm_t = time.perf_counter()
                        cur_bbox = state.bbox
                        cur_area = (cur_bbox[2] * cur_bbox[3]) if cur_bbox else 0
                        yolo_area = yolo_bbox[2] * yolo_bbox[3]
                        # Detection gate (outlier rejection): reject a box whose
                        # area is wildly off the recent median — a false detection
                        # the tracker must NOT reinit to. Median over a short window
                        # tolerates real scale changes (person approaching) while
                        # dropping single-frame glitches (15k↔300k swings observed).
                        recent_yolo_areas.append(float(yolo_area))
                        if len(recent_yolo_areas) > 5:
                            recent_yolo_areas.pop(0)
                        area_outlier = False
                        med = 0.0
                        if len(recent_yolo_areas) >= 3:
                            med = sorted(recent_yolo_areas)[len(recent_yolo_areas) // 2]
                            if med > 0 and (yolo_area > med * C.YOLO_AREA_GATE_MULT
                                            or yolo_area < med / C.YOLO_AREA_GATE_MULT):
                                area_outlier = True
                        # Center distance between tracker bbox and YOLO bbox
                        cdx = cdy = 0.0
                        if cur_bbox is not None:
                            cdx = (cur_bbox[0] + cur_bbox[2] / 2.0) - (yolo_bbox[0] + yolo_bbox[2] / 2.0)
                            cdy = (cur_bbox[1] + cur_bbox[3] / 2.0) - (yolo_bbox[1] + yolo_bbox[3] / 2.0)
                        center_dist = (cdx ** 2 + cdy ** 2) ** 0.5
                        # Reinit only when truly drifted. For a large bbox (e.g. full person
                        # at 70%+ frame), YOLO and tracker can legitimately disagree on
                        # center by 100–200px frame-to-frame just from how each draws the
                        # bbox edges. Scale the divergence threshold by the smaller bbox
                        # dimension so a 500-wide bbox tolerates ~200px center jitter.
                        cur_min_dim = min(cur_bbox[2], cur_bbox[3]) if cur_bbox else 0
                        diverge_threshold = max(120.0, cur_min_dim * 0.4)
                        bloated = cur_area > 0 and cur_area > yolo_area * 2.0
                        diverged = center_dist > diverge_threshold
                        # Reinit debounce: rate-limit reinits so a noisy detector
                        # can't reinit every frame (the churn that whipsaws the
                        # servo). Bypass the cooldown only when the lock is clearly
                        # lost (center past half the frame diagonal) so a real loss
                        # still recovers fast.
                        now_reinit = time.perf_counter()
                        frame_diag = (w_fr ** 2 + h_fr ** 2) ** 0.5
                        clearly_lost = center_dist > frame_diag * C.LOST_CENTER_FRAC
                        cooldown_ok = (now_reinit - last_reinit_t) >= C.REINIT_COOLDOWN_S
                        if area_outlier:
                            logger.info("[detect-gate] reject YOLO area=%d (median=%d, gate=%.0fx) "
                                        "— keep current lock", yolo_area, int(med), C.YOLO_AREA_GATE_MULT)
                        elif (bloated or diverged) and (cooldown_ok or clearly_lost):
                            logger.info("[drift-correct] reinit reason: bloated=%s diverged=%s lost=%s "
                                        "cur_area=%d yolo_area=%d center_dist=%.0fpx",
                                        bloated, diverged, clearly_lost, cur_area, yolo_area, center_dist)
                            reinit_frame = camera_capture.last_frame
                            if reinit_frame is not None:
                                _invalidate_face_measurement(state)
                                correction = corrected_tracker(
                                    detection, reinit_frame, create_tracker, vit_init, vit_update,
                                    time.monotonic(),
                                )
                                if correction is not None:
                                    with state.measurement_lock:
                                        state.measurement_generation += 1
                                        state.face_measurement = None
                                        state.face_aim = None
                                    state.tracker, state.bbox = correction
                                    self._track_init_area = float(state.bbox[2] * state.bbox[3])
                                    ab_filter.reset()
                                    last_reinit_t = now_reinit
                                    motion_state = "INIT"
                        else:
                            logger.debug("[drift-correct] tracker OK / debounced "
                                         "(bloated=%s diverged=%s cooldown_ok=%s "
                                         "cur_area=%d yolo_area=%d center_dist=%.0fpx)",
                                         bloated, diverged, cooldown_ok,
                                         cur_area, yolo_area, center_dist)
                    else:
                        yolo_miss_count += 1
                        logger.debug("YOLO scan: target not found (%d consecutive)", yolo_miss_count)
                except queue.Empty:
                    pass
                else:
                    if yolo_bbox is not None:
                        yolo_miss_count = 0

                # Force immediate YOLO redetect when object drifts to frame edge —
                # the tracker will lose lock before the normal interval fires.
                if face_lock is None and (abs(dx) > w_fr * 0.25 or abs(dy) > h_fr * 0.25) and not yolo_running.is_set():
                    last_yolo_t = 0
                    logger.info("[edge] offset=(%.0f,%.0f) > 25%% frame → force YOLO target='%s'",
                                dx, dy, state.target_label)

                # Fire background YOLO scan every C.YOLO_REDETECT_S.
                now = time.perf_counter()
                if face_lock is None and state.target_label and not yolo_running.is_set() and now - last_yolo_t >= C.YOLO_REDETECT_S:
                    last_yolo_t = now
                    yolo_running.set()
                    snap = frame.copy()
                    threading.Thread(
                        target=_fire_yolo, args=(snap, capture_ts or time.monotonic()),
                        daemon=True, name="yolo-worker"
                    ).start()

                # Log every ~2 seconds.
                frame_count += 1
                fps_elapsed = time.perf_counter() - fps_t0
                if fps_elapsed >= 2.0:
                    csrt_avg = t_csrt_acc / frame_count if frame_count else 0.0
                    frame_avg = fps_elapsed * 1000 / frame_count if frame_count else 0.0
                    logger.info(
                        "[track-loop] fps=%.1f tracker=%.0fms servo_fires=%d frame=%.0fms"
                        " offset=(%.0f,%.0f) bbox=%s target='%s'",
                        frame_count / fps_elapsed,
                        csrt_avg, servo_count,
                        frame_avg, dx, dy, state.bbox, state.target_label,
                    )
                    # System metrics snapshot
                    try:
                        import subprocess as _sp
                        cpu = float(open("/proc/loadavg").read().split()[0])
                        mem_info = open("/proc/meminfo").read()
                        mem_total = int(next(l.split()[1] for l in mem_info.splitlines() if "MemTotal" in l))
                        mem_avail = int(next(l.split()[1] for l in mem_info.splitlines() if "MemAvailable" in l))
                        mem_used_pct = (mem_total - mem_avail) / mem_total * 100
                        volt = _sp.check_output(["vcgencmd", "measure_volts", "core"],
                                                stderr=_sp.DEVNULL, text=True).strip()
                        logger.info("[tracking_system] cpu_load1=%.2f ram_used=%.0f%% voltage=%s", cpu, mem_used_pct, volt)
                    except Exception:
                        pass
                    frame_count = 0
                    t_csrt_acc = 0.0
                    servo_count = 0
                    fps_t0 = time.perf_counter()

                dt = time.perf_counter() - t0
                sleep_time = (1.0 / loop_fps) - dt
                if sleep_time > 0:
                    time.sleep(sleep_time)

        finally:
            animation_service._tracking_active = False
            animation_service._hold_mode = False
            state.running.clear()

            # Stop the follow worker before handing the bus back to idle.
            self._follower.join(timeout=2.0)
            self._follower.clear_goal()

            try:
                # Idle must interpolate from the physical pose where tracking
                # stopped. _current_state belongs to the animation loop and is
                # stale while the follower owns the bus; using it would make the
                # first idle frame jump toward a pre-tracking pose.
                current = animation_service.get_positions()
                if current:
                    animation_service._current_state = dict(current)
                with animation_service.bus_lock:
                    animation_service.robot.bus.sync_write(
                        "Goal_Velocity", {m: 0 for m in _TRACKING_MOTORS}
                    )
                    animation_service.robot.bus.sync_write(
                        "Acceleration", {m: 254 for m in _TRACKING_MOTORS}
                    )
                logger.info("Tracking ended — idle resuming from current pose")
            except Exception as e:
                logger.warning("Tracking ended — failed to seed idle pose: %s", e)

            if not animation_service._running.is_set():
                animation_service._running.set()
                animation_service._event_thread = threading.Thread(
                    target=animation_service._event_loop, daemon=True
                )
                animation_service._event_thread.start()

            # Restart idle. The tracking lock in _continue_playback cleared
            # _current_recording, so the revived event loop has nothing to
            # play and would return at its first guard forever — arm rigid with
            # torque on. Every other exit re-enters idle the same
            # way (music stop, aim, resume); this one used to be the gap.
            # dispatch, not _handle_play: playback belongs to the event thread.
            animation_service.dispatch("play", animation_service.idle_recording)
