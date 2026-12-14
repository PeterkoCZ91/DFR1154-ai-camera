"""Configuration loading with environment variable overrides."""

import json
import os
from dotenv import load_dotenv


# --- Default Configuration ---

DEFAULT_CONFIG = {
    # Placeholder — override via ESP32_IP env var in config.env
    "camera_id": "esp32_cam",
    "camera_name": "ESP32 AI Camera",
    "camera_url": "http://192.168.1.100",
    "camera_http_user": "admin",
    "camera_http_pass": "admin",
    "yolo": {
        "enabled": True,
        "backend": "local",
        "scorer_url": "",
        "weights": "yolo11n.onnx",
        "names": "coco.names",
        "classes": ["person", "dog"],
        "confidence_threshold": 0.55,
        "notify_confidence_threshold": 0.55,
        "person_confirmations": 2,
        "pir_notify_confidence_threshold": 0.45,
        "pir_person_confirmations": 1,
        # Keep confirmations within one short event. IoU is opt-in: a moving/PTZ
        # camera changes image coordinates even when it keeps seeing the same person.
        "person_confirmation_iou": 0.0,
        "person_confirmation_max_gap_seconds": 8.0,
        # Allow the shared scorer's bounded CPU queue to complete without stalling for
        # ten seconds; callers still fall back locally after this deadline.
        "remote_timeout_seconds": 4.0,
        "remote_failure_backoff_seconds": 30.0,
        "check_interval": 5,
    },
    "motion": {
        "enabled": True,
        "threshold": 50,
        "min_contour_area": 500,
        "min_consecutive_frames": 2,
    },
    "face_recognition": {
        "enabled": False,
        # OpenCV's own YuNet detector + SFace recogniser. Both ship inside
        # opencv-python-headless and run on cv2.dnn, the engine the YOLO path
        # already uses; enabling costs two model files in the data dir and no
        # new dependency. Any other value leaves recognition unavailable —
        # there is no second backend.
        "backend": "sface",
        "yunet_model": "face_detection_yunet_2023mar.onnx",
        "sface_model": "face_recognition_sface_2021dec.onnx",
        "sface_gallery_paths": ["known_faces_sface.pkl"],
        # Cosine similarity, higher is more similar. 0.363 is OpenCV's
        # published operating point and is NOT fitted to this camera.
        "cosine_threshold": 0.363,
        "detector_score_threshold": 0.6,
        # Tuning aid: write every checked crop, named by outcome and score, so
        # a directory listing shows what the recogniser actually saw. Empty
        # disables it; the limit stops a forgotten flag filling the disk.
        "debug_crop_dir": "",
        "debug_crop_limit": 200,
        # ArcFace MobileFaceNet scoring the same face in the shadow: its best
        # match goes into the "Face check:" line, nothing else. Model and
        # gallery are local files (A12_DATA_DIR-relative); empty turns it off.
        "shadow_arcface_model": "",
        "shadow_arcface_gallery": "",
        # Names to skip Telegram notifications for (household members).
        # Populated at runtime from known_faces.pkl + user config.
        "whitelisted_names": [],
        # Run the check only while the PIR says somebody is in the doorway.
        # That is where faces are large enough to embed (median 99px, against
        # 35px in ordinary passage) and it bounds an always-on cost to a few
        # frames per occurrence.
        "require_pir_window": True,
        "max_checks_per_episode": 20,
        # Missing faces and backend errors do not consume the usable-face
        # budget, but all attempts remain bounded to cap CPU and disk work.
        "max_attempts_per_episode": 30,
        # Stop the burst after this many consecutive no_face checks, but only
        # once the occurrence is decided or no face was ever seen. 0 = off.
        "no_face_stop_after": 8,
        # ...but while nobody was ever seen, keep one probe every N s (0 = off).
        "no_face_probe_seconds": 2.0,
        "min_check_interval_seconds": 0.5,
        # YOLO person boxes clip the crown; a face detector needs the head.
        "person_box_margin": 0.25,
        # Sightings of the same name needed before the episode suppresses an
        # alert. A false accept here hides a real stranger, so it is not 1.
        "episode_resident_confirmations": 2,
        # Quiet time after which the next person starts a fresh episode.
        "episode_gap_seconds": 30.0,
        "min_face_size": 40,
        # Longest side of the copy YuNet runs on; the embedding is still aligned from
        # the full-resolution frame. Keeps a QXGA camera from costing 13x the detection
        # time (measured 332 ms vs 26 ms in the container). 0 = detect at full size.
        "detect_max_side": 640,
    },
    # Opening the door from a face verdict. Off, and when switched on it starts
    # as a dry run: it logs and messages what it WOULD have done, so the score
    # threshold can be fitted to this camera before anything actually moves.
    "face_unlock": {
        "enabled": False,
        "dry_run": True,
        "groq_may_unlock": False,
        # Only these enrolled names may open the door. Empty means nobody, which
        # is deliberately stricter than face_recognition.whitelisted_names
        # (that one only mutes alerts).
        "names": [],
        # Cosine similarity of the WEAKEST agreeing sighting. 0.363 is the
        # library's operating point for "same person"; a lock wants precision,
        # so this sits well above it.
        "min_score": 0.60,
        "cooldown_seconds": 60.0,
        # "off" | "shadow" | "on". Shadow scores every frame in the PIR window,
        # re-checks the sharpest one since the last face check in a background
        # thread and only logs the comparison ("Face shadow:" lines, read with
        # tools/face_shadow_report.py). "on" is not implemented yet and runs as
        # shadow. See sharp_frame.py.
        "sharpest_frame_mode": "off",
        # Fresh per-frame checks that must agree, on one person track, within
        # window_seconds — not the episode verdict, which repeats every frame.
        "confirmations": 2,
        "window_seconds": 10.0,
        # Per-check face quality; a face that cannot be measured never counts.
        "min_face_size": 60.0,
        "min_sharpness": 0.0,
        "min_visible_fraction": 0.9,
        # Nose parallax (in eye distances) the confirming checks must show.
        # Stops a frozen frame or a still picture most of the time; does NOT
        # reliably stop a moved photo — see face_liveness.py.
        "liveness_min_parallax": 0.06,
        # Seconds the resident must look at the lens (frontal checks, gaps of
        # up to look_gap_seconds bridged) before the door opens. Walking out or
        # past, the camera sees a profile and the look never starts.
        "min_look_seconds": 1.0,
        "look_gap_seconds": 1.5,
        # Frontal = eye distance >= this share of the face width and the nose
        # within this many eye distances of the eye midpoint.
        "frontal_min_eye_ratio": 0.35,
        "frontal_max_nose_offset": 0.30,
        # Optional second factor: an HA entity (e.g. person.alice) that must
        # read one of presence_states for the door to open. Empty disables it.
        # Unreadable or any other state means no.
        "presence_entity": "",
        "presence_states": ["home"],
        # A phone opens the door over Bluetooth without A12; the lock's
        # activity log (Nuki Hub over MQTT) says so. For this long after such
        # an opening a recognised face does not open the door a second time.
        # 0 turns it off.
        "skip_after_external_open_seconds": 300.0,
        # Authorization names in that log that are A12 itself (via Nuki Hub).
        "own_lock_names": ["NukiHub"],
        # Before a face opens: ask Nuki Hub for the lock's log and wait up to
        # this long for it, so a phone opening at the same moment is seen.
        "external_open_hold_seconds": 5.0,
        # Ask Nuki Hub for the lock's log as soon as someone is at the door.
        # Off: the query occupies the lock's Bluetooth link just before the
        # unlatch, and Nuki Hub publishes the log on its own after a change.
        "query_lock_on_approach": False,
        # How long an opening may take to confirm before Telegram hears of a
        # miss. Nuki Hub retries a failed Bluetooth attempt (8 s timeout, 5
        # retries on this hub); its `retry failed` ends the wait sooner.
        "confirm_seconds": 25.0,
    },
    "telegram": {
        "enabled": False,
        "token": None,
        "chat_id": None,
        "camera_label": "ESP32 AI Camera",
        "media_mode": "mp4",  # mp4, preview_mp4, snapshot, text, none
        "preview_seconds": 4,
        "preview_fps": 4,
    },
    "telegram_cooldown_seconds": 60,
    # Telegram when Nuki Hub stays silent (no uptime) or cannot reach the lock
    # for this long, and again when it is back. 0 turns it off.
    "nuki_hub_watch_seconds": 300.0,
    # One Telegram warning per day when the process's anonymous memory exceeds
    # this many MiB (checked once a day and at startup). 0 turns it off.
    "memory_warn_mib": 800.0,
    "detection_cooldown_seconds": 5,
    "periodic_yolo_interval": 30,
    "external_trigger_yolo_window_seconds": 15.0,
    "external_trigger_yolo_hold_seconds": 120.0,
    "external_trigger_yolo_interval_seconds": 2.0,
    "stream_idle_mode_enabled": False,
    "stream_idle_poll_seconds": 1.0,
    "stream_idle_decode_fps": 2,
    "stream_active_decode_fps": 10,
    "mqtt": {
        "enabled": True,
        # Placeholder — override via MQTT_BROKER env var in config.env
        "broker_url": "192.168.1.10",
        "port": 1883,
        "username": None,
        "password": None,
        "base_topic": "esp32_camera",
        "discovery": True,
        "discovery_prefix": "homeassistant",
        "discovery_node": None,
        # Nuki Hub's published activity log; empty turns the subscription off.
        "nuki_log_topic": "nukihub/lock/log",
    },
    "audio_enabled": True,
    "audio": {
        "threshold_db": -25.0,
        "absolute_limit_db": -15.0,
        "cooldown_seconds": 60,
        "gain_reduction_db": 36,
        "buffer_seconds": 20,
        "analysis_interval_seconds": 0.25,
    },
    "gif": {
        "enabled": True,
        "duration_seconds": 5,
        "fps": 10,
    },
    "clip_pre_seconds": 5,
    "clip_post_seconds": 15,
    "clip_buffer_fps": 5,
    "clip_frame_width": 640,
    "clip_frame_height": 480,
    "require_sensor_for_recording": True,
    "pir_recording": {
        "enabled": True,
        "label": "motion",
        "send_telegram": True,
        "bypass_cooldown": True,
        "cooldown_seconds": 30,
        "require_yolo_for_telegram": False,
    },
    "adaptive_clip": {
        "enabled": True,
        "idle_seconds": 10,
        "max_post_seconds": 60,
    },
    "event_scoring": {
        "enabled": True,
        "notify_threshold": 70,
        "local_record_threshold": 45,
        "yolo_person_score": 55,
        "sensor_active_score": 45,
        "pir_trigger_score": 15,
        "confirmation_score": 15,
        "confidence_bonus_score": 25,
    },
    "brightness_watchdog_threshold": 30,
    "brightness_watchdog_strikes": 1,
    "stream_freeze_timeout": 20.0,
    "stream_read_timeout": 18.0,
    "flat_frame_std_threshold": 1.0,
    "flat_frame_reconnect_strikes": 5,
    "flat_frame_reconnect_cooldown": 120.0,
    "flat_frame_reboot_after": 3,
    "flat_frame_max_reboots": 5,
    "flat_frame_healthy_required": 10,
    "flat_frame_max_unwedge_attempts": 3,
    "flat_frame_unwedge_cooldown": 300.0,
    "flat_frame_notify_interval": 3600.0,
    "flat_frame_giveup_notify_interval": 43200.0,
    # A frame that repeats the previous one byte for byte proves the sensor
    # stopped reading out — unlike uniform pixels, which darkness also produces.
    # Heartbeats are ~30s apart, so 3 strikes is ~90s of a repeated frame.
    "frozen_frame_strikes": 3,
    "frozen_frame_max_reboots": 3,
    "frozen_frame_reboot_cooldown": 120.0,
    "stream_freeze_reboot_after": 5,
    "stream_freeze_max_reboots": 3,
    "stream_freeze_healthy_gap_seconds": 600.0,
    "stream_freeze_reboot_cooldown": 120.0,
    "stream_freeze_notify_interval": 3600.0,
    "camera_exposure_reset_settings": {
        "aec": 1,
        "aec2": 1,
        "ae_level": 5,
        "agc": 1,
        "gainceiling": 6,
        "brightness": 3,
        "contrast": 1,
        "denoise": 4,
    },
    "media_retention_days": 2,
    "decision_audit_retention_days": 30,
    # events table (SQLite): 0 = keep forever. Noise = health / sensor /
    # ha_sensor / audio rows, which are written constantly.
    "events_retention_days": 90,
    "events_noise_retention_days": 14,
    # Mute person alerts this long after a confirmed face opening for a
    # resident, unless a stranger verdict followed. 0 disables.
    "occupant_suppress_after_unlock_seconds": 120.0,
    # Guard mode: play a WAV on a network speaker on first contact.
    "guard": {
        "speaker_url": None,
        "speaker_user": None,
        "speaker_password": None,
        "wav_path": None,
        "volume": 80,
        "cooldown_seconds": 300.0,
    },
    # Learning data: person media and candidate snapshots outlive the 2-day
    # media sweep so 30-day-old audit rows still have their images.
    "person_media_retention_days": 30,
    "candidate_snapshot_enabled": True,
    "candidate_snapshot_min_interval_seconds": 1.0,
    # A sensor fired and YOLO found nobody: the miss population, and the only
    # one that used to have no image at all.
    "miss_snapshot_enabled": True,
    "miss_snapshot_min_interval_seconds": 5.0,
    "media_cleanup_interval_seconds": 3600,
    "notification_queue_maxsize": 10,
    "ir_control": {
        "enabled": False,
        "mqtt_publish": True,
        "poll_interval": 10,
    },
    "home_assistant_url": "http://homeassistant.local:8123",
    "home_assistant_token": None,
    "home_assistant_entity_id": "binary_sensor.security_doorbell",
    "ha_monitored_sensors": [],
    "ha_outage_alert_enabled": True,
    "ha_outage_alert_threshold_seconds": 1800.0,
    "debug_detection": False,
    "logging": {"level": "INFO"},
    "security": {
        "mode": "MONITOR",
        "person_detection": True,
        "animal_detection": True,
        # False keeps animal events, clips and MQTT but sends nothing to Telegram.
        "animal_telegram": True,
        "require_sensor_confirmation": False,
        "sabotage_detection": False,
        "sabotage_timeout": 90.0,
        "sensor_fusion_window_seconds": 10.0,
    },
    "camera_profiles": {
        "apply_from_a12": False,
        "DAY": {
            "ae_level": 0,
            "agc": 1,
            "gainceiling": 3,   # enum: 0=2x,1=4x,2=8x,3=16x,4=32x,5=64x,6=128x
            "aec": 1,
            "awb": 1,
            "wb_mode": 0,
            "brightness": 0,
            "contrast": 0,
            "saturation": 1,
            "sharpness": 1,
            "denoise": 1,
            "lenc": 1,
        },
        "DUSK": {
            "ae_level": 5,
            "agc": 1,
            "gainceiling": 6,   # 128x — max gain ceiling for low light
            "aec": 1,
            "aec2": 1,
            "awb": 1,
            "wb_mode": 0,
            "brightness": 3,
            "contrast": 1,
            "saturation": 0,
            "sharpness": 0,
            "denoise": 4,
        },
        "NIGHT": {
            "ae_level": 5,
            "agc": 0,
            "gainceiling": 6,   # 128x — max gain ceiling for low light
            "aec": 1,
            "aec2": 1,
            "awb": 1,
            "wb_mode": 0,
            "brightness": 3,
            "contrast": 1,
            "saturation": 0,
            "sharpness": 0,
            "denoise": 4,
            "lenc": 0,
        },
        "thresholds": {
            "lux_day_threshold": 30.0,
            "lux_dusk_threshold": 2.0,
            "poll_interval": 60,
        },
    },
    "camera_init_settings": {
        "frame_size": 13,       # UXGA (1600x1200)
        "jpeg_quality": 8,      # lower = better quality; 8 gives YOLO better source data than 12
        "aec": 1,
        "awb": 1,
        "denoise": 1,
        "contrast": 0,
        "saturation": 0,
        "sharpness": 0,
        "brightness": 0,
    },
}


