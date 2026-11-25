"""frame_buffer holds JPEG bytes, not raw frames (memory bound on a 1 GB container)."""

import queue
import time
from collections import deque
from unittest.mock import Mock

import cv2
import numpy as np

from a12_system.pipeline import DetectionPipeline


def _pipeline(maxlen=110):
    p = object.__new__(DetectionPipeline)
    p.clip_frame_size = (640, 480)
    p.clip_fps = 5
    p.clip_pre_seconds = 5
    p.post_buffer_seconds = 15
    p.clip_buffer_interval = 0.2
    p.last_clip_buffer_sample = 0.0
    p.recording_buffer_until = 0.0
    p.stream_fps = 10
    p.frame_buffer = deque(maxlen=maxlen)
    p.notification_queue = queue.Queue(maxsize=10)
    p.shared_state = {}
    p.audio_monitor = None
    p.log_prefix = "[t]"
    p.runtime_config = Mock()
    p.runtime_config.get.side_effect = lambda k, d=None: d
    p._should_buffer_clip_frames = lambda now: True
    p._effective_max_post_seconds = lambda base: base
    return p


def _frame(seed=0):
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 255, (48, 64, 3), dtype=np.uint8)
    return cv2.resize(base, (1280, 960), interpolation=cv2.INTER_LINEAR)


def test_buffer_stores_jpeg_bytes_not_arrays():
    p = _pipeline()
    p._buffer_clip_frame_if_needed(_frame(), 100.0)
    ts, item = p.frame_buffer[0]
    assert isinstance(item, (bytes, bytearray))
    assert item[:2] == b"\xff\xd8"
    assert len(item) < 640 * 480 * 3 // 4


def test_queued_task_pre_frames_are_bytes_and_small():
    p = _pipeline()
    now = time.time()
    for i in range(20):
        p._buffer_clip_frame_if_needed(_frame(i), now - 4 + i * 0.2)
    p._queue_notification("person", "ts", "", "/tmp/x")
    task = p.notification_queue.get_nowait()
    assert task["pre_frames"]
    assert all(isinstance(f, (bytes, bytearray)) for f in task["pre_frames"])
    assert sum(len(f) for f in task["pre_frames"]) < 5_000_000


def test_full_queue_retains_bounded_memory():
    """10 queued tasks x full pre-window must not hold raw 640x480x3 arrays."""
    p = _pipeline()
    now = time.time()
    for i in range(110):
        p._buffer_clip_frame_if_needed(_frame(i % 7), now - 22 + i * 0.2)
    for _ in range(10):
        p._queue_notification("person", "ts", "", "/tmp/x")
    total = 0
    for t in list(p.notification_queue.queue):
        total += sum(len(f) for f in t["pre_frames"])
        assert not any(isinstance(f, np.ndarray) for f in t["pre_frames"])
    assert total < 60_000_000  # raw would be ~10 * 25 * 0.92 MB = 230 MB


def test_lazy_frames_decode_to_bgr_arrays():
    from a12_system.pipeline import JpegFrames

    p = _pipeline()
    p._buffer_clip_frame_if_needed(_frame(1), 1.0)
    p._buffer_clip_frame_if_needed(_frame(2), 2.0)
    frames = JpegFrames([b for _, b in p.frame_buffer])
    assert len(frames) == 2 and bool(frames)
    for f in frames:
        assert f.shape == (480, 640, 3) and f.dtype == np.uint8
    assert frames[-1].shape == (480, 640, 3)
    assert not JpegFrames([])
    # preview sampling keeps working on the lazy sequence
    sampled = DetectionPipeline._sample_preview_frames(p, frames, 1, 1)
    assert len(sampled) == 1
