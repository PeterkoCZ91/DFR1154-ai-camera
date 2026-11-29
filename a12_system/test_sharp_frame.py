"""Sharpest-frame shadow: the score, the candidate, the worker and the pipeline hook.

The shadow may only ever add a log line. The last tests drive the real
`_face_check -> _maybe_unlock_for_face` path with the shadow on and off and
require the same decisions, events and window state.
"""

import logging
import threading
import time

import cv2
import numpy as np
import pytest

from a12_system.sharp_frame import (
    Candidate,
    SharpestFrameTracker,
    ShadowJob,
    ShadowWorker,
    age_ms,
    choose_region,
    parse_mode,
    shadow_line,
    sharpness_score,
)
from a12_system.test_face_episode import _StubDetector
from a12_system.test_face_liveness import live_row
from a12_system.test_pipeline_face_unlock import check, unlock_pipeline
from a12_system.tools.face_shadow_report import parse_line, render, summarise


def texture(h=200, w=200, lo=40, hi=215, seed=1):
    rng = np.random.default_rng(seed)
    gray = rng.integers(lo, hi, size=(h, w), dtype=np.uint8)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


FULL = (0, 0, 200, 200)


# --- the score -----------------------------------------------------------

def test_sharp_texture_outscores_its_blurred_copy():
    sharp = texture()
    soft = cv2.GaussianBlur(sharp, (9, 9), 3)
    softer = cv2.GaussianBlur(sharp, (21, 21), 7)
    a, b, c = (sharpness_score(img, FULL) for img in (sharp, soft, softer))
    assert a > b > c > 0


def test_score_does_not_depend_on_region_size_much():
    """Normalised to 96 px: the same texture at two sizes ranks the same way
    against a blurred copy."""
    big = cv2.resize(texture(100, 100), (400, 400), interpolation=cv2.INTER_NEAREST)
    blurred = cv2.GaussianBlur(big, (31, 31), 10)
    assert sharpness_score(big, (0, 0, 400, 400)) > sharpness_score(blurred, (0, 0, 400, 400))


def test_clipped_pixels_are_penalised():
    img = texture()
    clean = sharpness_score(img, FULL)
    clipped = img.copy()
    clipped[:100] = 255   # half the region blown out: no texture, and no credit
    blown = sharpness_score(clipped, FULL)
    assert blown < clean * 0.6


def test_dark_texture_is_penalised():
    dark = texture(lo=0, hi=15)
    lit = texture(lo=0, hi=15) + 100
    assert sharpness_score(dark, FULL) == pytest.approx(0.0)
    assert sharpness_score(lit, FULL) > 0


@pytest.mark.parametrize("region", [None, (0, 0, 10, 10), (500, 500, 600, 600), (50, 50, 40, 90), ("a", 0, 1, 2)])
def test_missing_small_or_outside_region_has_no_score(region):
    assert sharpness_score(texture(), region) is None


def test_empty_frame_has_no_score():
    assert sharpness_score(None, FULL) is None
    assert sharpness_score(np.zeros((0, 0, 3), np.uint8), FULL) is None


def test_score_costs_about_a_millisecond_on_a_qxga_frame():
    """Micro-benchmark: a face region and a person-head region of a 2048x1536
    frame. Budget 1 ms; asserted loosely so a busy CI box does not flake."""
    frame = cv2.resize(texture(384, 512), (2048, 1536))
    regions = [(900, 400, 1200, 760), (700, 200, 1400, 900), (500, 100, 1500, 700)]
    for region in regions:
        sharpness_score(frame, region)          # warm-up
    runs = 200
    start = time.perf_counter()
    for _ in range(runs):
        for region in regions:
            sharpness_score(frame, region)
    per_call_ms = (time.perf_counter() - start) * 1000 / (runs * len(regions))
    print(f"sharpness_score: {per_call_ms:.3f} ms per call")
    assert per_call_ms < 5.0


# --- the region ----------------------------------------------------------

def test_a_recent_face_is_scored_grown_by_half():
    row = np.array([100, 100, 40, 60] + [0] * 11, dtype=np.float32)
    region, source = choose_region(row, 0.5, (0, 0, 400, 400))
    assert source == "face"
    assert region == pytest.approx((90, 85, 150, 175))


