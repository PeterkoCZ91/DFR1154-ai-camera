"""Camera /health: one alert per degraded episode, and a lighter fast poll.

Every hourly poll of a camera that stayed degraded used to send the same
"ESP32 Health Warning" again, for as long as the issue lasted. Now the
operator hears about the transition, about a new issue joining, and about
the recovery — every degraded poll is still logged.

The ~10 s light/uptime poll read the ~190-key /status for two values. Firmware
that reports ambient_light_lux in /health lets it read /health instead; older
firmware without the key keeps using /status.
"""

import logging
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from a12_system.messages import CZECH, translate_outgoing
from a12_system.status_monitor import StatusMonitor

CAMERA = "http://192.0.2.10"


class _Response:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status
        self.text = str(data)

    def json(self):
        return self._data


class _Session:
    """Answers GETs from a {path: json} map and records what was asked."""

    def __init__(self, replies):
        self.replies = replies
        self.urls = []

    def get(self, url, timeout=None):
        self.urls.append(url)
        path = url[len(CAMERA):]
        reply = self.replies[path]
        if isinstance(reply, Exception):
            raise reply
        return _Response(reply)


class _Notifier:
    def __init__(self, result=True):
        self.sent = []
        self.kwargs = []
        self.result = result

    def send_telegram(self, message, **kwargs):
        self.sent.append(message)
        self.kwargs.append(kwargs)
        return self.result


def _monitor(replies, notifier=None):
    m = StatusMonitor.__new__(StatusMonitor)
    m.runtime_config = SimpleNamespace(get=lambda key, default=None: default)
    m.http_session = _Session(replies)
    m.notifier = notifier or _Notifier()
    m.mqtt_client = SimpleNamespace(publish=lambda *a, **k: None)
    m.db = SimpleNamespace(log_event=lambda *a, **k: None)
    m._camera_url = lambda force=False: CAMERA
    m.current_rssi = 0
    m.current_lux = -1.0
    m.current_profile = "DAY"
    m._pending_profile = None
    m._last_total_restarts = None
    m._health_alert_issues = None
    m._health_has_lux = False
    return m


def _health(status="ok", issues="", **extra):
    data = {"ok": True, "overall_health": status, "issues": issues,
            "uptime_seconds": 7200, "wifi_rssi": -60}
    data.update(extra)
    return data


def _poll_health(m, data):
    m.http_session.replies["/health"] = data
    m._check_health()


# --- health alerting -------------------------------------------------------


def test_first_degraded_poll_alerts():
    m = _monitor({})
    _poll_health(m, _health("degraded", "weak_wifi"))
    assert m.notifier.sent == ["ESP32 Health Warning: weak_wifi"]


def test_ongoing_same_issues_do_not_repeat(caplog):
    m = _monitor({})
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            _poll_health(m, _health("degraded", "weak_wifi,low_heap"))
    assert len(m.notifier.sent) == 1
    # ... but every degraded poll is still logged.
    warnings = [r for r in caplog.records if "ESP32 Health Warning" in r.getMessage()]
    assert len(warnings) == 3


def test_issue_order_and_spacing_do_not_count_as_new():
    m = _monitor({})
    _poll_health(m, _health("degraded", "weak_wifi,low_heap"))
    _poll_health(m, _health("degraded", " low_heap , weak_wifi"))
    assert len(m.notifier.sent) == 1


def test_a_new_issue_alerts_again():
    m = _monitor({})
    _poll_health(m, _health("degraded", "weak_wifi"))
    _poll_health(m, _health("degraded", "weak_wifi,capture_errors"))
    assert m.notifier.sent == [
        "ESP32 Health Warning: weak_wifi",
        "ESP32 Health Warning: capture_errors, weak_wifi",
    ]


def test_an_issue_clearing_while_others_remain_is_quiet():
    m = _monitor({})
    _poll_health(m, _health("degraded", "weak_wifi,low_heap"))
    _poll_health(m, _health("degraded", "weak_wifi"))
    assert len(m.notifier.sent) == 1


def test_recovery_is_announced_once():
    m = _monitor({})
    _poll_health(m, _health("degraded", "weak_wifi"))
    _poll_health(m, _health("ok"))
    _poll_health(m, _health("ok"))
    assert m.notifier.sent == [
        "ESP32 Health Warning: weak_wifi",
        "ESP32 health is back to ok (was: weak_wifi).",
    ]


def test_ok_without_a_prior_alert_is_silent():
    m = _monitor({})
    _poll_health(m, _health("ok"))
    assert m.notifier.sent == []


def test_degraded_again_after_recovery_alerts_again():
    m = _monitor({})
    _poll_health(m, _health("degraded", "weak_wifi"))
    _poll_health(m, _health("ok"))
    _poll_health(m, _health("degraded", "weak_wifi"))
    assert len(m.notifier.sent) == 3