# --- Environment Variable Override Mapping ---

def _parse_bool(v: str) -> bool:
    # Strict: a typo such as "ture" must not silently read as False, because
    # for FACE_UNLOCK_DRY_RUN that means live unlocking. ValueError makes the
    # loader keep the built-in default instead.
    t = v.strip().lower()
    if t in ("true", "1", "yes", "on"):
        return True
    if t in ("false", "0", "no", "off", ""):
        return False
    raise ValueError(f"not a boolean: {v!r}")

def _parse_int(v: str) -> int:
    return int(v)

def _parse_float(v: str) -> float:
    return float(v)

def _parse_csv(v: str) -> list:
    return [c.strip() for c in v.split(",") if c.strip()]


# (env_var, config_path, parser)
ENV_OVERRIDES = [
    # Telegram
    ("TELEGRAM_ENABLED", "telegram.enabled", _parse_bool),
    ("TELEGRAM_BOT_TOKEN", "telegram.token", str),
    ("TELEGRAM_CHAT_ID", "telegram.chat_id", str),
    ("TELEGRAM_MEDIA_MODE", "telegram.media_mode", str),
    ("ANIMAL_TELEGRAM", "security.animal_telegram", _parse_bool),
    ("TELEGRAM_PREVIEW_SECONDS", "telegram.preview_seconds", _parse_int),
    ("TELEGRAM_PREVIEW_FPS", "telegram.preview_fps", _parse_int),
    ("TELEGRAM_PREVIEW_WIDTH", "telegram_preview_width", _parse_int),
    ("TELEGRAM_PREVIEW_HEIGHT", "telegram_preview_height", _parse_int),
    # Camera
    ("CAMERA_ID", "camera_id", str),
    ("CAMERA_NAME", "camera_name", str),
    ("CAMERA_LABEL", "telegram.camera_label", str),
    ("ESP32_IP", "camera_url", lambda v: f"http://{v}"),
    ("ESP32_HTTP_USER", "camera_http_user", str),
    ("ESP32_HTTP_PASS", "camera_http_pass", str),
    ("ESP32_MQTT_DEVICE", "esp32_mqtt_device", str),
    # YOLO
    ("YOLO_BACKEND", "yolo.backend", str),
    ("YOLO_SCORER_URL", "yolo.scorer_url", str),
    ("YOLO_WEIGHTS", "yolo.weights", str),
    ("YOLO_CONFIDENCE_THRESHOLD", "yolo.confidence_threshold", _parse_float),
    ("YOLO_NOTIFY_CONFIDENCE_THRESHOLD", "yolo.notify_confidence_threshold", _parse_float),
    ("YOLO_PERSON_CONFIRMATIONS", "yolo.person_confirmations", _parse_int),
    ("YOLO_PIR_NOTIFY_CONFIDENCE_THRESHOLD", "yolo.pir_notify_confidence_threshold", _parse_float),
    ("YOLO_PIR_PERSON_CONFIRMATIONS", "yolo.pir_person_confirmations", _parse_int),
    ("YOLO_PERSON_CONFIRMATION_IOU", "yolo.person_confirmation_iou", _parse_float),
    ("YOLO_PERSON_CONFIRMATION_MAX_GAP_SECONDS", "yolo.person_confirmation_max_gap_seconds", _parse_float),
    ("YOLO_REMOTE_TIMEOUT_SECONDS", "yolo.remote_timeout_seconds", _parse_float),
    ("YOLO_REMOTE_FAILURE_BACKOFF_SECONDS", "yolo.remote_failure_backoff_seconds", _parse_float),
    ("YOLO_CLASSES", "yolo.classes", _parse_csv),
    # Motion
    ("MOTION_THRESHOLD", "motion.threshold", _parse_int),
    ("MOTION_MIN_CONSECUTIVE_FRAMES", "motion.min_consecutive_frames", _parse_int),
    # Frame-health watchdog (hung-stream recovery)
    ("STREAM_FREEZE_TIMEOUT", "stream_freeze_timeout", _parse_float),
    ("STREAM_READ_TIMEOUT", "stream_read_timeout", _parse_float),
    ("FLAT_FRAME_STD_THRESHOLD", "flat_frame_std_threshold", _parse_float),
    ("FLAT_FRAME_RECONNECT_STRIKES", "flat_frame_reconnect_strikes", _parse_int),
    ("FLAT_FRAME_RECONNECT_COOLDOWN", "flat_frame_reconnect_cooldown", _parse_float),
    ("FLAT_FRAME_REBOOT_AFTER", "flat_frame_reboot_after", _parse_int),
    ("FLAT_FRAME_MAX_REBOOTS", "flat_frame_max_reboots", _parse_int),
    ("FLAT_FRAME_HEALTHY_REQUIRED", "flat_frame_healthy_required", _parse_int),
    ("FLAT_FRAME_MAX_UNWEDGE_ATTEMPTS", "flat_frame_max_unwedge_attempts", _parse_int),
    ("FLAT_FRAME_UNWEDGE_COOLDOWN", "flat_frame_unwedge_cooldown", _parse_float),
    ("FLAT_FRAME_NOTIFY_INTERVAL", "flat_frame_notify_interval", _parse_float),
    ("FLAT_FRAME_GIVEUP_NOTIFY_INTERVAL", "flat_frame_giveup_notify_interval", _parse_float),
    # Stream-freeze watchdog (decode/send stalls distinct from flat frames)
    ("STREAM_FREEZE_REBOOT_AFTER", "stream_freeze_reboot_after", _parse_int),
    ("STREAM_FREEZE_MAX_REBOOTS", "stream_freeze_max_reboots", _parse_int),
    ("STREAM_FREEZE_HEALTHY_GAP_SECONDS", "stream_freeze_healthy_gap_seconds", _parse_float),
    ("STREAM_FREEZE_REBOOT_COOLDOWN", "stream_freeze_reboot_cooldown", _parse_float),
    ("STREAM_FREEZE_NOTIFY_INTERVAL", "stream_freeze_notify_interval", _parse_float),
    # Face recognition
    ("FACE_RECOGNITION_ENABLED", "face_recognition.enabled", _parse_bool),
    ("FACE_REQUIRE_PIR_WINDOW", "face_recognition.require_pir_window", _parse_bool),
    ("FACE_MAX_CHECKS_PER_EPISODE", "face_recognition.max_checks_per_episode", _parse_int),
    ("FACE_NO_FACE_STOP_AFTER", "face_recognition.no_face_stop_after", _parse_int),
    ("FACE_NO_FACE_PROBE_SECONDS", "face_recognition.no_face_probe_seconds", _parse_float),
    ("FACE_MAX_ATTEMPTS_PER_EPISODE", "face_recognition.max_attempts_per_episode", _parse_int),
    ("FACE_MIN_CHECK_INTERVAL_SECONDS", "face_recognition.min_check_interval_seconds", _parse_float),
    ("FACE_PERSON_BOX_MARGIN", "face_recognition.person_box_margin", _parse_float),
    ("FACE_EPISODE_RESIDENT_CONFIRMATIONS", "face_recognition.episode_resident_confirmations", _parse_int),
    ("FACE_EPISODE_GAP_SECONDS", "face_recognition.episode_gap_seconds", _parse_float),
    ("FACE_TOLERANCE", "face_recognition.tolerance", _parse_float),
    ("FACE_BACKEND", "face_recognition.backend", str),
    ("FACE_COSINE_THRESHOLD", "face_recognition.cosine_threshold", _parse_float),
    ("FACE_DETECTOR_SCORE_THRESHOLD", "face_recognition.detector_score_threshold", _parse_float),
    ("FACE_MIN_FACE_SIZE", "face_recognition.min_face_size", _parse_int),
    ("FACE_DETECT_MAX_SIDE", "face_recognition.detect_max_side", _parse_int),
    ("FACE_DEBUG_CROP_DIR", "face_recognition.debug_crop_dir", str),
    ("FACE_SHADOW_ARCFACE_MODEL", "face_recognition.shadow_arcface_model", str),
    ("FACE_SHADOW_ARCFACE_GALLERY", "face_recognition.shadow_arcface_gallery", str),
    ("FACE_DEBUG_CROP_LIMIT", "face_recognition.debug_crop_limit", _parse_int),
    ("FACE_UNLOCK_ENABLED", "face_unlock.enabled", _parse_bool),
    ("FACE_UNLOCK_DRY_RUN", "face_unlock.dry_run", _parse_bool),
    ("FACE_UNLOCK_GROQ_MAY_UNLOCK", "face_unlock.groq_may_unlock", _parse_bool),
    ("FACE_UNLOCK_NAMES", "face_unlock.names", _parse_csv),
    ("FACE_UNLOCK_MIN_SCORE", "face_unlock.min_score", _parse_float),
    ("FACE_UNLOCK_COOLDOWN_SECONDS", "face_unlock.cooldown_seconds", _parse_float),
    ("FACE_UNLOCK_SHADOW_MIN_SCORE", "face_unlock.shadow_min_score", _parse_float),
    ("FACE_UNLOCK_SHARPEST_FRAME_MODE", "face_unlock.sharpest_frame_mode", str),
    ("FACE_UNLOCK_TRACK_MIN_CONFIDENCE", "face_unlock.track_min_confidence", _parse_float),
    ("FACE_UNLOCK_TRACK_GAP_SECONDS", "face_unlock.track_gap_seconds", _parse_float),
    ("FACE_BUDGET_REFILL_SECONDS", "face_recognition.budget_refill_seconds", _parse_float),
    ("FACE_UNLOCK_CONFIRMATIONS", "face_unlock.confirmations", _parse_int),
    ("FACE_UNLOCK_WINDOW_SECONDS", "face_unlock.window_seconds", _parse_float),
    ("FACE_UNLOCK_MIN_FACE_SIZE", "face_unlock.min_face_size", _parse_float),
    ("FACE_UNLOCK_MIN_SHARPNESS", "face_unlock.min_sharpness", _parse_float),
    ("FACE_UNLOCK_MIN_VISIBLE_FRACTION", "face_unlock.min_visible_fraction", _parse_float),
    ("FACE_UNLOCK_LIVENESS_MIN_PARALLAX", "face_unlock.liveness_min_parallax", _parse_float),
    ("FACE_UNLOCK_MIN_LOOK_SECONDS", "face_unlock.min_look_seconds", _parse_float),
    ("FACE_UNLOCK_LOOK_GAP_SECONDS", "face_unlock.look_gap_seconds", _parse_float),
    ("FACE_UNLOCK_FRONTAL_MIN_EYE_RATIO", "face_unlock.frontal_min_eye_ratio", _parse_float),
    ("FACE_UNLOCK_FRONTAL_MAX_NOSE_OFFSET", "face_unlock.frontal_max_nose_offset", _parse_float),
    ("FACE_UNLOCK_PRESENCE_ENTITY", "face_unlock.presence_entity", str),
    ("FACE_UNLOCK_PRESENCE_STATES", "face_unlock.presence_states", _parse_csv),
    ("FACE_UNLOCK_SKIP_AFTER_EXTERNAL_OPEN_SECONDS", "face_unlock.skip_after_external_open_seconds", _parse_float),
    ("FACE_UNLOCK_OWN_LOCK_NAMES", "face_unlock.own_lock_names", _parse_csv),
    ("FACE_UNLOCK_EXTERNAL_OPEN_HOLD_SECONDS", "face_unlock.external_open_hold_seconds", _parse_float),
    ("FACE_UNLOCK_QUERY_LOCK_ON_APPROACH", "face_unlock.query_lock_on_approach", _parse_bool),
    ("FACE_UNLOCK_CONFIRM_SECONDS", "face_unlock.confirm_seconds", _parse_float),
    # MQTT
    ("MQTT_BROKER", "mqtt.broker_url", str),
    ("MQTT_PORT", "mqtt.port", _parse_int),
    ("MQTT_USERNAME", "mqtt.username", str),
    ("MQTT_PASSWORD", "mqtt.password", str),
    ("MQTT_BASE_TOPIC", "mqtt.base_topic", str),
    ("MQTT_DISCOVERY_NODE", "mqtt.discovery_node", str),
    ("NUKI_LOG_TOPIC", "mqtt.nuki_log_topic", str),
    ("NUKI_HUB_WATCH_SECONDS", "nuki_hub_watch_seconds", _parse_float),
    ("MEMORY_WARN_MIB", "memory_warn_mib", _parse_float),
    # Audio
    ("AUDIO_ENABLED", "audio_enabled", _parse_bool),
    ("AUDIO_BUFFER_SECONDS", "audio.buffer_seconds", _parse_int),
    ("AUDIO_ANALYSIS_INTERVAL_SECONDS", "audio.analysis_interval_seconds", _parse_float),
    # Media clips
    ("GIF_DURATION_SECONDS", "gif.duration_seconds", _parse_int),
    ("GIF_FPS", "gif.fps", _parse_int),
    ("CLIP_PRE_SECONDS", "clip_pre_seconds", _parse_int),
    ("CLIP_POST_SECONDS", "clip_post_seconds", _parse_int),
    ("CLIP_BUFFER_FPS", "clip_buffer_fps", _parse_int),
    ("CLIP_FRAME_WIDTH", "clip_frame_width", _parse_int),
    ("CLIP_FRAME_HEIGHT", "clip_frame_height", _parse_int),
    ("REQUIRE_SENSOR_FOR_RECORDING", "require_sensor_for_recording", _parse_bool),
    ("PIR_RECORDING_ENABLED", "pir_recording.enabled", _parse_bool),
    ("PIR_RECORDING_LABEL", "pir_recording.label", str),
    ("PIR_RECORDING_SEND_TELEGRAM", "pir_recording.send_telegram", _parse_bool),
    ("PIR_RECORDING_BYPASS_COOLDOWN", "pir_recording.bypass_cooldown", _parse_bool),
    ("PIR_RECORDING_COOLDOWN_SECONDS", "pir_recording.cooldown_seconds", _parse_int),
    ("PIR_RECORDING_REQUIRE_YOLO_FOR_TELEGRAM", "pir_recording.require_yolo_for_telegram", _parse_bool),
    ("ADAPTIVE_CLIP_ENABLED", "adaptive_clip.enabled", _parse_bool),
    ("ADAPTIVE_CLIP_IDLE_SECONDS", "adaptive_clip.idle_seconds", _parse_int),
    ("ADAPTIVE_CLIP_MAX_POST_SECONDS", "adaptive_clip.max_post_seconds", _parse_int),
    ("EVENT_SCORE_NOTIFY_THRESHOLD", "event_scoring.notify_threshold", _parse_int),
    ("EVENT_SCORE_LOCAL_RECORD_THRESHOLD", "event_scoring.local_record_threshold", _parse_int),
    ("MEDIA_RETENTION_DAYS", "media_retention_days", _parse_float),
    ("DECISION_AUDIT_RETENTION_DAYS", "decision_audit_retention_days", _parse_float),
    ("EVENTS_RETENTION_DAYS", "events_retention_days", _parse_float),
    ("EVENTS_NOISE_RETENTION_DAYS", "events_noise_retention_days", _parse_float),
    ("OCCUPANT_SUPPRESS_AFTER_UNLOCK_SECONDS", "occupant_suppress_after_unlock_seconds", _parse_float),
    ("GUARD_SPEAKER_URL", "guard.speaker_url", str),
    ("GUARD_SPEAKER_USER", "guard.speaker_user", str),
    ("GUARD_SPEAKER_PASSWORD", "guard.speaker_password", str),
    ("GUARD_WAV_PATH", "guard.wav_path", str),
    ("GUARD_VOLUME", "guard.volume", _parse_int),
    ("GUARD_COOLDOWN_SECONDS", "guard.cooldown_seconds", _parse_float),
    ("PERSON_MEDIA_RETENTION_DAYS", "person_media_retention_days", _parse_float),
    ("CANDIDATE_SNAPSHOT_ENABLED", "candidate_snapshot_enabled", _parse_bool),
    ("CANDIDATE_SNAPSHOT_MIN_INTERVAL_SECONDS", "candidate_snapshot_min_interval_seconds", _parse_float),
    ("MISS_SNAPSHOT_ENABLED", "miss_snapshot_enabled", _parse_bool),
    ("MISS_SNAPSHOT_MIN_INTERVAL_SECONDS", "miss_snapshot_min_interval_seconds", _parse_float),
    ("MEDIA_CLEANUP_INTERVAL_SECONDS", "media_cleanup_interval_seconds", _parse_int),
    ("NOTIFICATION_QUEUE_MAXSIZE", "notification_queue_maxsize", _parse_int),
    # Home Assistant
    ("HOME_ASSISTANT_URL", "home_assistant_url", str),
    ("HOME_ASSISTANT_TOKEN", "home_assistant_token", str),
    ("GROQ_API_KEY", "groq_api_key", str),
    ("NUKI_LOCK_ENTITY_ID", "nuki_lock_entity_id", str),
    ("HA_OUTAGE_ALERT_ENABLED", "ha_outage_alert_enabled", _parse_bool),
    ("HA_OUTAGE_ALERT_THRESHOLD_SECONDS", "ha_outage_alert_threshold_seconds", _parse_float),
    # Debug
    ("DEBUG_DETECTION", "debug_detection", _parse_bool),
    ("LOG_LEVEL", "logging.level", lambda v: v.upper()),
    # Periodic YOLO
    ("PERIODIC_YOLO_INTERVAL", "periodic_yolo_interval", _parse_int),
    ("EXTERNAL_TRIGGER_YOLO_WINDOW_SECONDS", "external_trigger_yolo_window_seconds", _parse_float),
    ("EXTERNAL_TRIGGER_YOLO_HOLD_SECONDS", "external_trigger_yolo_hold_seconds", _parse_float),
    ("EXTERNAL_TRIGGER_YOLO_INTERVAL_SECONDS", "external_trigger_yolo_interval_seconds", _parse_float),
    ("STREAM_IDLE_MODE_ENABLED", "stream_idle_mode_enabled", _parse_bool),
    ("STREAM_IDLE_POLL_SECONDS", "stream_idle_poll_seconds", _parse_float),
    ("STREAM_IDLE_DECODE_FPS", "stream_idle_decode_fps", _parse_int),
    ("STREAM_ACTIVE_DECODE_FPS", "stream_active_decode_fps", _parse_int),
    ("A12_APPLY_CAMERA_PROFILES", "camera_profiles.apply_from_a12", _parse_bool),
]


