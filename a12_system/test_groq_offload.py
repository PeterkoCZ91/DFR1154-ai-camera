"""The frame callback must not wait on Groq HTTPS lookups."""

import logging
import queue
import threading
import time
from unittest.mock import Mock

import pytest
import requests

from a12_system.groq_vision import GroqVision
from a12_system.test_face_episode import _StubDetector, _frame, _pipeline


@pytest.fixture(autouse=True)
def _no_disk(monkeypatch):
    monkeypatch.setattr("a12_system.pipeline.cv2.imwrite", lambda *a, **k: True)
    monkeypatch.setattr("a12_system.pipeline.os.makedirs", lambda *a, **k: None)


class SlowGroq:
    def __init__(self, delay, result=("alice", 0.7, "confirm")):
        self.delay, self.result, self.calls = delay, result, 0

    def identify(self, frame):
        self.calls += 1
        time.sleep(self.delay)
        return self.result


def make(groq, maxsize=4):
    p = _pipeline(_StubDetector([]))
    p.person_track_ids = {"pir": "pir_1", "camera": None}
    p.runtime_config = {
        "face_recognition": {"enabled": False},
        "require_sensor_for_recording": False,
        "detection_cooldown_seconds": 0,
        "event_scoring.notify_threshold": 0,
    }
    p.groq_vision = groq
    p.running = True
    p._groq_queue = queue.Queue(maxsize=maxsize)
    p.last_save_time = {}
    p._last_face_unlock_at = 0.0
    p._score_event = Mock(return_value=100)
    p._log_decision_audit = Mock(return_value=1)
    p._queue_notification = Mock()
    p.db = Mock()
    p.stats = Mock()
    p.mqtt_client = Mock()
    p.screenshot_folder = "shots"
    p.camera_id = "cam"
    return p


def detect(p):
    p._handle_person_detections(_frame(), [("person", .95)], "external_trigger_window", "pir", 1, {})


def start_worker(p):
    t = threading.Thread(target=p._groq_worker, daemon=True)
    t.start()
    return t


def test_callback_returns_fast_while_groq_is_slow():
    p = make(SlowGroq(1.5))
    start_worker(p)
    t0 = time.monotonic()
    detect(p)
    assert time.monotonic() - t0 < 0.5
    p.running = False


def test_named_notification_arrives_after_lookup():
    p = make(SlowGroq(0.2))
    start_worker(p)
    detect(p)
    deadline = time.time() + 3
    while not p._queue_notification.called and time.time() < deadline:
        time.sleep(0.02)
    args = p._queue_notification.call_args
    assert args.args[2] == "alice?"
    p.running = False


def test_auto_match_skips_telegram():
    p = make(SlowGroq(0.0, ("alice", 0.95, "auto")))
    p._groq_unlock_allowed = Mock(return_value=(False, "x"))
    start_worker(p)
    detect(p)
    time.sleep(0.3)
    p._queue_notification.assert_not_called()
    p.running = False


def test_order_is_preserved():
    p = make(SlowGroq(0.05))
    p._run_groq_job = Mock(side_effect=lambda *a: order.append(a[2]))
    order = []
    start_worker(p)
    for i in range(3):
        p._submit_groq_job(None, "person", f"t{i}", "f", True, 1)
    time.sleep(0.5)
    assert order == ["t0", "t1", "t2"]
    p.running = False


def test_full_queue_notifies_unnamed_without_blocking():
    p = make(SlowGroq(0.0), maxsize=1)  # no worker running
    p._submit_groq_job(None, "person", "t0", "f", True, 1)
    t0 = time.monotonic()
    p._submit_groq_job(None, "person", "t1", "f", True, 1)
    assert time.monotonic() - t0 < 0.2
    args = p._queue_notification.call_args
    assert args.args[1] == "t1" and args.args[2] == ""


def test_slow_real_http_does_not_block_callback(monkeypatch, tmp_path):
    def slow_post(*a, **k):
        time.sleep(1.5)
        raise requests.Timeout("slow")

    monkeypatch.setattr("a12_system.groq_vision.requests.post", slow_post)
    g = GroqVision("k", str(tmp_path))
    g._ref_cache = {"a": ["x"], "b": ["y"], "c": ["z"]}
    p = make(g)
    start_worker(p)
    t0 = time.monotonic()
    detect(p)
    assert time.monotonic() - t0 < 0.5
    p.running = False


def test_motion_counter_resets_when_motion_stops():
    # process_frame is too entangled to drive here; assert the reset is in the
    # motion-OFF branch (structural check).
    import inspect

    from a12_system.pipeline import DetectionPipeline

    src = inspect.getsource(DetectionPipeline.process_frame)
    off = src.split('self.mqtt_client.publish("motion", "OFF")')[1].split("# Decide whether")[0]
    assert "self.motion_frame_counter = 0" in off


def test_audio_callback_exception_is_logged(caplog):
    from a12_system.audio_monitor import AudioMonitor
    m = AudioMonitor.__new__(AudioMonitor)
    m.last_trigger_time = 0
    m.cooldown = 0
    m.background_db = 0
    m.callback = Mock(side_effect=RuntimeError("boom"))
    with caplog.at_level(logging.ERROR):
        m._trigger(50.0, "spike", 40.0)
    assert "boom" in caplog.text