def test_a_send_that_did_not_leave_is_retried_next_poll():
    notifier = _Notifier(result=False)
    m = _monitor({}, notifier)
    _poll_health(m, _health("degraded", "weak_wifi"))
    notifier.result = True
    _poll_health(m, _health("degraded", "weak_wifi"))
    assert len(notifier.sent) == 2
    _poll_health(m, _health("degraded", "weak_wifi"))
    assert len(notifier.sent) == 2


def test_transition_alert_skips_the_global_cooldown():
    """One message per episode: a clip sent a minute earlier must not eat it."""
    m = _monitor({})
    _poll_health(m, _health("degraded", "weak_wifi"))
    assert m.notifier.kwargs[0].get("bypass_cooldown") is True


def test_missing_issues_reads_as_unknown():
    m = _monitor({})
    _poll_health(m, {"overall_health": "degraded"})
    assert m.notifier.sent == ["ESP32 Health Warning: unknown"]


def test_old_firmware_without_overall_health_changes_nothing():
    m = _monitor({})
    _poll_health(m, _health("degraded", "weak_wifi"))
    _poll_health(m, {"uptime_seconds": 100, "wifi_rssi": -50})
    assert len(m.notifier.sent) == 1
    assert m._health_alert_issues == frozenset({"weak_wifi"})


def test_power_warning_still_fires_alongside():
    m = _monitor({})
    _poll_health(m, _health(
        "degraded", "power", power_health="suspect", uptime_seconds=60,
        total_restarts=5, last_restart_reason_name="BROWNOUT",
    ))
    assert len(m.notifier.sent) == 2
    assert m.notifier.sent[1].startswith("ESP32 Power Warning:")


def test_recovery_message_has_a_czech_translation():
    key = "ESP32 health is back to ok (was: {})."
    sent = key.format("weak_wifi")
    assert translate_outgoing(sent, "cz") == CZECH[key].format("weak_wifi")
    assert translate_outgoing(sent, "cz") != sent


# --- the fast light/uptime poll -------------------------------------------


def test_fast_poll_uses_status_until_health_reports_lux():
    m = _monitor({"/status": {"ambient_light_lux": 12.5, "uptime_seconds": 9000}})
    m._poll_status()
    assert m.http_session.urls == [f"{CAMERA}/status"]
    assert m.current_lux == 12.5


def test_fast_poll_switches_to_health_when_it_carries_lux():
    m = _monitor({})
    _poll_health(m, _health(ambient_light_lux=40.0))
    m.http_session.urls.clear()
    m.http_session.replies["/health"] = _health(ambient_light_lux=33.0)
    m._poll_status()
    assert m.http_session.urls == [f"{CAMERA}/health"]
    assert m.current_lux == 33.0


def test_fast_poll_never_alerts_on_degraded_health():
    m = _monitor({})
    _poll_health(m, _health(ambient_light_lux=40.0))
    m.http_session.replies["/health"] = _health("degraded", "weak_wifi", ambient_light_lux=3.0)
    for _ in range(5):
        m._poll_status()
    assert m.notifier.sent == []
    assert m._health_alert_issues is None


def test_old_firmware_health_without_lux_keeps_status():
    m = _monitor({"/status": {"ambient_light_lux": 5.0, "uptime_seconds": 9000}})
    _poll_health(m, _health())
    m.http_session.urls.clear()
    m._poll_status()
    assert m.http_session.urls == [f"{CAMERA}/status"]


def test_fast_poll_falls_back_when_health_loses_lux():
    m = _monitor({"/status": {"ambient_light_lux": 5.0, "uptime_seconds": 9000}})
    _poll_health(m, _health(ambient_light_lux=40.0))
    m.http_session.replies["/health"] = _health()  # firmware rolled back
    m._poll_status()
    m.http_session.urls.clear()
    m._poll_status()
    assert m.http_session.urls == [f"{CAMERA}/status"]


def test_reboot_detected_from_health_uptime():
    m = _monitor({})
    _poll_health(m, _health(ambient_light_lux=40.0))
    m.current_profile = "NIGHT"
    m._pending_profile = "DAY"
    m.http_session.replies["/health"] = _health(ambient_light_lux=40.0, uptime_seconds=42)
    m._poll_status()
    assert m.current_profile == "UNKNOWN"
    assert m._pending_profile is None


def test_reboot_detected_from_status_uptime():
    m = _monitor({"/status": {"ambient_light_lux": 5.0, "uptime_seconds": 30}})
    m._poll_status()
    assert m.current_profile == "UNKNOWN"


def test_failed_fast_poll_keeps_last_lux():
    m = _monitor({"/status": OSError("timeout")})
    m.current_lux = 7.0
    m._poll_status()
    assert m.current_lux == 7.0
