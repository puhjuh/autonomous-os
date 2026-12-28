"""Bounded on-device keyword spotting; audio remains in process memory only."""
from collections import deque
from pathlib import Path
from queue import Empty, Full, Queue
import threading
import time


class LocalWake:
    LABELS = frozenset(('LAMPY', 'LAMPEE', 'LAMPI', 'HEY_LAMPY', 'HEY_LAMPEE', 'HEY_LAMPI'))
    MAX_AGE_SECONDS = 1.5

    def __init__(self, model_dir, *, make_engine=None, clock=time.monotonic, queue_size=32):
        self.model_dir = Path(model_dir)
        self.clock = clock
        self.make_engine = make_engine or self._new_engine
        self.queue = Queue(maxsize=queue_size)
        self.lock = threading.Lock()
        self.epoch = 0
        self.sequence = 0
        self.processed_sequence = 0
        self.progress = threading.Event()
        self.hits = deque(maxlen=4)
        self.stopped = False
        self.state = 'starting'
        self.counts = {'frames': 0, 'processed': 0, 'drops': 0, 'hits': 0}
        self.thread = threading.Thread(target=self._run, name='local-wake', daemon=True)
        self.thread.start()

    @staticmethod
    def _new_engine(model_dir):
        import sherpa_onnx
        def one(pattern):
            found = list(model_dir.glob(pattern))
            if len(found) != 1:
                raise ValueError('invalid local wake model')
            return str(found[0])
        return sherpa_onnx.KeywordSpotter(
            tokens=str(model_dir / 'tokens.txt'),
            encoder=one('encoder*.int8.onnx'), decoder=one('decoder*.int8.onnx'),
            joiner=one('joiner*.int8.onnx'),
            keywords_file=str(model_dir / 'lampy_keywords.txt'),
            num_threads=1, provider='cpu')

    def reset(self):
        """Invalidate queued work and hits on any audio discontinuity."""
        with self.lock:
            self.epoch += 1
            self.hits.clear()
            self.progress.set()

    def feed(self, data, rate, overflowed=False):
        """Never wait for inference. Return a sequence number or None."""
        try:
            if overflowed or rate != 16000:
                self.reset()
                return None
            copy = data.copy()
            with self.lock:
                if self.stopped or self.state == 'failed':
                    return None
                self.sequence += 1
                self.counts['frames'] += 1
                sequence = self.sequence
                try:
                    self.queue.put_nowait((self.epoch, sequence, self.clock(), copy))
                except Full:
                    # Never join model state across a dropped audio frame.
                    self.epoch += 1
                    self.counts['drops'] += 1
                    self.hits.clear()
                    return None
                return sequence
        except Exception:
            self.reset()
            return None

    def consume(self, minimum_sequence=0):
        """Consume a recent hit from the current audio epoch once."""
        with self.lock:
            now = self.clock()
            while self.hits:
                epoch, sequence, captured = self.hits.popleft()
                age = now - captured
                if (epoch == self.epoch and sequence >= minimum_sequence
                        and 0 <= age <= self.MAX_AGE_SECONDS and not self.stopped):
                    return True
            return False

    def fence(self, epoch, timeout=.15):
        """Wait briefly for already-submitted frames, without holding the lock."""
        deadline = time.monotonic() + max(0., timeout)
        with self.lock:
            target = self.sequence
        while True:
            with self.lock:
                if self.epoch != epoch or self.stopped or self.state == 'failed':
                    return False
                if self.processed_sequence >= target:
                    return True
                self.progress.clear()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.progress.wait(remaining)

    def token(self):
        with self.lock:
            return self.epoch

    def snapshot(self):
        with self.lock:
            return dict(state=self.state, **self.counts)

    def close(self):
        with self.lock:
            self.stopped = True
            self.progress.set()
            self.epoch += 1
            self.hits.clear()
        self.thread.join(timeout=.5)
        while True:
            try:
                self.queue.get_nowait()
            except Empty:
                break

    def _run(self):
        try:
            import numpy as np
            engine = self.make_engine(self.model_dir)
            stream = engine.create_stream()
            stream_epoch = 0
            with self.lock:
                if self.stopped:
                    return
                self.state = 'running'
            while True:
                with self.lock:
                    if self.stopped:
                        return
                try:
                    epoch, sequence, captured, data = self.queue.get(timeout=.1)
                except Empty:
                    continue
                with self.lock:
                    if self.stopped:
                        return
                    if epoch != self.epoch:
                        continue
                if epoch != stream_epoch:
                    stream = engine.create_stream()
                    stream_epoch = epoch
                samples = np.asarray(data).reshape(-1).astype(np.float32) / 32768.0
                stream.accept_waveform(16000, samples)
                while engine.is_ready(stream):
                    engine.decode_stream(stream)
                    result = engine.get_result(stream)
                    if result:
                        engine.reset_stream(stream)
                        label = str(result).upper().replace(' ', '_')
                        with self.lock:
                            if label in self.LABELS and epoch == self.epoch and not self.stopped:
                                self.hits.append((epoch, sequence, captured))
                                self.counts['hits'] += 1
                with self.lock:
                    if epoch == self.epoch and not self.stopped:
                        self.counts['processed'] += 1
                        self.processed_sequence = sequence
                        self.progress.set()
        except Exception:
            # Keep the existing STT wake gate operational if model loading or
            # inference fails. Do not log audio or recognizer output.
            with self.lock:
                self.state = 'failed'
                self.hits.clear()
                self.progress.set()


class VideoEligibility:
    """Refresh local video state off the capture thread; stale is not eligible."""
    def __init__(self, source, *, clock=time.monotonic, interval=.25, max_age=1.0):
        self.source, self.clock = source, clock
        self.interval, self.max_age = interval, max_age
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.epoch = 0
        self.state = None
        self.measured = 0.0
        self.thread = threading.Thread(target=self._run, name='local-wake-video', daemon=True)
        self.thread.start()

    def invalidate(self):
        with self.lock:
            self.epoch += 1
            self.state = None
            self.measured = 0.0

    def allowed(self):
        now = self.clock()
        with self.lock:
            age = now - self.measured
            return self.state is False and 0 <= age <= self.max_age and not self.done.is_set()

    def close(self):
        self.done.set()
        self.invalidate()
        # A stuck optional player cannot block voice teardown.
        self.thread.join(timeout=.35)

    def _run(self):
        while not self.done.is_set():
            with self.lock:
                epoch = self.epoch
            try:
                payload = self.source()
                value = payload.get('active') if isinstance(payload, dict) else None
                if type(value) is not bool:
                    value = None
            except Exception:
                value = None
            with self.lock:
                if epoch == self.epoch and not self.done.is_set():
                    self.state = value
                    self.measured = self.clock()
            self.done.wait(self.interval)
