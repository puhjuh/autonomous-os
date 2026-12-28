"""Opt-in single-frame YuNet observations, independent of the LCD tracker.

A request reads one atomic capture, performs face detection on that exact frame,
and reports the detector score and capture-arrival timestamp together. It never
moves motors, changes the existing tracker, or saves
an image. No-face, multiple-face, clipped, stale, and busy results fail closed.
"""
from __future__ import annotations

import math
from pathlib import Path
import threading
import time

import cv2

from hal.drivers.tracking.motor_yunet import CameraDemand, MotorDetector
from hal.config import YUNET_CONFIDENCE_THRESHOLD
from hal.drivers.tracking.motor_focus import detect as focus_detect
from hal.drivers.tracking.frame_utils import downscale, scale_bbox

MODEL_PATH = Path(__file__).parent / "models" / "face_detection_yunet_2023mar.onnx"
MAX_CAPTURE_AGE = 0.35
MIN_INFERENCE_INTERVAL = 1.0 / 12.0  # One inference at a time. Skip duplicate captures.
# Multiple candidates need an unambiguous, strong winner. A singleton still
# uses the ordinary YuNet floor; these are not tracker-quality thresholds.
DOMINANT_FACE_MIN_SCORE = 0.60
DOMINANT_FACE_MIN_GAP = 0.20


def _create_detector():
    if not MODEL_PATH.is_file():
        raise FileNotFoundError("YuNet model not available")
    return cv2.FaceDetectorYN.create(
        str(MODEL_PATH), "", (320, 320),
        score_threshold=YUNET_CONFIDENCE_THRESHOLD, nms_threshold=0.3, top_k=50,
    )


