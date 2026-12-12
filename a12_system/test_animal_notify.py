import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from a12_system.pipeline import DetectionPipeline


def _run(animal_telegram):
    values = {
        "security.mode": "MONITOR",
        "security.animal_detection": True,
    }
    if animal_telegram is not None:
        values["security.animal_telegram"] = animal_telegram
    p = MagicMock()
    p.runtime_config.get.side_effect = lambda key, default=None: values.get(key, default)
    p.last_save_time = {}
    p.cooldown_seconds = 0
    p.screenshot_folder = "/tmp/a12-test-shots"
    p._media_name.return_value = "dog.jpg"
    with patch("a12_system.pipeline.cv2.imwrite"), patch("a12_system.pipeline.os.makedirs"):
        DetectionPipeline._handle_animal_detections(p, object(), [("dog", 0.4)])
    return p


def test_animal_telegram_defaults_to_on():
    p = _run(None)
    assert p._queue_notification.call_args.kwargs["send_telegram"] is True


def test_animal_telegram_can_be_switched_off_but_event_is_kept():
    p = _run(False)
    assert p._queue_notification.call_args.kwargs["send_telegram"] is False
    p.db.log_event.assert_any_call("detection", "dog", 0.4)
    p.mqtt_client.publish.assert_called_once()
