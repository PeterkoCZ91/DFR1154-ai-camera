#!/usr/bin/env python3
"""Smoke test for A12_System_v2 config loading."""

import os
import sys

# Add parent to path so we can import the package
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from A12_System_v2.config import load_config, DEFAULT_CONFIG
except ModuleNotFoundError:
    from a12_system.config import load_config, DEFAULT_CONFIG


def test_defaults():
    """Verify DEFAULT_CONFIG has all expected keys."""
    required_top = [
        "camera_id", "camera_name", "camera_url", "yolo", "motion", "telegram", "mqtt", "audio",
        "security", "camera_profiles", "logging", "face_recognition",
        "gif", "clip_pre_seconds", "clip_post_seconds", "ir_control",
        "camera_init_settings", "camera_exposure_reset_settings",
        "external_trigger_yolo_window_seconds",
        "external_trigger_yolo_interval_seconds", "media_retention_days",
        "media_cleanup_interval_seconds", "notification_queue_maxsize", "adaptive_clip", "event_scoring",
    ]
    for key in required_top:
        assert key in DEFAULT_CONFIG, f"Missing key: {key}"
    print(f"[OK] DEFAULT_CONFIG has all {len(required_top)} required top-level keys")


def test_clip_defaults():
    """Verify media clip defaults are long enough for stair movement."""
    assert DEFAULT_CONFIG["clip_pre_seconds"] == 5
    assert DEFAULT_CONFIG["clip_post_seconds"] == 15
    assert DEFAULT_CONFIG["audio"]["buffer_seconds"] >= 20
    print("[OK] Clip defaults: 5s pre + 15s post")


def test_external_trigger_defaults():
    """Verify PIR/HA trigger opens a short repeated YOLO window."""
    assert DEFAULT_CONFIG["external_trigger_yolo_window_seconds"] == 15.0
    assert DEFAULT_CONFIG["external_trigger_yolo_interval_seconds"] == 2.0
    assert DEFAULT_CONFIG["yolo"]["pir_notify_confidence_threshold"] == 0.45
    assert DEFAULT_CONFIG["yolo"]["pir_person_confirmations"] == 1
    print("[OK] External trigger defaults: 15s window, 2s interval, PIR fast path")


def test_event_scoring_defaults():
    """Verify event scoring keeps PIR fast and camera-only conservative."""
    scoring = DEFAULT_CONFIG["event_scoring"]
    assert scoring["enabled"] is True
    assert scoring["notify_threshold"] == 70
    assert scoring["local_record_threshold"] == 45
    assert scoring["sensor_active_score"] + scoring["yolo_person_score"] >= scoring["notify_threshold"]
    print("[OK] Event scoring defaults: PIR-assisted notify, weak events local-only")


def test_adaptive_clip_defaults():
    """Verify clips can extend while activity continues."""
    adaptive = DEFAULT_CONFIG["adaptive_clip"]
    assert adaptive["enabled"] is True
    assert adaptive["idle_seconds"] == 10
    assert adaptive["max_post_seconds"] == 60
    assert adaptive["max_post_seconds"] >= DEFAULT_CONFIG["clip_post_seconds"]
    print("[OK] Adaptive clip defaults: idle=10s, max_post=60s")


def test_media_cleanup_defaults():
    """Verify media retention keeps disk usage bounded."""
    assert DEFAULT_CONFIG["media_retention_days"] == 2
    assert DEFAULT_CONFIG["media_cleanup_interval_seconds"] == 3600
    assert DEFAULT_CONFIG["decision_audit_retention_days"] == 30
    assert DEFAULT_CONFIG["notification_queue_maxsize"] == 10
    print("[OK] Media cleanup defaults: 2d retention, hourly check")


