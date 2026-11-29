"""Which frame between two face checks was the sharpest — measured in the shadow.

In the PIR window the stream decodes about ten frames a second, but a face
check runs at most every half second and always on the newest frame. A step
or a turn of the head blurs some frames and not others, so the newest frame
is often not the best one the camera delivered since the last check.

This module scores every decoded frame cheaply on the region where the face
is (or should be), keeps the single best candidate since the last check, and
— in "shadow" mode — hands it to a background worker that runs the same face
identification on it and writes one comparison line into the log. The real
face check, the unlock window, the budget and every notification are left
exactly as they are; the log is the only output. Whether picking the sharpest
frame would have helped is decided from those lines
(`tools/face_shadow_report.py`) before anything acts on it.

Sharpness is the variance of the Laplacian of the region in grey, resized to
96 px on its long side. It is the measure `face_quality` already uses (so the
numbers read alike in the logs), one 3x3 pass on about 7000 pixels, and the
fixed size makes a near and a far face comparable. Tenengrad (Sobel gradient
energy) is a little more robust to sensor noise but needs two passes, and the
INTER_AREA downscale already averages most of that noise away. Dark (<16) and
clipped (>240) pixels have no texture to measure, and a frame that is sharp
only because of a blown-out highlight is no better for the face, so the score
is multiplied by the fraction of usable pixels.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

import cv2
import numpy as np

MODES = ("off", "shadow", "on")
SCORE_SIDE = 96
MIN_REGION_PIXELS = 16
DARK_LEVEL = 16
CLIPPED_LEVEL = 240
# A face found this long ago no longer says where the face is now; the person
# box takes over.
FACE_ROW_MAX_AGE = 2.0
# The face box grows by half (a quarter on each side): blur shows best on the
# hairline and the face outline, which a tight YuNet box cuts off.
FACE_EXPAND = 0.5
# Without a face the head is somewhere in the top of the person box.
PERSON_TOP_FRACTION = 0.4
# A candidate older than this is replaced by the next frame: when checks pause
# (budget spent, burst stopped) the "best since the last check" would otherwise
# be a frame of somebody who has long moved.
CANDIDATE_MAX_AGE = 2.0


def parse_mode(value) -> str:
    mode = str(value or "off").strip().lower()
    return mode if mode in MODES else "off"


def clamp_region(region, shape) -> Optional[tuple]:
    """(x1, y1, x2, y2) inside the frame, or None when too small to score."""
    if region is None:
        return None
    try:
        x1, y1, x2, y2 = (int(round(float(v))) for v in region[:4])
    except (TypeError, ValueError, OverflowError):
        return None
    height, width = shape[:2]
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(width, x2), min(height, y2)
    if x2 - x1 < MIN_REGION_PIXELS or y2 - y1 < MIN_REGION_PIXELS:
        return None
    return x1, y1, x2, y2


def face_region(face_row) -> Optional[tuple]:
    """A YuNet row (x, y, w, h, ...) in frame pixels, grown by FACE_EXPAND."""
    if face_row is None:
        return None
    try:
        x, y, w, h = (float(v) for v in face_row[:4])
    except (TypeError, ValueError, IndexError):
        return None
    if not np.isfinite([x, y, w, h]).all() or w <= 0 or h <= 0:
        return None
    dx, dy = w * FACE_EXPAND / 2, h * FACE_EXPAND / 2
    return x - dx, y - dy, x + w + dx, y + h + dy


def person_head_region(box) -> Optional[tuple]:
    """The top PERSON_TOP_FRACTION of a YOLO person box (x1, y1, x2, y2)."""
    if box is None:
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in box[:4])
    except (TypeError, ValueError, IndexError):
        return None
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y1 + (y2 - y1) * PERSON_TOP_FRACTION


def choose_region(face_row, face_row_age: Optional[float], person_box) -> tuple:
    """(region, source): the recent face, else the head of the person box."""
    if face_row is not None and face_row_age is not None and face_row_age <= FACE_ROW_MAX_AGE:
        region = face_region(face_row)
        if region is not None:
            return region, "face"
    region = person_head_region(person_box)
    if region is not None:
        return region, "person"
    return None, "none"


def sharpness_score(frame, region) -> Optional[float]:
    """Laplacian variance of the region at SCORE_SIDE px, times the usable fraction.

    None when there is nothing to score (no frame, region missing, too small or
    outside the frame).
    """
    if frame is None or getattr(frame, "size", 0) == 0:
        return None
    box = clamp_region(region, frame.shape)
    if box is None:
        return None
    x1, y1, x2, y2 = box
    crop = frame[y1:y2, x1:x2]
    # A head region of a QXGA frame can be ~1000 px wide; area-averaging all
    # of it costs ~2 ms. Plain decimation to at most twice the target first
    # brings that to ~0.3 ms; the INTER_AREA step that follows still
    # averages 2x2 and more, which is what keeps sensor noise out.
    step = max(1, max(crop.shape[:2]) // (2 * SCORE_SIDE))
    if step > 1:
        crop = crop[::step, ::step]
    height, width = crop.shape[:2]
    scale = SCORE_SIDE / float(max(height, width))
    size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
    # Resize first, then convert: the colour conversion runs on ~9k pixels
    # instead of the whole crop. INTER_AREA when shrinking averages noise
    # away; a region smaller than SCORE_SIDE is upscaled linearly.
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    small = cv2.resize(crop, size, interpolation=interp)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
    variance = float(cv2.Laplacian(gray, cv2.CV_32F).var())
    bad = float(np.count_nonzero((gray < DARK_LEVEL) | (gray > CLIPPED_LEVEL))) / gray.size
    return variance * (1.0 - bad)


@dataclass
class Candidate:
    frame: object
    score: float
    region: tuple
    source: str
    person_box: object
    at: float
    capture_ms: Optional[int]


class SharpestFrameTracker:
    """The single best-scoring frame since the last face check.

    Holds one frame reference at most. `reset()` after every face check, and
    whenever the window closes, so a frame is never pinned longer than that.
    """

    def __init__(self, max_age: float = CANDIDATE_MAX_AGE):
        self.max_age = max_age
        self.best: Optional[Candidate] = None
        self.newest: Optional[Candidate] = None
        self.count = 0

    def offer(self, candidate: Candidate) -> None:
        self.count += 1
        self.newest = candidate
        if (
            self.best is None
            or candidate.score > self.best.score
            or candidate.at - self.best.at > self.max_age
        ):
            self.best = candidate

    def take(self) -> tuple:
        """(best, newest, count) and reset."""
        result = (self.best, self.newest, self.count)
        self.reset()
        return result

    def reset(self) -> None:
        self.best = None
        self.newest = None
        self.count = 0


def age_ms(newer: Candidate, older: Candidate) -> int:
    """Milliseconds between two candidates' captures.

    The camera's own capture clock (X-Timestamp, ms since boot, uint32) when
    both frames carry it and the difference is plausible; the local arrival
    time otherwise (a camera reboot or wrap between the two).
    """
    if newer.capture_ms is not None and older.capture_ms is not None:
        delta = (int(newer.capture_ms) - int(older.capture_ms)) % (1 << 32)
        if delta < 60_000:
            return int(delta)
    return int(round((newer.at - older.at) * 1000))


def _fmt(value, spec=".3f") -> str:
    return "-" if value is None else format(value, spec)


def summarise_check(check) -> dict:
    """What the log needs from a FaceResult: outcome, lead name, door score."""
    if check is None:
        return {"outcome": "-", "lead": "-", "score": None}
    outcome = getattr(getattr(check, "outcome", None), "value", getattr(check, "outcome", "-"))
    lead_score = getattr(check, "lead_score", None)
    score = lead_score if lead_score is not None else getattr(check, "score", None)
    return {
        "outcome": str(outcome),
        "lead": getattr(check, "lead_name", None) or "-",
        "score": score,
    }


def shadow_line(newest: dict, best: Optional[dict], **extra) -> str:
    """The one "Face shadow:" log line; `best=None` means the newest was best."""
    head = (
        f"Face shadow: newest score={_fmt(newest.get('score'))} outcome={newest['outcome']} "
        f"lead={newest['lead']} sharp={_fmt(newest.get('sharp'), '.1f')}"
    )
    tail = " ".join(f"{key}={value}" for key, value in extra.items())
    if best is None:
        return f"{head} | best=newest {tail}".rstrip()
    return (
        f"{head} | best score={_fmt(best.get('score'))} outcome={best['outcome']} "
        f"lead={best['lead']} sharp={_fmt(best.get('sharp'), '.1f')} {tail}"
    ).rstrip()


@dataclass
class ShadowJob:
    candidate: Candidate
    newest: dict
    n_candidates: int
    age_ms: int
    margin: float
    log_prefix: str = ""


class ShadowWorker:
    """One background thread, one job at a time, never waited on.

    `submit` returns at once: False (and the job is dropped) while a job is
    queued or running. The frame of a dropped job is released immediately, so
    the worker pins at most the one frame it is working on.

    `identifier_factory` builds the face identifier lazily, in the worker
    thread, on the first job: the shadow gets its own YuNet/SFace objects
    instead of sharing the main path's (see Detector.shadow_copy).
    """

    def __init__(
        self,
        identifier_factory: Callable[[], object],
        crop: Callable,
        nice: int = 10,
        idle_release_seconds: float = 300.0,
    ):
        self._factory = identifier_factory
        self._crop = crop
        self._nice = nice
        # The shadow's own models cost ~100 MiB while loaded (measured with
        # OpenCV 4.14 and 5.0); about half of it goes back to the OS when they
        # are dropped. Visits are minutes apart, so they are dropped when idle.
        self._idle_release = idle_release_seconds
        self._identifier = None
        self._factory_failed = False
        self._slot: "queue.Queue[ShadowJob]" = queue.Queue(maxsize=1)
        self._busy = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self.dropped = 0
        self.done = 0

    def busy(self) -> bool:
        return self._busy.is_set()

    def submit(self, job: ShadowJob) -> bool:
        # Non-blocking acquire: the pipeline never waits here.
        if not self._lock.acquire(blocking=False):
            self.dropped += 1
            return False
        try:
            if self._busy.is_set():
                self.dropped += 1
                return False
            self._busy.set()
            self._ensure_thread()
            self._slot.put_nowait(job)
            return True
        except Exception:
            self._busy.clear()
            self.dropped += 1
            return False
        finally:
            self._lock.release()

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="face-shadow", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        # Lower priority for this thread only (Linux: setpriority on a TID).
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), self._nice)
        except (AttributeError, OSError, PermissionError):
            pass
        while True:
            try:
                job = self._slot.get(timeout=self._idle_release)
            except queue.Empty:
                if self._identifier is not None:
                    self._identifier = None
                    logging.debug("Face shadow models released (idle)")
                continue
            try:
                self._handle(job)
            except Exception as e:
                logging.debug(f"Face shadow job failed: {e}")
            finally:
                job = None
                self.done += 1
                self._busy.clear()

    def _identifier_or_none(self):
        if self._identifier is None and not self._factory_failed:
            try:
                self._identifier = self._factory()
            except Exception as e:
                logging.warning(f"Face shadow identifier unavailable: {e}")
                self._identifier = None
            if self._identifier is None:
                self._factory_failed = True
        return self._identifier

    def _handle(self, job: ShadowJob) -> None:
        identifier = self._identifier_or_none()
        if identifier is None:
            return
        started = time.monotonic()
        candidate = job.candidate
        crop = self._crop(candidate.frame, candidate.person_box, job.margin)
        result = identifier.identify_person(crop)
        took = int(round((time.monotonic() - started) * 1000))
        best = summarise_check(result)
        best["sharp"] = candidate.score
        prefix = f"{job.log_prefix} " if job.log_prefix else ""
        logging.info(
            prefix
            + shadow_line(
                job.newest, best,
                age_ms=job.age_ms, n_candidates=job.n_candidates,
                src=candidate.source, took_ms=took, dropped=self.dropped,
            )
        )
