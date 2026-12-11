"""A PIR that went "unavailable" while on must not stay on for ever: a stuck
sensor keeps the PIR window open and lets face checks run with nobody there."""

import time

from a12_system.ha_monitor import HAMonitor


def monitor():
    m = HAMonitor.__new__(HAMonitor)
    m.sensor_states = {}
    m.sensor_last_active = {}
    m.callback = None
    m.running = True
    m.poll_interval = 0.0
    m.monitored_sensors = ["binary_sensor.pir"]
    m._last_ok_at = time.monotonic()
    m.max_state_age_seconds = 30.0
    return m


def poll_once(m, states):
    """Run one pass of the run() loop body with canned HA answers."""
    calls = {"n": 0}

    def fake_states():
        calls["n"] += 1
        if calls["n"] > 2:
            m.running = False
        return states.pop(0) if states else {}

    m._get_sensor_states = fake_states
    m.run()


def st(state):
    return {"binary_sensor.pir": {"entity_id": "binary_sensor.pir", "state": state, "attributes": {}}}


def test_on_then_unavailable_is_no_longer_active():
    m = monitor()
    poll_once(m, [st("on"), st("on"), st("unavailable")])
    assert m.sensor_states["binary_sensor.pir"] == "unavailable"
    assert m.is_any_sensor_active() is False
    assert m.get_active_sensors() == []


def test_a_sensor_that_is_on_counts_while_ha_answers():
    m = monitor()
    poll_once(m, [st("on"), st("on"), st("on")])
    assert m.is_any_sensor_active() is True
    assert m.get_active_sensors() == ["binary_sensor.pir"]


def test_on_is_dropped_when_ha_stops_answering():
    m = monitor()
    m.sensor_states["binary_sensor.pir"] = "on"
    m._last_ok_at = time.monotonic() - 31.0
    assert m.is_any_sensor_active() is False
    assert m.get_active_sensors() == []


def test_a_lost_sensor_is_not_an_event():
    m = monitor()
    seen = []
    m.callback = lambda **kw: seen.append(kw["new_state"])
    poll_once(m, [st("off"), st("unavailable"), st("on")])
    assert seen == ["on"]


# --- outage alert: trigger sensor or lock unavailable past a threshold ---

from a12_system.ha_monitor import OutageTracker  # noqa: E402


def _recorder(result=True):
    sent = []

    def notify(kind, entity_id, state):
        sent.append((kind, entity_id, state))
        return result if not callable(result) else result()

    return sent, notify


def test_outage_alerts_once_after_threshold_and_once_on_recovery():
    t = OutageTracker(threshold_seconds=1800)
    sent, notify = _recorder()
    e = "binary_sensor.venkovni_senzor"
    t.observe(e, "unavailable", 0.0, notify)
    t.observe(e, "unavailable", 1799.0, notify)
    assert sent == []
    t.observe(e, "unavailable", 1800.0, notify)
    t.observe(e, "unavailable", 2500.0, notify)
    t.observe(e, "unknown", 3000.0, notify)
    assert sent == [("down", e, "unavailable")]
    t.observe(e, "off", 3100.0, notify)
    t.observe(e, "off", 3200.0, notify)
    assert sent == [("down", e, "unavailable"), ("recovered", e, "off")]


def test_brief_blip_does_not_alert():
    t = OutageTracker(threshold_seconds=1800)
    sent, notify = _recorder()
    t.observe("lock.nuki", "unavailable", 0.0, notify)
    t.observe("lock.nuki", "locked", 600.0, notify)
    t.observe("lock.nuki", "unavailable", 700.0, notify)
    t.observe("lock.nuki", "locked", 2600.0, notify)
    assert sent == []


def test_failed_send_is_retried_after_retry_window_not_every_poll():
    t = OutageTracker(threshold_seconds=0, retry_seconds=60)
    calls = []

    def notify(kind, entity_id, state):
        calls.append(kind)
        return False

    t.observe("lock.nuki", "unavailable", 0.0, notify)
    t.observe("lock.nuki", "unavailable", 1.0, notify)
    assert calls == ["down"]
    t.observe("lock.nuki", "unavailable", 61.0, notify)
    assert calls == ["down", "down"]


def test_failed_recovery_send_is_retried_and_no_second_down_alert():
    t = OutageTracker(threshold_seconds=0, retry_seconds=0)
    sent = []
    ok = {"v": True}

    def notify(kind, entity_id, state):
        sent.append(kind)
        return ok["v"] or kind == "down"

    t.observe("lock.nuki", "unavailable", 0.0, notify)
    ok["v"] = False
    t.observe("lock.nuki", "locked", 10.0, notify)
    ok["v"] = True
    t.observe("lock.nuki", "locked", 20.0, notify)
    t.observe("lock.nuki", "locked", 30.0, notify)
    assert sent == ["down", "recovered", "recovered"]


def test_outage_check_uses_entities_from_same_poll_and_skips_failed_poll():
    m = monitor()
    m.outage_entities = ["binary_sensor.pir", "lock.nuki"]
    m._outage = OutageTracker(threshold_seconds=0, retry_seconds=0)
    sent = []
    m.outage_callback = lambda kind, e, s: sent.append((kind, e, s)) or True
    m._watch_states = {"lock.nuki": {"entity_id": "lock.nuki", "state": "unavailable"}}
    m._check_outages()
    assert sent == [("down", "lock.nuki", "unavailable")]
    m._watch_states = None  # HA did not answer: no observation
    m._check_outages()
    assert len(sent) == 1