class YuNetMeasurement:
    """Separate lazy detector; at most one inference is in flight per process."""

    def __init__(self, *, factory=_create_detector, clock=time.monotonic):
        self._factory = factory
        self._clock = clock
        self._detector = None
        self._lock = threading.Lock()
        self._last_capture = None
        self._last_result = None
        self._last_inference_at = None
        self._last_center = (.5,.5)
        self._demand = CameraDemand()
        self._motor = MotorDetector(MODEL_PATH, YUNET_CONFIDENCE_THRESHOLD)
        self._blaze = MotorDetector(Path.home()/".local/share/lamp/blazeface-2.1.0-cp312", .4, blaze=True)
        self._motor_until = 0.

    @staticmethod
    def _result(status, measurement=None):
        return {"status": status, "source": "yunet", "measurement": measurement}

    def exposure_check(self,camera):
        """Read-only sample, independent of face detection. Cache numbers only."""
        try:
            frame,captured=camera.last_frame_snapshot
            now=self._clock()
            if frame is None or not 0<captured<=now or now-captured>.5:
                return None
            timestamp,value=getattr(self,'_exposure_sample',(-10.,None))
            if 0<=now-timestamp<.8:
                return value
            h,w=frame.shape[:2]
            if min(w,h)<8:return None
            pixels=frame[::max(1,h//100),::max(1,w//160)]
            grey=cv2.cvtColor(pixels,cv2.COLOR_BGR2GRAY) if pixels.ndim==3 else pixels
            rows,cols=grey.shape
            center=grey[rows//4:3*rows//4,cols//4:3*cols//4]
            def pct(mask):return round(100*float(mask.mean()),1)
            value=dict(white=pct(grey>=250),black=pct(grey<=5),middle=pct(center>=250),level=round(float(grey.mean())))
            self._exposure_sample=(now,value)
            return value
        except Exception:
            return None

    def cached(self, camera):
        """Read a recent detection without running inference or blocking it."""
        if camera is None:
            return self._result("camera_unavailable")
        # Detection publishes a new result object in one assignment. Reading
        # that reference does not acquire the detector's nonblocking lock,
        # which could otherwise cause a motor caller to receive "busy".
        result = self._last_result
        scene = (result or {}).get("scene", {})
        meta = {}
        if scene and 0 <= self._clock()-scene["captured"] <= MAX_CAPTURE_AGE:
            meta = dict(visible_faces=len(scene["faces"]), frame_stamp=scene["captured"])
        meta['exposure']=self.exposure_check(camera)
        # The LCD follows the same apparent-nearest face even when the
        # single-face API returns multiple_faces. Keep its public result intact.
        if not result or not result.get("eye_target"):
            return dict(self._result("no_cached_face"), **meta)
        sample = dict(result["eye_target"])
        age = self._clock() - sample["captured_monotonic"]
        if not 0 <= age <= MAX_CAPTURE_AGE:
            return dict(self._result("stale_capture"),**meta)
        sample["bbox"] = list(sample["bbox"])
        sample["age_seconds"] = age
        return dict(self._result("ok", sample), source=result["source"], **meta)

    def measure(self, camera, *, motor=False, blaze=False, hint=None, center=False):
        blaze = motor and blaze
        engine = self._blaze if blaze else self._motor
        if camera is None:
            return self._result("camera_unavailable")
        if not self._lock.acquire(blocking=False):
            return self._result("busy")
        try:
            if motor:
                self._demand.renew(camera)
                self._motor_until = self._clock() + .75
                # Only one motor detector should be resident. This lock
                # also protects inference, so the old child is idle here.
                if not blaze and self._blaze.proc is not None:
                    self._blaze.close()
                try:
                    if not engine.warm():
                        return self._result("busy")
                except OSError:
                    return self._result("detector_unavailable")
            elif self._clock() < self._motor_until:
                # Other readers share completed results during MIT preview.
                # Never start a second heavy inference in a motor session.
                result = self._last_result
                if result:
                    age = self._clock() - result["scene"]["captured"]
                    if 0 <= age <= MAX_CAPTURE_AGE:
                        if result["measurement"]:
                            return dict(result, measurement=dict(result["measurement"], age_seconds=age))
                        return result
                return self._result("busy")
            snapshot = getattr(camera, "last_frame_snapshot", None)
            if not isinstance(snapshot, tuple) or len(snapshot) != 2:
                return self._result("atomic_capture_unavailable")
            frame, captured = snapshot
            now = self._clock()
            if (frame is None or type(captured) not in (int, float)
                    or not math.isfinite(captured) or not 0 < captured <= now
                    or now - captured > MAX_CAPTURE_AGE):
                return self._result("stale_capture")
            if self._last_capture is not None and captured < self._last_capture:
                # A capture restart or out-of-order timestamp must not look
                # like forward progress to a motor consumer.
                self._last_capture = self._last_result = None
                return self._result("capture_regressed")
            if (self._last_capture == captured and (self._last_result or {}).get("source") ==
                    ("blazeface" if blaze else "yunet") and
                    (not blaze or self._last_result.get("motor_detector",{}).get("center_only")==center)):
                result = self._last_result
                if result and result["measurement"]:
                    measurement = dict(result["measurement"])
                    measurement["age_seconds"] = now - captured
                    return dict(result, measurement=measurement)
                return result or self._result("no_face")
            if (not motor and self._last_inference_at is not None
                    and now - self._last_inference_at < MIN_INFERENCE_INTERVAL):
                # Return only the last *actual* detection, with its original
                # capture time. Never relabel it as a new frame or let it live
                # beyond the normal freshness window.
                result = self._last_result
                if result and result["measurement"]:
                    measurement = dict(result["measurement"])
                    age = now - measurement["captured_monotonic"]
                    if 0 <= age <= MAX_CAPTURE_AGE:
                        measurement["age_seconds"] = age
                        return dict(result, measurement=measurement)
                if result and result.get("scene",{}).get("faces") and 0 <= now-result["scene"]["captured"] <= MAX_CAPTURE_AGE:
                    return result
                return self._result("throttled")
            if not motor and self._detector is None:
                try:
                    self._detector = self._factory()
                    if self._detector is None:
                        raise RuntimeError("YuNet detector unavailable")
                except Exception:
                    return self._result("detector_unavailable")
            try:
                height, width = frame.shape[:2]
                if width <= 0 or height <= 0:
                    return self._result("invalid_frame")
                self._last_inference_at = self._clock()
                if blaze:
                    rows,view=focus_detect(engine,frame,captured,hint,center)
                    scale=1.
                elif motor:
                    rows, scale = engine.detect(frame)
                else:
                    small, scale = downscale(frame)
                    if not math.isfinite(scale) or scale <= 0:
                        return self._result("invalid_frame")
                    self._detector.setInputSize((small.shape[1], small.shape[0]))
                    _, rows = self._detector.detect(small)
                faces = []
                for row in (() if rows is None else rows):
                    try:
                        x, y, w, h = (float(v) for v in row[:4])
                        score = float(row[-1])
                    except (TypeError, ValueError, IndexError):
                        continue
                    if (not all(math.isfinite(v) for v in (x,y,w,h,score))
                            or not (.4 if blaze else YUNET_CONFIDENCE_THRESHOLD) <= score <= 1
                            or w <= 0 or h <= 0):
                        continue
                    faces.append((x,y,w,h,score))
                if self._clock() - captured > MAX_CAPTURE_AGE:
                    return self._result("stale_capture")
                if not faces:
                    result = self._result("no_face")
                else:
                    ranked = sorted(faces, key=lambda candidate: candidate[4], reverse=True)
                    dominant = (len(ranked) == 1 or
                                (ranked[0][4] >= DOMINANT_FACE_MIN_SCORE and
                                 ranked[0][4] - ranked[1][4] >= DOMINANT_FACE_MIN_GAP))
                    if not dominant:
                        result = self._result("multiple_faces")
                    else:
                        x,y,w,h,score = ranked[0]
                        box = scale_bbox((x,y,w,h), 1.0/scale)
                        bx,by,bw,bh = box
                        if bx <= 0 or by <= 0 or bx+bw >= width or by+bh >= height:
                            result = self._result("clipped_face")
                        else:
                            result = self._result("ok", {
                                "bbox": list(box), "width": width, "height": height,
                                "confidence": score, "confidence_kind": "face_detection",
                                "candidate_count": len(ranked),
                                "selection": "single" if len(ranked) == 1 else "dominant",
                                "captured_monotonic": captured,
                                "age_seconds": self._clock() - captured,
                            })
                if motor:
                    if blaze:
                        result["source"] = "blazeface"
                    result["motor_detector"] = dict(width=128 if blaze else round(width*scale),
                        inference_ms=round(1000*(self._clock()-self._last_inference_at),1))
                if blaze:
                    result["motor_detector"].update(view=view,center_only=center)
                visible = []
                for fx, fy, fw, fh, score in faces:
                    bx, by, bw, bh = map(int, scale_bbox((fx,fy,fw,fh), 1.0/scale))
                    if 0 < bx < bx+bw < width and 0 < by < by+bh < height:
                        visible.append([bx,by,bw,bh,score])
                result["scene"] = dict(captured=captured, width=int(width), height=int(height), faces=visible)
                if visible:
                    px,py=self._last_center
                    def key(row):
                        x,y,w,h,score=row
                        cx,cy=(x+w*.5)/width,(y+h*.5)/height
                        return ((w/width)*(h/height),-math.hypot(cx-px,cy-py),score,-cx,-cy)
                    x,y,bw,bh,confidence=max(visible,key=key)
                    self._last_center=((x+bw*.5)/width,(y+bh*.5)/height)
                    result['eye_target']=dict(bbox=[x,y,bw,bh],width=int(width),height=int(height),
                        confidence=confidence,confidence_kind='face_detection',selection='nearest',
                        candidate_count=len(visible),captured_monotonic=captured)
                else:self._last_center=(.5,.5)
                self._last_capture, self._last_result = captured, result
                return result
            except Exception:
                # Detection errors never reuse an old box.
                self._last_capture = self._last_result = None
                return self._result("detector_error")
        finally:
            self._lock.release()
