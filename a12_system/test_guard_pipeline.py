"""Guard mode wiring in the pipeline: unknown person -> warning + Telegram."""

import threading
from unittest.mock import Mock

import pytest

from a12_system.guard_mode import GuardMode
from a12_system.face_result import FaceOutcome, FaceResult
from a12_system.test_face_episode import _frame
from a12_system.test_suppress_after_unlock import OPENED_AT, make

NO_FACE = FaceResult(FaceOutcome.NO_FACE)


class _Guard:
    def __init__(self, armed=True, result="played", boom=False):
        self.armed = armed
        self.result = result
        self.boom = boom
        self.calls = 0

    def play_warning(self):
        self.calls += 1
        if self.boom:
            raise RuntimeError("speaker down")
        return self.result


def wire(p, guard):
    p.guard = guard
    done = threading.Event()
    p.notifier = Mock()
    p.notifier.send_telegram.side_effect = lambda *a, **k: done.set() or True
    return done


@pytest.fixture(autouse=True)
def _no_disk(monkeypatch):
    monkeypatch.setattr("a12_system.pipeline.cv2.imwrite", lambda *a, **k: True)
    monkeypatch.setattr("a12_system.pipeline.os.makedirs", lambda *a, **k: None)


def run(p):
    p._handle_person_detections(_frame(), [("person", .95)], "external_trigger_window", "pir", 1, {})