def _deep_update(base: dict, override: dict) -> dict:
    """Deep merge override into base dict."""
    for k, v in override.items():
        if isinstance(v, dict):
            base[k] = _deep_update(base.get(k, {}), v)
        else:
            base[k] = v
    return base


def _set_nested(config: dict, path: str, value) -> None:
    """Set a value in a nested dict using dot-notation path."""
    keys = path.split(".")
    d = config
    for k in keys[:-1]:
        if k not in d:
            d[k] = {}
        d = d[k]
    d[keys[-1]] = value


def load_config(script_dir: str) -> dict:
    """Load configuration from config.json + environment variables.

    Priority: ENV > config.json > DEFAULT_CONFIG
    """
    # 1. Load .env file
    for env_name in (".env", "config.env"):
        env_file = os.path.join(script_dir, env_name)
        if os.path.exists(env_file):
            load_dotenv(env_file)
            print(f"Loaded environment from {env_file}")
            break

    # 2. Start with defaults
    import copy
    config = copy.deepcopy(DEFAULT_CONFIG)

    # 3. Merge config.json if exists
    config_path = os.path.join(script_dir, "config.json")
    if os.path.exists(config_path):
        try:
            with open(config_path, "r") as f:
                loaded = json.load(f)
            _deep_update(config, loaded)
            print(f"Config loaded from {config_path}")
        except Exception as e:
            print(f"Error loading config.json: {e}")

    # 4. Apply environment variable overrides
    for env_var, config_path_str, parser in ENV_OVERRIDES:
        env_val = os.environ.get(env_var)
        if env_val is not None:
            try:
                _set_nested(config, config_path_str, parser(env_val))
            except (ValueError, TypeError) as e:
                print(f"Warning: Failed to parse {env_var}={env_val}: {e}")

    # 5. Auto-enable Telegram if token+chat_id provided
    if config["telegram"]["token"] and config["telegram"]["chat_id"]:
        config["telegram"]["enabled"] = True

    return config
