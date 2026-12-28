"""Choose the face for the green tracker. All boxes are x,y,width,height."""
import logging
import math
from pathlib import Path
import threading

logger = logging.getLogger(__name__)


ACQUIRE = .60
KEEP = .55
CROP_CONFIRM = .55
SWITCH_SECONDS = .30
MAX_CONFIRM_AGE = 1.5
HANDOFF_SECONDS = .60
REACQUIRE_SECONDS = 3.
CROP_SIZE = 256
_crop_lock = threading.Lock()
_crop_detector = None


def matches(a, b):
    """Two estimates of the same face on the same capture, allowing profile views."""
    if a is None or b is None:
        return False
    x,y,w,h = a
    u,v,p,q = b
    return (min(w,h,p,q) > 0 and max(w,p) <= 1.8*min(w,p) and max(h,q) <= 1.65*min(h,q)
            and abs(x+w/2-u-p/2) <= .50*min(w,p)
            and abs(y+h/2-v-q/2) <= .45*min(h,q))


def plausible(row, width, height):
    """Loose geometry checks on YuNet's five landmarks. No frontal-pose requirement."""
    x,y,w,h = row[:4]
    if not (0 < w <= width and 0 < h <= height and .42*h <= w <= 1.45*h
            and -.4*w <= x <= width-.6*w and -.4*h <= y <= height-.6*h):
        return False
    points = list(zip(row[4:14:2],row[5:14:2]))
    if not all(x-.2*w <= u <= x+1.2*w and y-.2*h <= v <= y+1.2*h for u,v in points):
        return False
    left,right,nose,mouth1,mouth2 = points
    # Project the nose onto the line between the eye and mouth midpoints.
    # The two eyes can nearly coincide in a profile.
    ex,ey = ((i+j)/2 for i,j in zip(left,right))
    dx,dy = (mouth1[0]+mouth2[0])/2-ex, (mouth1[1]+mouth2[1])/2-ey
    dist = math.hypot(dx,dy)
    return (.15*h <= dist <= .72*h and dy >= .07*h
            and -.12*dist**2 <= (nose[0]-ex)*dx+(nose[1]-ey)*dy <= 1.2*dist**2)


def select(rows, width, height, incumbent=None, floor=0.):
    """Match the current face first. Rank by confidence and proximity only on acquisition."""
    candidates = []
    for row in (() if rows is None else rows):
        try:
            r = tuple(map(float, row))
        except (TypeError, ValueError, OverflowError):
            continue
        if (len(r)!=15 or not all(map(math.isfinite,r)) or not floor <= r[-1] <= 1
                or not plausible(r,width,height)):
            continue
        same = matches(r[:4],incumbent)
        if r[-1] >= (KEEP if same else ACQUIRE):
            candidates.append((r,same))
    if not candidates:
        return None
    if incumbent is not None:
        x,y,w,h = incumbent
        def distance(r):
            return (math.hypot((r[0]+r[2]/2-x-w/2)/w, (r[1]+r[3]/2-y-h/2)/h), -r[-1])
        current = [r for r,same in candidates if same]
        if current:
            return min(current,key=distance)
    best = max(r[-1] for r,_ in candidates)
    return max((r for r,_ in candidates if r[-1] >= best-.07),
               key=lambda r: (r[2]*r[3],r[-1],-r[0],-r[1]))


class FaceLock:
    """Confirm relocations with distinct detector captures, never ViT quality alone."""
    def __init__(self, previous=None):
        # A tracker restart can remember where to look but cannot publish an old box.
        self.anchor = previous.anchor if previous else None
        self.seen = previous.seen if previous else -math.inf
        self.confirmed = self.last = -math.inf
        self.pending = None

    def preference(self, captured):
        return self.anchor if captured-self.seen <= REACQUIRE_SECONDS else None

    def supports(self, box, captured, frame, people):
        """Use a body detection only to corroborate a change of subject."""
        # Called after YuNet and a mirrored crop agree. A close face may
        # fill the image, leaving no torso for the person detector.
        if self.anchor is None or matches(box, self.anchor):
            return True
        if captured-self.seen <= MAX_CONFIRM_AGE:
            return False
        return people is None or people.accepts(frame, box, captured)

    def follows(self, box, width, height, now):
        if now-self.confirmed > MAX_CONFIRM_AGE or self.anchor is None:
            return False
        x,y,w,h = self.anchor
        u,v,p,q = box
        # Compare consecutive tracker frames, not the smoothed display or the
        # last slow detector result. Gradual movement has no cumulative limit.
        return (min(w,h,p,q)>0 and max(w,p)<=1.6*min(w,p) and max(h,q)<=1.6*min(h,q)
                and abs(x+w/2-u-p/2) <= .55*min(w,p)
                and abs(y+h/2-v-q/2) <= .55*min(h,q)
                and math.hypot((x+w/2-u-p/2)/width,(y+h/2-v-q/2)/height) <= .085)

    def observe(self, box, tracked, captured, now):
        """'keep' confirms the captured track. 'switch' permits a corrected tracker."""
        if not math.isfinite(captured) or not 0 < captured <= now or captured <= self.last or now-captured>.5:
            return None
        self.last = captured
        if box is None:
            self.pending = None
            return None
        if matches(box,tracked) and now-self.confirmed <= MAX_CONFIRM_AGE:
            self.seen = self.confirmed = captured
            self.pending = None
            return 'keep'
        # Don't count even a very confident challenger during a head turn.
        # The camera moves too, so image motion alone is no evidence of life.
        away = self.anchor is not None and not matches(box,self.anchor)
        if away and captured-self.seen <= MAX_CONFIRM_AGE:
            self.pending = None
            return None
        if (self.pending is None or captured-self.pending[2] > .65
                or not matches(box,self.pending[0]) or away != self.pending[3]):
            self.pending = (box,captured,captured,away,1)
            return None
        _,first,_,_,count = self.pending
        self.pending = (box,first,captured,away,count+1)
        if captured-first+1e-9 < (HANDOFF_SECONDS if away else SWITCH_SECONDS):
            return None
        if away and count+1 < 3:
            return None
        return 'switch'

    def accept(self, box, captured):
        self.anchor = box
        self.seen = self.confirmed = captured
        self.pending = None