def test_a_stale_face_falls_back_to_the_top_of_the_person_box():
    row = np.array([100, 100, 40, 60] + [0] * 11, dtype=np.float32)
    region, source = choose_region(row, 5.0, (100, 50, 200, 250))
    assert source == "person"
    assert region == pytest.approx((100, 50, 200, 130))


def test_no_face_and_no_box_is_no_region():
    assert choose_region(None, None, None) == (None, "none")


def test_mode_parsing():
    assert parse_mode("Shadow") == "shadow"
    assert parse_mode("on") == "on"
    assert parse_mode(None) == "off"
    assert parse_mode("yes") == "off"


# --- the candidate -------------------------------------------------------

def cand(score, at, frame=None, capture_ms=None):
    return Candidate(frame if frame is not None else object(), score, FULL, "person", FULL, at, capture_ms)


def test_tracker_keeps_the_best_and_resets_on_take():
    t = SharpestFrameTracker()
    first, best, last = cand(1.0, 0.0), cand(5.0, 0.1), cand(2.0, 0.2)
    for c in (first, best, last):
        t.offer(c)
    assert t.take() == (best, last, 3)
    assert t.take() == (None, None, 0)


def test_tracker_replaces_a_stale_best():
    t = SharpestFrameTracker(max_age=1.0)
    t.offer(cand(9.0, 0.0))
    newer = cand(1.0, 1.5)
    t.offer(newer)
    assert t.best is newer


def test_age_prefers_the_camera_clock_and_handles_wrap():
    assert age_ms(cand(1, 10.0, capture_ms=5300), cand(1, 9.0, capture_ms=5000)) == 300
    assert age_ms(cand(1, 10.0, capture_ms=100), cand(1, 9.9, capture_ms=(1 << 32) - 100)) == 200
    # Camera rebooted between the two: back to local time.
    assert age_ms(cand(1, 10.0, capture_ms=10), cand(1, 9.75, capture_ms=900_000)) == 250
    assert age_ms(cand(1, 10.0), cand(1, 9.5)) == 500


# --- the worker ----------------------------------------------------------

class _BlockingIdentifier:
    def __init__(self, result):
        self.release = threading.Event()
        self.started = threading.Event()
        self.result = result
        self.calls = 0

    def identify_person(self, crop):
        self.calls += 1
        self.started.set()
        self.release.wait(5)
        return self.result


def _wait_idle(worker):
    for _ in range(400):
        if not worker.busy():
            return
        time.sleep(0.005)


def _job(frame=None):
    newest = {"outcome": "no_face", "lead": "-", "score": None, "sharp": 12.0}
    return ShadowJob(cand(30.0, 0.0, frame=frame), newest, 4, 300, 0.25, "[t]")


def test_worker_drops_when_busy_and_never_blocks(caplog):
    ident = _BlockingIdentifier(check(live_row(0), score=0.71))
    worker = ShadowWorker(lambda: ident, lambda frame, box, margin: frame)
    assert worker.submit(_job()) is True
    assert ident.started.wait(2)
    start = time.perf_counter()
    assert worker.submit(_job()) is False
    assert worker.submit(_job()) is False
    assert time.perf_counter() - start < 0.05
    assert worker.dropped == 2
    with caplog.at_level(logging.INFO):
        ident.release.set()
        for _ in range(200):
            if not worker.busy():
                break
            time.sleep(0.01)
    assert not worker.busy() and ident.calls == 1
    line = [r.getMessage() for r in caplog.records if "Face shadow:" in r.getMessage()]
    assert len(line) == 1
    assert "best score=0.710 outcome=resident lead=alice sharp=30.0" in line[0]
    assert "age_ms=300 n_candidates=4" in line[0] and "dropped=2" in line[0]
    # Free again: the next job is taken.
    ident.release.set()
    assert worker.submit(_job()) is True
    _wait_idle(worker)


def test_worker_without_an_identifier_stays_quiet(caplog):
    worker = ShadowWorker(lambda: None, lambda frame, box, margin: frame)
    with caplog.at_level(logging.INFO):
        assert worker.submit(_job()) is True
        for _ in range(200):
            if not worker.busy():
                break
            time.sleep(0.01)
    assert not worker.busy()
    assert not [r for r in caplog.records if "Face shadow:" in r.getMessage()]


