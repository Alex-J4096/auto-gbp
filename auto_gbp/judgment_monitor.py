"""Independent, best-effort observation of on-screen judgment banners."""
from pathlib import Path
import threading
import time

import cv2
import numpy as np


TEMPLATE_DIR = Path(__file__).with_name('judgment_templates')
LABELS = {'PERFECT', 'GREAT', 'GOOD', 'BAD', 'MISS'}


def features(frame):
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    gray = gray.astype(np.float32)
    # Remove smooth background gradients without amplifying resizing aliasing.
    return gray - cv2.GaussianBlur(gray, (0, 0), 3)


class JudgmentDetector:
    def __init__(self, directory=TEMPLATE_DIR, threshold=.65):
        self.threshold = threshold
        self.templates = []
        for path in sorted(Path(directory).glob('*.png')):
            label = path.stem.split('_')[0].upper()
            if label not in LABELS:
                continue
            source = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
            if source is None:
                raise ValueError(f'无法读取判定模板：{path}')
            for scale in (.8, .9, 1., 1.1, 1.2):
                template = features(cv2.resize(source, None, fx=scale / 2, fy=scale / 2))
                if np.count_nonzero(template) < 10:
                    raise ValueError(f'判定模板缺少文字边缘：{path}')
                self.templates.append((label, template))
        if not self.templates:
            raise ValueError(f'没有判定模板：{directory}')

    def detect(self, frame):
        edges = features(frame)
        best = (None, 0.)
        for label, template in self.templates:
            if any(a > b for a, b in zip(template.shape, edges.shape)):
                continue
            score = float(cv2.minMaxLoc(cv2.matchTemplate(edges, template, cv2.TM_CCOEFF_NORMED))[1])
            if score > best[1]:
                best = (label, score)
        return best if best[1] >= self.threshold else (None, best[1])


class JudgmentEpisodes:
    """Two-frame confirmation; a short recognition dropout isn't a new judgment."""
    def __init__(self, clear_seconds=.10):
        self.clear_seconds = clear_seconds
        self.reset()

    def reset(self):
        self.visible = self.candidate = None
        self.count = 0
        self.first = self.last_seen = None

    def update(self, label, captured):
        if label is None:
            self.candidate, self.count = None, 0
            if self.last_seen is not None and captured - self.last_seen >= self.clear_seconds:
                self.visible = None
            return None
        self.last_seen = captured
        if label != self.candidate:
            self.candidate, self.count, self.first = label, 1, captured
        else:
            self.count += 1
        if self.count >= 2 and label != self.visible:
            self.visible = label
            return label, self.first
        return None


class JudgmentMonitor:
    def __init__(self, log, detector, roi=(640, 580, 320, 110), fps=60):
        self.log, self.detector, self.roi, self.fps = log, detector, roi, fps
        self.lock = threading.Condition()
        self.region = None
        self.generation = 0
        self.pending = None
        self.staged = None
        self.next_capture = 0.
        self.stopping = False
        self.thread = threading.Thread(target=self.run, name='judgment-monitor', daemon=True)
        self.thread.start()

    def set_region(self, region):
        with self.lock:
            if region != self.region:
                self.region = dict(region) if region else None
                self.generation += 1
                self.pending = self.staged = None
                self.next_capture = 0.

    def capture_bounds(self, width, height):
        # Capture geometry must not follow the recognition sampling timer:
        # MSS recreates its Windows DIB whenever dimensions change.
        with self.lock:
            return self.bounds(width, height) if self.region is not None and not self.stopping else None

    def wants_frame(self, now):
        with self.lock:
            return self.region is not None and not self.stopping and now >= self.next_capture

    def bounds(self, width, height):
        x, y, w, h = self.roi
        return (round(x * width / 1600), round(y * height / 900),
                round((x+w) * width / 1600), round((y+h) * height / 900))

    def submit(self, pixels, captured):
        # One-slot mailbox: producers never wait for recognition or queue space.
        with self.lock:
            if self.region is None or self.stopping:
                return
            self.staged = (pixels, captured, self.generation)
            self.next_capture = captured + 1 / self.fps

    def dispatch(self):
        # Wake recognition only after this frame's note processing/scheduling.
        # It can overlap the next screen read rather than the main CV workload.
        with self.lock:
            if self.staged is not None and not self.stopping:
                self.pending, self.staged = self.staged, None
                self.lock.notify()

    def close(self):
        with self.lock:
            self.stopping = True
            self.pending = self.staged = None
            self.lock.notify()
        self.thread.join()

    def run(self):
        episodes = JudgmentEpisodes()
        generation = -1
        sequence = 0
        try:
            while True:
                with self.lock:
                    self.lock.wait_for(lambda: self.stopping or self.pending is not None)
                    if self.stopping:
                        return
                    pixels, captured, current = self.pending
                    self.pending = None
                if current != generation:
                    episodes.reset()
                    generation = current
                started = time.perf_counter()
                _, _, w, h = self.roi
                frame = cv2.resize(pixels, (round(w / 2), round(h / 2)))
                label, score = self.detector.detect(frame)
                event = episodes.update(label, captured)
                with self.lock:
                    valid = current == self.generation and not self.stopping
                if event and valid:
                    sequence += 1
                    name, first = event
                    self.log(f'[judgment] id=J{sequence} result={name} score={score:.3f} '
                             f'confirmed_ms={(captured-self.log.origin)*1000:.3f} '
                             f'queue_ms={(started-captured)*1000:.2f} '
                             f'detect_ms={(time.perf_counter()-started)*1000:.2f} '
                             f'source=visual episode=true', event_time=first)
        except Exception as exc:
            with self.lock:
                self.stopping = True
                self.pending = self.staged = None
            self.log(f'[judgment-monitor] stopped error={exc}')