def _crop_rows(image):
    # A separate fixed-size detector avoids changing the shared detector's
    # input size while another HAL route is using it.
    import cv2
    global _crop_detector
    with _crop_lock:
        if _crop_detector is None:
            model = Path(__file__).with_name('models')/'face_detection_yunet_2023mar.onnx'
            _crop_detector = cv2.FaceDetectorYN.create(
                str(model), '', (CROP_SIZE,CROP_SIZE), KEEP, .3, 50)
        return _crop_detector.detect(image)[1]


def verify_crop(frame, box):
    """Require a second face at the expected position in a mirrored, rescaled view."""
    import cv2
    x,y,w,h = box
    height,width = frame.shape[:2]
    side = min(height,width,max(1,round(2*max(w,h))))
    left = max(0,min(width-side,round(x+(w-side)/2)))
    top = max(0,min(height-side,round(y+(h-side)/2)))
    patch = frame[top:top+side,left:left+side]
    image = cv2.flip(cv2.resize(patch,(CROP_SIZE,CROP_SIZE)),1)
    scale = CROP_SIZE/side
    projected = ((side-(x-left+w))*scale,(y-top)*scale,w*scale,h*scale)
    match = select(_crop_rows(image),CROP_SIZE,CROP_SIZE,projected,CROP_CONFIRM)
    return match is not None and matches(match[:4],projected)


def person_available(detector):
    from importlib.util import find_spec
    from hal.drivers.tracking import detection
    return (callable(getattr(detector,'detect_candidates',None))
            and bool(getattr(detection,'_DETECT_LOCAL_ENABLED',False))
            and Path(getattr(detection,'_LOCAL_MODEL_PATH','')).is_file()
            and find_spec('ultralytics') is not None)


def person_supports(box, persons):
    """Require the face near the head of a person, not just anywhere on a torso."""
    x,y,w,h = box
    cx,cy = x+w/2,y+h/2
    for (left,top,width,height),score in persons:
        if (score >= .40 and width >= .75*w and height >= .92*h
                and left <= cx <= left+width
                and top <= cy <= top+min(.50*height,1.5*h)
                and min(x+w,left+width)-max(x,left) >= .65*w):
            return True
    return False


class PersonCheck:
    """Local COCO detections only, from the background confirmation thread."""
    def __init__(self, detector):
        self.detector = detector
        self.stamp = -math.inf
        self.people = []
        self.shape = None

    def accepts(self, frame, box, captured):
        # A body box can corroborate a sequence of face detections. It
        # never supplies an aim, nor extends the age of an observation.
        if self.shape != frame.shape or not 0 <= captured-self.stamp < .80:
            self.stamp = captured
            self.shape = frame.shape
            self.people = []
            self.people = self.detector.detect_candidates(frame,'person',min_conf=.4)
        return person_supports(box,self.people)


def detect(frame, incumbent=None, previous=None, confirm=None):
    """Reuse the OS detector and its native input size. No person or remote fallback."""
    from hal.drivers.tracking.detection import _get_yunet, _YUNET_CONF, _FACE_DETECTOR_ENABLED
    from hal.drivers.tracking.frame_utils import downscale, scale_bbox
    if not _FACE_DETECTOR_ENABLED:
        return None
    detector = _get_yunet()
    if detector is None:
        return None
    small,scale = downscale(frame)
    h,w = small.shape[:2]
    detector.setInputSize((w,h))
    _,rows = detector.detect(small)
    preference = incumbent if incumbent is not None else previous
    hint = scale_bbox(preference,scale) if preference is not None else None
    floor = _YUNET_CONF if incumbent is not None else max(ACQUIRE,_YUNET_CONF)
    remaining = [] if rows is None else list(rows)
    for _ in range(min(3,len(remaining))):
        chosen = select(remaining,w,h,hint,floor)
        if chosen is None:
            break
        x,y,p,q = chosen[:4]
        left,top = max(0,x),max(0,y)
        box = scale_bbox((left,top,min(w,x+p)-left,min(h,y+q)-top),1/scale)
        if ((incumbent is not None and matches(chosen[:4],hint))
                or (verify_crop(frame,box) and (confirm is None or confirm(box)))):
            logger.info("[tracking_yunet] face bbox=(%d,%d,%d,%d) score=%.3f count=%d",
                        x,y,p,q,chosen[-1],len(rows))
            return box
        # A failed window must not mask a valid second candidate in the same image.
        remaining = [r for r in remaining if tuple(r) != chosen]
    return None