# --- the pipeline hook ---------------------------------------------------

class _ShadowStub:
    def __init__(self, result):
        self.calls = []
        self.result = result

    def identify_person(self, crop):
        self.calls.append(crop.shape)
        return self.result


class _DetectorWithShadow(_StubDetector):
    def __init__(self, answers, shadow):
        super().__init__(answers)
        self.shadow = shadow
        self.copies = 0

    def shadow_copy(self):
        self.copies += 1
        return self.shadow


def _frames(n):
    """Alternating sharp and blurred frames: the sharp one is never the newest
    one checked, so every check has a shadow candidate."""
    sharp = cv2.resize(texture(120, 160), (640, 480), interpolation=cv2.INTER_NEAREST)
    soft = cv2.GaussianBlur(sharp, (31, 31), 10)
    return [(sharp.copy() if i % 2 == 0 else soft.copy()) for i in range(n)]


def _drive(p, frames_per_check=2, checks=4):
    """Score frames, run the real check on the newest, let the lock decide."""
    frames = _frames(frames_per_check * checks)
    for i in range(checks):
        batch = frames[i * frames_per_check:(i + 1) * frames_per_check]
        for frame in batch:
            p._note_sharp_frame(frame, p.clock["t"])
            p.clock["t"] += 0.1
        face, fresh = p._face_check(batch[-1])
        p._maybe_unlock_for_face(face, fresh)
        p.clock["t"] += 0.3
        worker = getattr(p, "_sharp_worker", None)
        for _ in range(200):
            if worker is None or not worker.busy():
                break
            time.sleep(0.005)


def _state(p):
    episode = p._face_episode
    return {
        "opened": list(p.opened),
        "events": list(p.db.events),
        "sent": [m for m, _ in p.sent],
        "recorded": [(r.outcome, r.name, r.score) for r in p.stats.recorded],
        "main_calls": len(p.detector.calls),
        "episode": (episode.checks_done, episode.usable_checks,
                    episode.verdict().outcome, episode.verdict().name, episode.verdict().score),
        "window": (lambda w: None if w is None else (
            w.track_id, w.name, w.last_at, w.confirmed_score, w.look_seconds, len(w.hits),
        ))(getattr(p, "face_window", None)),
        "last_check": p._last_face_check_at,
        "budget": (getattr(p, "_face_budget_since", None), getattr(p, "_face_budget_base", None)),
    }


def _shadow_pipeline(monkeypatch, mode):
    answers = [check(live_row(i)) for i in range(4)]
    p = unlock_pipeline(monkeypatch, answers, **{"face_unlock.sharpest_frame_mode": mode})
    shadow = _ShadowStub(check(live_row(9), score=0.9))
    p.detector = _DetectorWithShadow(answers, shadow)
    return p, shadow


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_main_path_decisions_are_identical_with_the_shadow_on(monkeypatch, mode, caplog):
    off, _ = _shadow_pipeline(monkeypatch, "off")
    with caplog.at_level(logging.INFO):
        _drive(off)
    on, shadow = _shadow_pipeline(monkeypatch, mode)
    with caplog.at_level(logging.INFO):
        _drive(on)
    assert _state(on) == _state(off)
    assert off.opened == [("alice", 1)]
    # The shadow really ran, on its own detector, and only logged.
    assert on.detector.copies == 1 and len(shadow.calls) == 4
    lines = [r.getMessage() for r in caplog.records if "Face shadow:" in r.getMessage()]
    assert len(lines) == 4 and all("best score=0.900" in line for line in lines)
    if mode == "on":
        assert any("not implemented yet" in r.getMessage() for r in caplog.records)


def test_mode_off_never_scores(monkeypatch):
    p, shadow = _shadow_pipeline(monkeypatch, "off")
    monkeypatch.setattr("a12_system.pipeline.sharpness_score", lambda *a: pytest.fail("scored while off"))
    _drive(p)
    assert p._sharp_worker is None and p._sharp_tracker.best is None
    assert shadow.calls == [] and p.detector.copies == 0