def test_yolo_defaults():
    """Verify YOLO defaults point to v11, not v4."""
    assert DEFAULT_CONFIG["yolo"]["weights"] == "yolo11n.onnx", "YOLO should default to v11"
    assert DEFAULT_CONFIG["yolo"]["backend"] == "local"
    assert DEFAULT_CONFIG["yolo"]["scorer_url"] == ""
    assert DEFAULT_CONFIG["yolo"]["classes"] == ["person", "dog"]
    assert DEFAULT_CONFIG["yolo"]["confidence_threshold"] == 0.55
    assert DEFAULT_CONFIG["yolo"]["notify_confidence_threshold"] == 0.55
    assert DEFAULT_CONFIG["yolo"]["remote_timeout_seconds"] == 4.0
    assert DEFAULT_CONFIG["yolo"]["person_confirmations"] == 2
    assert DEFAULT_CONFIG["yolo"]["pir_notify_confidence_threshold"] == 0.45
    assert DEFAULT_CONFIG["yolo"]["pir_person_confirmations"] == 1
    print("[OK] YOLO defaults: camera confirmations=2, PIR confirmations=1")


def test_yolo_http_backend_env_override():
    """Verify remote scorer backend is opt-in through env vars."""
    import tempfile

    env = {
        "YOLO_BACKEND": "http",
        "YOLO_SCORER_URL": "http://scorer.example:8766/score",
    }
    old = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        with tempfile.TemporaryDirectory() as tmpdir:
            config = load_config(tmpdir)
        assert config["yolo"]["backend"] == "http"
        assert config["yolo"]["scorer_url"] == "http://scorer.example:8766/score"
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    print("[OK] YOLO_BACKEND/YOLO_SCORER_URL env overrides work")


def test_face_unlock_env_overrides(tmp_path):
    env = {
        "FACE_UNLOCK_ENABLED": "true",
        "FACE_UNLOCK_NAMES": "alice,bob",
        "FACE_UNLOCK_MIN_SCORE": "0.45",
        "FACE_UNLOCK_CONFIRMATIONS": "3",
        "FACE_UNLOCK_WINDOW_SECONDS": "8.0",
        "FACE_UNLOCK_MIN_FACE_SIZE": "50.0",
        "FACE_UNLOCK_MIN_SHARPNESS": "12.5",
        "FACE_UNLOCK_MIN_VISIBLE_FRACTION": "0.8",
        "FACE_UNLOCK_LIVENESS_MIN_PARALLAX": "0.05",
        "FACE_UNLOCK_PRESENCE_ENTITY": "person.alice",
        "FACE_UNLOCK_PRESENCE_STATES": "home,Doma",
    }
    old = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        config = load_config(str(tmp_path))
        fu = config["face_unlock"]
        assert fu["enabled"] is True
        assert fu["names"] == ["alice", "bob"]
        assert fu["min_score"] == 0.45
        assert fu["confirmations"] == 3
        assert fu["window_seconds"] == 8.0
        assert fu["min_face_size"] == 50.0
        assert fu["min_sharpness"] == 12.5
        assert fu["min_visible_fraction"] == 0.8
        assert fu["liveness_min_parallax"] == 0.05
        assert fu["presence_entity"] == "person.alice"
        assert fu["presence_states"] == ["home", "Doma"]
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value



def test_face_unlock_second_factor_is_off_by_default():
    fu = DEFAULT_CONFIG["face_unlock"]
    assert fu["presence_entity"] == ""
    assert fu["presence_states"] == ["home"]
    assert fu["enabled"] is False and fu["dry_run"] is True


def test_no_duplicate_flat_keys():
    """Verify no backward-compat flat keys pollute the config."""
    forbidden = [
        "motion_threshold", "min_contour_area", "confidence_threshold",
        "nms_threshold", "gif_fps", "gif_duration_seconds", "gif_enabled",
        "yolov4_weights", "yolov4_config", "detection_classes",
        "video_enabled", "video_duration_seconds",
    ]
    for key in forbidden:
        assert key not in DEFAULT_CONFIG, f"Duplicate flat key should be removed: {key}"
    print(f"[OK] No duplicate flat keys ({len(forbidden)} checked)")


def test_security_config():
    """Verify security section has required fields."""
    sec = DEFAULT_CONFIG["security"]
    assert sec["mode"] == "MONITOR"
    assert "sabotage_timeout" in sec
    assert "sensor_fusion_window_seconds" in sec
    print("[OK] Security config has all fields")