def test_guard_off_does_nothing(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = _Guard(armed=False)
    wire(p, g)
    run(p)
    assert g.calls == 0
    p.notifier.send_telegram.assert_not_called()


def test_guard_on_unknown_person_plays_and_notifies(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = _Guard()
    done = wire(p, g)
    run(p)
    assert done.wait(5)
    assert g.calls == 1
    args, kw = p.notifier.send_telegram.call_args
    assert args[0] == "Guard mode: stranger at the door. Warning played."
    assert kw["media_path"].endswith(".jpg") and kw["critical"] and kw["bypass_cooldown"]


def test_guard_on_resident_whitelisted_is_skipped(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    # The real episode needs several frames to call a resident; hand it a verdict.
    p._face_check = Mock(return_value=(FaceResult(FaceOutcome.RESIDENT, name="Karel"), None))
    p._maybe_unlock_for_face = Mock()
    p.runtime_config["face_recognition.whitelisted_names"] = ["Karel"]
    g = _Guard()
    wire(p, g)
    run(p)
    assert g.calls == 0
    p.notifier.send_telegram.assert_not_called()


def test_speaker_failure_still_sends_telegram(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = _Guard(boom=True)
    done = wire(p, g)
    p._guard_react("x.jpg")
    assert done.wait(5)
    assert "could not be played" in p.notifier.send_telegram.call_args.args[0]


def test_suppressed_after_unlock_does_not_play(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 60)
    g = _Guard()
    wire(p, g)
    run(p)
    assert g.calls == 0
    p.notifier.send_telegram.assert_not_called()


def join_guard_threads():
    for t in list(threading.enumerate()):
        if t.name == "guard-react":
            t.join(5)


def test_low_score_after_unlock_does_not_play(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 60)
    p._score_event = Mock(return_value=0)
    p.runtime_config["event_scoring.notify_threshold"] = 50
    g = _Guard()
    wire(p, g)
    run(p)
    join_guard_threads()
    assert g.calls == 0
    p.notifier.send_telegram.assert_not_called()


def test_should_notify_false_does_not_fire_guard(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    p._score_event = Mock(return_value=0)
    p.runtime_config["event_scoring.notify_threshold"] = 50
    g = _Guard()
    wire(p, g)
    run(p)
    join_guard_threads()
    assert g.calls == 0


def groq_job(p, decision):
    p.groq_vision = Mock()
    p.groq_vision.identify.return_value = ("alice", 0.7, decision)
    p._known_person_until = 0.0
    p._groq_unlock_allowed = Mock(return_value=(False, "test"))
    p._trigger_nuki_unlock = Mock()
    p._run_groq_job(None, "person", "t", "f", True, 1, guard_media="x.jpg")
    join_guard_threads()


def test_groq_cooldown_decision_does_not_fire(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = _Guard()
    wire(p, g)
    groq_job(p, "cooldown")
    assert g.calls == 0


def test_groq_confirm_fires(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = _Guard()
    wire(p, g)
    groq_job(p, "confirm")
    assert g.calls == 1


def test_groq_auto_does_not_fire(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = _Guard()
    wire(p, g)
    groq_job(p, "auto")
    assert g.calls == 0


def test_groq_exception_fallback_fires_guard(monkeypatch):
    import queue

    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = _Guard()
    wire(p, g)
    p.running = True
    p._groq_queue = queue.Queue()
    p._groq_queue.put((None, "person", "t", "f", True, 1, "x.jpg"))

    def boom(*a, **k):
        p.running = False
        raise RuntimeError("groq down")

    p._run_groq_job = boom
    p._groq_worker()
    join_guard_threads()
    assert g.calls == 1


def test_guard_telegram_throttled_to_one_per_60s(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr("a12_system.pipeline.time.monotonic", lambda: clock["t"])
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    wire(p, _Guard())
    p._guard_react("a.jpg")
    join_guard_threads()
    clock["t"] += 30
    p._guard_react("b.jpg")
    join_guard_threads()
    assert p.notifier.send_telegram.call_count == 1
    clock["t"] += 31
    p._guard_react("c.jpg")
    join_guard_threads()
    assert p.notifier.send_telegram.call_count == 2


def test_throttled_notice_still_attempts_play(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr("a12_system.pipeline.time.monotonic", lambda: clock["t"])
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = _Guard()
    wire(p, g)
    p._guard_react("a.jpg")
    join_guard_threads()
    clock["t"] += 5
    p._guard_react("b.jpg")
    join_guard_threads()
    assert g.calls == 2
    assert p.notifier.send_telegram.call_count == 1


# --- phase 2: automatic disarm ---------------------------------------------



def real_guard(tmp_path, armed=True):
    g = GuardMode(str(tmp_path / "g.json"), "", "", "", "")
    if armed:
        g.set_armed(True, "test")
    return g


def join_disarm_threads():
    for t in list(threading.enumerate()):
        if t.name in ("guard-disarm", "guard-presence"):
            t.join(5)


def sent_texts(p):
    return [c.args[0] for c in p.notifier.send_telegram.call_args_list]


def test_resident_face_keeps_guard_armed(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    p._face_check = Mock(return_value=(FaceResult(FaceOutcome.RESIDENT, name="Karel"), None))
    p._maybe_unlock_for_face = Mock()
    p.runtime_config["face_recognition.whitelisted_names"] = ["Karel"]
    g = real_guard(tmp_path)
    wire(p, g)
    run(p)
    join_disarm_threads()
    assert g.armed
    assert sent_texts(p) == []


def test_external_lock_opening_disarms(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    p._own_unlock_commands_lock = threading.Lock()
    p._own_unlock_commands = []
    p.db = Mock()
    g = real_guard(tmp_path)
    wire(p, g)
    p._announce_lock_opening("Karel", "unlock", OPENED_AT + 500, True)
    join_disarm_threads()
    assert not g.armed
    assert "Guard mode off: door unlocked" in sent_texts(p)


def test_phone_arrives_disarms(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    p.presence_gate = Mock()
    g = real_guard(tmp_path)
    wire(p, g)
    p.presence_gate.allows.return_value = (False, "away")
    p._guard_poll_presence(100.0)
    join_disarm_threads()
    assert g.armed
    p.presence_gate.allows.return_value = (True, "home")
    p._guard_poll_presence(131.0)
    join_disarm_threads()
    assert not g.armed
    assert sent_texts(p) == ["Guard mode off: phone at home"]


def test_phone_already_home_at_arm_time_does_not_disarm(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    p.presence_gate = Mock()
    p.presence_gate.allows.return_value = (True, "home")
    g = real_guard(tmp_path)
    wire(p, g)
    p._guard_poll_presence(100.0)
    p._guard_poll_presence(131.0)
    join_disarm_threads()
    assert g.armed
    p.notifier.send_telegram.assert_not_called()


def test_phone_check_throttled_and_skipped_when_off(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    p.presence_gate = Mock()
    p.presence_gate.allows.return_value = (False, "away")
    g = real_guard(tmp_path)
    wire(p, g)
    p._guard_poll_presence(100.0)
    join_disarm_threads()
    p._guard_poll_presence(110.0)
    join_disarm_threads()
    assert p.presence_gate.allows.call_count == 1
    p._guard_poll_presence(131.0)
    join_disarm_threads()
    assert p.presence_gate.allows.call_count == 2
    g.set_armed(False, "t")
    p._guard_poll_presence(500.0)
    join_disarm_threads()
    assert p.presence_gate.allows.call_count == 2
    p.presence_gate = None
    g.set_armed(True, "t")
    p._guard_poll_presence(900.0)


def test_disarm_when_already_off_sends_nothing(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = real_guard(tmp_path, armed=False)
    wire(p, g)
    p._guard_auto_disarm("door unlocked")
    join_disarm_threads()
    p.notifier.send_telegram.assert_not_called()


def test_disarm_failure_in_telegram_does_not_raise(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = real_guard(tmp_path)
    wire(p, g)
    p.notifier.send_telegram.side_effect = RuntimeError("telegram down")
    p._guard_auto_disarm("door unlocked")
    join_disarm_threads()
    assert not g.armed


def test_manual_st_rearm_after_auto_disarm_works(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = real_guard(tmp_path)
    wire(p, g)
    p._guard_auto_disarm("door unlocked")
    join_disarm_threads()
    assert not g.armed
    assert g.toggle() is True
    p.notifier.send_telegram.reset_mock()
    done = threading.Event()
    p.notifier.send_telegram.side_effect = lambda *a, **k: done.set() or True
    p._guard_react("x.jpg")
    assert done.wait(5)
    assert p.notifier.send_telegram.call_args.args[0].startswith("Guard mode: stranger")


def test_resident_outside_whitelist_does_not_fire_or_disarm(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    p._face_check = Mock(return_value=(FaceResult(FaceOutcome.RESIDENT, name="Karel"), None))
    p._maybe_unlock_for_face = Mock()
    p.runtime_config["face_recognition.whitelisted_names"] = []
    g = _Guard()
    g.disarm = lambda reason: setattr(g, "armed", False) or True
    wire(p, g)
    run(p)
    join_guard_threads()
    join_disarm_threads()
    assert g.calls == 0
    assert g.armed
    assert sent_texts(p) == []


def test_unknown_reason_gets_generic_text(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    wire(p, real_guard(tmp_path))
    p._guard_auto_disarm("whatever")
    join_disarm_threads()
    assert sent_texts(p) == ["Guard mode off"]


def test_react_skipped_when_disarmed_meanwhile(monkeypatch):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    g = _Guard()
    wire(p, g)
    # armed at the call, off by the time the thread runs
    class Flip(_Guard):
        n = 0
        @property
        def armed(self):
            Flip.n += 1
            return Flip.n == 1
        @armed.setter
        def armed(self, v):
            pass
    f = Flip()
    p.guard = f
    p._guard_react("x.jpg")
    join_guard_threads()
    assert f.calls == 0
    p.notifier.send_telegram.assert_not_called()


def test_guard_volume_zero_is_kept():
    from a12_system.pipeline import DetectionPipeline as D
    assert D._guard_volume(0) == 0
    assert D._guard_volume("abc") == 80
    assert D._guard_volume(None) == 80


def test_status_shows_guard_line(tmp_path):
    from a12_system.test_telegram_bot import FakeMessage, _make_service
    from unittest.mock import MagicMock
    pipeline = MagicMock()
    pipeline.running = True
    pipeline.shared_state = {}
    pipeline.detector.known_face_names = []
    pipeline.db.get_recent_events.return_value = []
    pipeline.guard = real_guard(tmp_path)
    service, bot, _ = _make_service(pipeline=pipeline)
    service.handle_status(FakeMessage(text="/stav"))
    on_text = bot.sent_messages[0]["text"]
    assert "🛡️" in on_text
    pipeline.guard.set_armed(False, "t")
    service.handle_status(FakeMessage(text="/stav"))
    off_text = bot.sent_messages[1]["text"]
    assert "🛡️" in off_text
    assert on_text != off_text  # the line reflects the state


def test_restart_announces_only_when_armed(tmp_path):
    from a12_system.__main__ import _announce_guard_after_restart
    n = Mock()
    pl = Mock()
    pl.guard = real_guard(tmp_path, armed=False)
    _announce_guard_after_restart(pl, n)
    n.send_telegram.assert_not_called()
    pl.guard.set_armed(True, "t")
    _announce_guard_after_restart(pl, n)
    assert n.send_telegram.call_count == 1
    assert n.send_telegram.call_args.args[0] == "Guard mode is still on after the restart."


def _check(name="Karel", resident=True):
    from types import SimpleNamespace
    return SimpleNamespace(is_resident=resident, lead_name=name)


def test_armed_guard_blocks_face_unlock_and_says_so_once(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    wire(p, _Guard())
    from types import SimpleNamespace
    window = SimpleNamespace(allowed_names=("Karel",))
    p._guard_block_face_unlock(_check(), window, 1000.0)
    p._guard_block_face_unlock(_check(), window, 1010.0)   # throttled
    p._guard_block_face_unlock(_check(), window, 1100.0)
    for t in threading.enumerate():
        if t is not threading.current_thread() and t.daemon:
            t.join(timeout=2)
    assert len(sent_texts(p)) == 2
    assert all("Karel" in t for t in sent_texts(p))


def test_armed_guard_stays_quiet_for_a_non_matching_face(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    wire(p, _Guard())
    from types import SimpleNamespace
    window = SimpleNamespace(allowed_names=("Karel",))
    p._guard_block_face_unlock(_check("Other"), window, 1000.0)
    p._guard_block_face_unlock(_check(resident=False), window, 1100.0)
    assert sent_texts(p) == []


def test_armed_guard_short_circuits_the_unlock_path(monkeypatch, tmp_path):
    p = make(monkeypatch, [NO_FACE], OPENED_AT + 500)
    p.runtime_config["face_unlock.enabled"] = True
    p._face_unlock_window = Mock(return_value=Mock(allowed_names=("Karel",)))
    p._guard_block_face_unlock = Mock()
    wire(p, real_guard(tmp_path))
    p._maybe_unlock_for_face(None, _check())
    p._guard_block_face_unlock.assert_called_once()
    p._face_unlock_window.return_value.record.assert_not_called()