def test_no_scoring_outside_the_pir_window(monkeypatch):
    p, _ = _shadow_pipeline(monkeypatch, "shadow")
    p._note_sharp_frame(_frames(1)[0], p.clock["t"])
    assert p._sharp_tracker.best is not None
    p.shared_state["external_yolo_until"] = 0.0
    p._note_sharp_frame(_frames(1)[0], p.clock["t"])
    assert p._sharp_tracker.best is None, "a closed window must release the frame"


def test_newest_frame_best_logs_without_a_shadow_check(monkeypatch, caplog):
    p, shadow = _shadow_pipeline(monkeypatch, "shadow")
    frames = _frames(2)[::-1]                # blurred first, sharp newest
    for frame in frames:
        p._note_sharp_frame(frame, p.clock["t"])
    with caplog.at_level(logging.INFO):
        p._face_check(frames[-1])
    lines = [r.getMessage() for r in caplog.records if "Face shadow:" in r.getMessage()]
    assert len(lines) == 1 and "best=newest n_candidates=2" in lines[0]
    assert shadow.calls == [] and p._sharp_worker is None


def test_a_busy_shadow_does_not_delay_the_check(monkeypatch):
    p, _ = _shadow_pipeline(monkeypatch, "shadow")
    ident = _BlockingIdentifier(check(live_row(9)))
    p.detector.shadow = ident
    frames = _frames(4)
    for frame in frames[:2]:
        p._note_sharp_frame(frame, p.clock["t"])
    p._face_check(frames[1])
    assert ident.started.wait(2)
    p.clock["t"] += 0.5
    for frame in frames[2:]:
        p._note_sharp_frame(frame, p.clock["t"])
    start = time.perf_counter()
    p._face_check(frames[3])
    assert time.perf_counter() - start < 0.05
    assert p._sharp_worker.dropped == 1
    ident.release.set()
    _wait_idle(p._sharp_worker)


# --- the report ----------------------------------------------------------

def test_report_parses_and_counts():
    lines = [
        "2026-11-28 10:00:00 - INFO - [c:x] Face shadow: newest score=0.550 outcome=resident lead=alice "
        "sharp=40.0 | best score=0.640 outcome=resident lead=alice sharp=90.0 age_ms=300 "
        "n_candidates=4 src=face took_ms=45 dropped=0",
        "2026-11-28 10:00:01 - INFO - [c:x] Face shadow: newest score=0.700 outcome=resident lead=alice "
        "sharp=80.0 | best score=0.580 outcome=resident lead=alice sharp=95.0 age_ms=200 "
        "n_candidates=3 src=face took_ms=40 dropped=0",
        "2026-11-28 10:00:02 - INFO - [c:x] Face shadow: newest score=- outcome=no_face lead=- "
        "sharp=10.0 | best=newest n_candidates=5",
        "unrelated line",
    ]
    rows = [r for r in map(parse_line, lines) if r is not None]
    s = summarise(rows, 0.60)
    assert s["lines"] == 3 and s["best_was_newest"] == 1 and s["compared"] == 2
    assert s["best_outscored_newest"] == 1
    assert s["delta_mean"] == pytest.approx((0.09 - 0.12) / 2)
    assert s["best_passes_newest_not"] == 1 and s["newest_passes_best_not"] == 1
    assert "Face shadow lines" in render(s)


def test_shadow_line_round_trips_through_the_report():
    newest = {"outcome": "stranger", "lead": "-", "score": 0.31, "sharp": 20.0}
    best = {"outcome": "resident", "lead": "alice", "score": 0.66, "sharp": 70.0}
    row = parse_line("x " + shadow_line(newest, best, age_ms=100, n_candidates=2))
    assert row["newest"]["score"] == "0.310" and row["best"]["lead"] == "alice"
    assert row["extra"] == {"age_ms": "100", "n_candidates": "2"}


def test_worker_releases_its_models_when_idle():
    built = []
    worker = ShadowWorker(
        lambda: built.append(1) or _ShadowStub(check(live_row(0))),
        lambda frame, box, margin: np.zeros((40, 40, 3), np.uint8),
        idle_release_seconds=0.05,
    )
    assert worker.submit(_job()) is True
    _wait_idle(worker)
    time.sleep(0.2)
    assert worker._identifier is None
    assert worker.submit(_job()) is True
    _wait_idle(worker)
    assert len(built) == 2