def test_camera_profiles():
    """Verify 3 profiles exist with correct structure."""
    profiles = DEFAULT_CONFIG["camera_profiles"]
    assert "DAY" in profiles
    assert "DUSK" in profiles
    assert "NIGHT" in profiles
    assert "thresholds" in profiles
    assert profiles["apply_from_a12"] is False
    assert profiles["DAY"]["brightness"] == 0
    assert profiles["DUSK"]["brightness"] == 3
    print("[OK] Camera profiles: DAY/DUSK/NIGHT with correct values")


def test_camera_exposure_reset_defaults():
    """Verify AEC freeze reset uses a high-exposure recovery profile."""
    reset = DEFAULT_CONFIG["camera_exposure_reset_settings"]
    assert reset["aec"] == 1
    assert reset["aec2"] == 1
    assert reset["ae_level"] == 5
    assert reset["agc"] == 1
    assert reset["gainceiling"] == 6
    assert reset["brightness"] == 3
    print("[OK] Camera exposure reset defaults: high-exposure recovery profile")


def test_pir_yolo_gate_defaults():
    """Verify PIR YOLO gate is present and defaults to False (backward-compat)."""
    pir = DEFAULT_CONFIG["pir_recording"]
    assert "require_yolo_for_telegram" in pir, "Missing pir_recording.require_yolo_for_telegram"
    assert pir["require_yolo_for_telegram"] is False, "Must default to False for backward-compat"
    print("[OK] pir_recording.require_yolo_for_telegram defaults to False")


def test_pir_yolo_gate_env_override():
    """Verify PIR_RECORDING_REQUIRE_YOLO_FOR_TELEGRAM env var is wired up."""
    import tempfile
    old = os.environ.get("PIR_RECORDING_REQUIRE_YOLO_FOR_TELEGRAM")
    try:
        os.environ["PIR_RECORDING_REQUIRE_YOLO_FOR_TELEGRAM"] = "true"
        with tempfile.TemporaryDirectory() as tmpdir:
            config = load_config(tmpdir)
        assert config["pir_recording"]["require_yolo_for_telegram"] is True
    finally:
        if old is None:
            os.environ.pop("PIR_RECORDING_REQUIRE_YOLO_FOR_TELEGRAM", None)
        else:
            os.environ["PIR_RECORDING_REQUIRE_YOLO_FOR_TELEGRAM"] = old
    print("[OK] PIR_RECORDING_REQUIRE_YOLO_FOR_TELEGRAM env override works")


def test_camera_instance_env_overrides():
    """Verify one codebase can run as distinct camera instances."""
    import tempfile

    env = {
        "CAMERA_ID": "yard",
        "CAMERA_NAME": "Yard Camera",
        "CAMERA_LABEL": "Yard",
        "ESP32_IP": "192.168.1.101",
        "MQTT_BASE_TOPIC": "esp32_camera_yard",
        "MQTT_DISCOVERY_NODE": "esp32_camera_yard",
        "ESP32_MQTT_DEVICE": "ESP32-Camera-Yard",
    }
    old = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        with tempfile.TemporaryDirectory() as tmpdir:
            config = load_config(tmpdir)
        assert config["camera_id"] == "yard"
        assert config["camera_name"] == "Yard Camera"
        assert config["telegram"]["camera_label"] == "Yard"
        assert config["camera_url"] == "http://192.168.1.101"
        assert config["mqtt"]["base_topic"] == "esp32_camera_yard"
        assert config["mqtt"]["discovery_node"] == "esp32_camera_yard"
        assert config["esp32_mqtt_device"] == "ESP32-Camera-Yard"
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    print("[OK] Camera instance env overrides work")


