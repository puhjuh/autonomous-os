"""Lamp interaction policy. Converts a selected face to arm intent without motor I/O."""
from collections import deque
import math
from statistics import median


class FaceIntent:
    """Return an elevation correction and a reach offset relative to starting pose."""
    MAX_AGE = .4
    SCALE_NOISE = .06  # log ratio of apparent face size
    SHAPE_CHANGE = .25  # ignore unreliable scale changes on profile turns
    SCALE_FOR_FULL_REACH = math.log(2.)

    def __init__(self, threshold, ratio):
        self.threshold = threshold
        self.ratio = ratio
        self.sizes = deque(maxlen=3)
        self.baseline = None
        self.last_stamp = -math.inf
        self.elevating = False
        self.vertical = None
        self.offset = None

    def pause(self):
        self.sizes.clear()
        self.elevating = False
        self.vertical = None
        self.offset = None
        return 0., None, 'Waiting for face'

    def observe(self, face, now):
        if not face:
            return self.pause()
        try:
            stamp = face['captured_monotonic']
            width, height = face['width'], face['height']
            x, y, w, h = face['bbox']
            if (not all(math.isfinite(v) for v in (stamp,width,height,x,y,w,h))
                    or not 0 <= now-stamp <= self.MAX_AGE or stamp < self.last_stamp
                    or not (0 <= x < x+w <= width and 0 <= y < y+h <= height)):
                return self.pause()
        except (KeyError, TypeError, ValueError):
            return self.pause()

        if stamp-self.last_stamp > self.MAX_AGE:
            self.pause()
        dt=stamp-self.last_stamp
        error = .5-(y+h*.5)/height
        raw=error
        # Use capture time, so motor polling frequency cannot change tracking.
        # A centered or reversing face must cancel the old direction at once.
        continuing = self.elevating and self.vertical is not None and self.vertical*error > 0
        self.elevating = abs(error) > self.threshold*(.25 if continuing else 1.)
        if continuing and self.elevating:
            blend = -math.expm1(-(stamp-self.last_stamp)/.085)
            error = self.vertical + blend*(error-self.vertical)
        self.vertical = error if self.elevating else None
        elevation = 0.
        if self.elevating:
            # Same optical stop band and response shape as pan. The
            # elbow has different leverage, so use a separate scale.
            magnitude = min(1.,max(0.,min(abs(raw),abs(error))-.25*self.threshold)*2.)
            elevation = math.copysign((1-(1-magnitude)**2)*self.ratio,error)

        # A motor cycle can see the same frame many times. Count it once.
        scale = .5*math.log((w/width)*(h/height))
        shape = math.log(w/h)
        if stamp > self.last_stamp:
            self.last_stamp = stamp
            if self.baseline and abs(shape-self.baseline[1]) > self.SHAPE_CHANGE:
                self.sizes.clear()
                self.offset = None
            else:
                self.sizes.append((scale,shape))
        if not self.sizes or (self.baseline is None and len(self.sizes)<3):
            return elevation, None, 'Measuring distance' if not self.baseline else 'Checking face size'

        sizes,shapes = zip(*self.sizes)
        if self.baseline is None:
            if max(sizes)-min(sizes) > self.SCALE_NOISE or max(shapes)-min(shapes) > self.SHAPE_CHANGE:
                return elevation, None, 'Measuring distance'
            self.baseline = median(sizes),median(shapes)
        # A stationary face gives a fixed reach target, never an endless velocity.
        distance = self.baseline[0] - median(sizes)
        amount = max(0., abs(distance)-self.SCALE_NOISE)/self.SCALE_FOR_FULL_REACH
        wanted = math.copysign(min(1.,amount*self.ratio),distance)
        # Avoid jumps in bins of 2.5% of stroke. Filter once per capture,
        # never per motor tick. Discard the old direction on a crossing.
        if self.offset is None or self.offset*wanted <= 0:
            self.offset = wanted
        elif dt>0:
            self.offset += -math.expm1(-dt/.14)*(wanted-self.offset)
        return elevation, self.offset, 'At distance'