def test_face_recognition_config():
    """Verify face recognition defaults and env overrides."""
    import tempfile
    face_cfg = DEFAULT_CONFIG["face_recognition"]
    assert face_cfg["max_checks_per_episode"] == 20
    assert face_cfg["max_attempts_per_episode"] == 30
    assert face_cfg["min_face_size"] == 40
    assert face_cfg["detect_max_side"] == 640

    old_checks = os.environ.get("FACE_MAX_CHECKS_PER_EPISODE")
    old_attempts = os.environ.get("FACE_MAX_ATTEMPTS_PER_EPISODE")
    old_min_size = os.environ.get("FACE_MIN_FACE_SIZE")
    try:
        os.environ["FACE_MAX_CHECKS_PER_EPISODE"] = "25"
        os.environ["FACE_MAX_ATTEMPTS_PER_EPISODE"] = "40"
        os.environ["FACE_MIN_FACE_SIZE"] = "50"
        os.environ["FACE_DETECT_MAX_SIDE"] = "800"
        with tempfile.TemporaryDirectory() as tmpdir:
            config = load_config(tmpdir)
        assert config["face_recognition"]["max_checks_per_episode"] == 25
        assert config["face_recognition"]["max_attempts_per_episode"] == 40
        assert config["face_recognition"]["min_face_size"] == 50
        assert config["face_recognition"]["detect_max_side"] == 800
    finally:
        for k, v in [
            ("FACE_MAX_CHECKS_PER_EPISODE", old_checks),
            ("FACE_MAX_ATTEMPTS_PER_EPISODE", old_attempts),
            ("FACE_MIN_FACE_SIZE", old_min_size),
            ("FACE_DETECT_MAX_SIDE", None),
        ]:
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("[OK] Face recognition config defaults and env overrides work")


def test_load_config_no_crash():
    """Verify load_config doesn't crash with empty directory."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmpdir:
        config = load_config(tmpdir)
        assert config["camera_url"] == "http://192.168.1.100"
        assert config["yolo"]["weights"] == "yolo11n.onnx"
        assert config["security"]["mode"] == "MONITOR"
        assert config["camera_id"] == "esp32_cam"
        assert config["camera_name"] == "ESP32 AI Camera"
    print("[OK] load_config works with empty directory (defaults only)")


if __name__ == "__main__":
    test_defaults()
    test_clip_defaults()
    test_external_trigger_defaults()
    test_event_scoring_defaults()
    test_adaptive_clip_defaults()
    test_media_cleanup_defaults()
    test_yolo_defaults()
    test_no_duplicate_flat_keys()
    test_security_config()
    test_camera_profiles()
    test_camera_exposure_reset_defaults()
    test_pir_yolo_gate_defaults()
    test_pir_yolo_gate_env_override()
    test_camera_instance_env_overrides()
    test_face_recognition_config()
    test_load_config_no_crash()
    print("\n=== All tests passed ===")


def test_parse_bool_is_strict():
    import pytest

    try:
        from A12_System_v2.config import _parse_bool
    except ModuleNotFoundError:
        from a12_system.config import _parse_bool

    assert _parse_bool(" TRUE ") is True
    assert _parse_bool("off") is False
    for typo in ("ture", "y", "tru", "2"):
        with pytest.raises(ValueError):
            _parse_bool(typo)


def test_dry_run_typo_keeps_dry_run(monkeypatch, tmp_path):
    monkeypatch.setenv("FACE_UNLOCK_DRY_RUN", "ture")
    cfg = load_config(str(tmp_path))
    assert cfg["face_unlock"]["dry_run"] is True
    assert cfg["face_unlock"]["groq_may_unlock"] is False


def test_guard_defaults():
    guard = DEFAULT_CONFIG["guard"]
    assert guard["volume"] == 80
    assert guard["cooldown_seconds"] == 300.0
    assert guard["speaker_url"] is None
    assert guard["speaker_password"] is None


def test_guard_env_keys_are_loaded(monkeypatch, tmp_path):
    monkeypatch.setenv("GUARD_SPEAKER_URL", "http://speaker.invalid")
    monkeypatch.setenv("GUARD_SPEAKER_USER", "guard")
    monkeypatch.setenv("GUARD_SPEAKER_PASSWORD", "placeholder-pw")
    monkeypatch.setenv("GUARD_WAV_PATH", "/data/prvni_kontakt.wav")
    monkeypatch.setenv("GUARD_VOLUME", "55")
    monkeypatch.setenv("GUARD_COOLDOWN_SECONDS", "42.5")
    guard = load_config(str(tmp_path))["guard"]
    assert guard["speaker_url"] == "http://speaker.invalid"
    assert guard["speaker_user"] == "guard"
    assert guard["speaker_password"] == "placeholder-pw"
    assert guard["wav_path"] == "/data/prvni_kontakt.wav"
    assert guard["volume"] == 55 and isinstance(guard["volume"], int)
    assert guard["cooldown_seconds"] == 42.5
