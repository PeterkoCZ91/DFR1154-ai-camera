"""Detection pipeline: per-frame processing with sensor fusion and notifications."""

import logging
import os
import queue
import shutil
import tempfile
import threading
import time
from collections import deque
from collections.abc import Sequence
from datetime import datetime

import cv2
import numpy as np

from .face_result import (
    FaceEpisode,
    FaceOutcome,
    FaceResult,
    debug_crop_name,
    notification_name,
    should_run_face_check,
)
from .detection import crop_person_box_with_origin, face_row_in_frame
from .door_unlock import ha_lock, ha_unlock, mqtt_unlatch
from .face_liveness import LivenessPolicy
from .face_shadow import ArcFaceShadow
from .sharp_frame import (
    Candidate,
    SharpestFrameTracker,
    ShadowJob,
    ShadowWorker,
    age_ms,
    choose_region,
    parse_mode,
    shadow_line,
    sharpness_score,
    summarise_check,
)
from .guard_mode import GuardMode
from .face_quality import QualityPolicy, quality_reasons
from .face_window import FaceUnlockWindow
from .nuki_log import NukiActivity
from .presence_gate import PresenceGate
from .flat_episode import FlatEpisodeState
from .log_noise import EpisodeLogGate
from .messages import translate


def retention_days(value: float, floor: float = 0.0) -> float:
    """Turn a configured retention into a day count for the media sweep.

    Every retention knob A12 documents treats 0 as "keep indefinitely", so it
    maps to infinity here. Reading that 0 as a literal day count is what made
    `MEDIA_RETENTION_DAYS=0` delete media after the 0.25-day floor, and would
    make `DECISION_AUDIT_RETENTION_DAYS=0` — the one setting that keeps audit
    rows forever — wipe the candidate images those rows point at.
    """
    days = float(value)
    if days <= 0:
        return float("inf")
    return max(floor, days)


# A decision reached without any sensor behind it carries no independent claim
# that something was there, so a "nobody here" verdict from it is not evidence
# of anything. Only a sensor-triggered miss is worth an image.
UNTRIGGERED_SOURCES = frozenset({"periodic"})


# Outcomes that already save their own person media. A candidate copy of the
# same frame would only duplicate the clip, and because snapshots share one
# rate-limit slot it would also crowd out the unconfirmed candidate a second
# later — the exact frame the candidates folder exists to preserve.
OUTCOMES_WITH_OWN_MEDIA = frozenset({"recorded_and_notified", "recorded_local_only"})
# Detection labels as they appear in captions; the catalogue renders them.
LABEL_NAMES = {"person": "Person", "dog": "Dog", "cat": "Cat", "motion": "Motion"}
# A crop older than this is not the face that just matched the unlock window.
FACE_CROP_MAX_AGE_SECONDS = 30.0
# After a face opening that failed: pause before the next confirmation may try
# again, and how long to wait out a lock that answered "busy".
FACE_UNLOCK_RETRY_SECONDS = 15.0
FACE_UNLOCK_BUSY_RETRY_SECONDS = 3.0
# A lock log that arrived this recently, published by Nuki Hub after a change
# or asked for on approach, is fresh enough: the opening need not ask and wait
# for it again.
LOCK_LOG_FRESH_SECONDS = 8.0
# Once a resident who may open is recognised, the lock's log is not asked for
# this long: Nuki Hub reads it over the one Bluetooth link for ~7 s, and the
# opening that is about to follow waited behind it (8.5 s on 2026-10-28).
RESIDENT_LOCK_QUERY_PAUSE_SECONDS = 30.0
# An opening in the lock's log is A12's own when it follows a command A12 sent
# within this many seconds (the lock's clock and ours may differ a little).
OWN_COMMAND_LOG_LEAD_SECONDS = 5.0
OWN_COMMAND_LOG_LAG_SECONDS = 40.0
# The lock's clock estimate is sometimes 12-18 s off (three false "opened from
# Home Assistant" notices on 2026-12-06/07 after face openings), which puts the
# entry outside the window above. An opening reported while A12's own command is
# this fresh on OUR clock is A12's own whatever the entry's time says.
OWN_COMMAND_RECENT_SECONDS = 45.0


def classify_frame_health(
    brightness: float, std: float, dark_threshold: float, flat_std_threshold: float
) -> str | None:
    """Classify image appearance, not the cause: dark, flat, or textured.

    Darkness, a featureless scene, and sensor faults can all produce uniform
    pixels. These statistics alone cannot establish that a reboot is needed.
    """
    if brightness < dark_threshold:
        return "dark"
    if std < flat_std_threshold:
        return "flat"
    return None


def route_low_detail_frame(
    frame_fault: str | None, std: float, flat_std_threshold: float
) -> str:
    """Decide what a low-detail frame is evidence of: a wedge, nothing, or health.

    Returns "unwedge" (mid-grey with no detail — the exposure loop is holding
    its target with no signal under it, which two register writes can clear),
    "hold" (black with no detail — there is simply no light; no action, and
    crucially no claim that the camera is faulty), or "healthy" (the image has
    texture, whatever its brightness).

    "hold" is not the same as "healthy": a dark frame is no more evidence that
    the camera recovered than that it broke, so it must not feed the healthy
    run that closes an episode either.

    The trade-off, stated because it is real: a camera whose AEC wedged at
    minimum gain in a lit room also reads black, and this rule will no longer
    try to clear it. Separating that from an unlit room needs ambient lux, and
    the production enclosure seals the LTR-308. Measured against the remedy
    being given up: over the night of 2026-09-16/17 the rewrite ran 20 times
    against a black image and changed nothing — dawn ended the episode.
    """
    if frame_fault == "flat":
        return "unwedge"
    if std < flat_std_threshold:
        return "hold"
    return "healthy"


def frames_are_identical(previous, current) -> bool:
    """Did the sensor read out a new frame, or repeat the last one byte for byte?

    Darkness and a stopped readout both produce near-zero standard deviation,
    so the per-frame statistics above cannot separate them — on 2026-09-14 an
    unlit hallway spent the whole AEC/AGC budget and reached CRITICAL while the
    camera was working correctly. Frame-to-frame change does separate them:
    silicon always carries read noise, so a live sensor never repeats a frame
    exactly, while a hung one repeats it for minutes.

    Measured that evening on this camera, at the 160x120 the heartbeat already
    computes -- hung sensor: max|d| 0.00; the closest live case (dark hallway,
    AGC off): max|d| 1.00. Hence equality rather than a threshold: any margin
    would have to be fitted to a scene, and the gap is already a full
    quantisation step.

    Without a previous frame nothing is established, so the answer is False.
    "Unknown" must never read as "frozen", or the first heartbeat after every
    A12 start would count towards rebooting the camera.
    """
    if previous is None or current is None:
        return False
    # array_equal compares shape as well, so a resolution change mid-episode
    # (a frame_size write reboots the camera) reads as "not identical" rather
    # than raising.
    return bool(np.array_equal(previous, current))


def flat_recovery_action(
    consecutive_flat: int,
    reconnect_strikes: int,
    forced_reconnects: int,
    reboots: int,
    reconnect_before_reboot: int,
    max_reboots: int,
    now: float,
    last_action: float,
    cooldown: float,
) -> str:
    """Generic bounded escalation ladder, driven by a repeat count.

    Used by the stream-freeze watchdog: repeated freezes/stream-ends without a
    healthy gap between them are strong evidence of a stuck transport, unlike
    ambiguous image statistics (uniform frames can just mean darkness), so only
    freezes drive this ladder now. Escalation, each step rate-limited by
    ``cooldown``:

    - ``"none"``      — below the strike threshold or within the cooldown.
    - ``"reconnect"`` — tear down and rebuild the stream connection (clears an
      A12-side stale-connection failure mode). Unused by the freeze caller
      (it passes a fixed ``forced_reconnects=0``, ``reconnect_before_reboot=0``),
      kept generic for callers that do want a reconnect step first.
    - ``"reboot"``    — reboot the camera over the LAN (a soft ESP.restart has
      cleared a wedged OV3660 before — verified 2026-07-11 — though not always:
      an AEC-wedge case on 2026-09-11 survived 5 LAN reboots and needed a
      physical power-cycle instead).
    - ``"giveup"``    — even ``max_reboots`` camera reboots didn't recover; likely
      dead hardware. Stop acting and let the caller alert once.
    """
    if consecutive_flat < reconnect_strikes:
        return "none"
    if (now - last_action) < cooldown:
        return "none"
    if forced_reconnects < reconnect_before_reboot:
        return "reconnect"
    if reboots < max_reboots:
        return "reboot"
    return "giveup"


def aec_unwedge_action(
    consecutive_flat: int,
    strikes: int,
    attempts: int,
    max_attempts: int,
    now: float,
    last_action: float,
    cooldown: float,
) -> str:
    """Decide whether to rewrite the camera's AEC/AGC registers.

    A wedged OV3660 exposure loop streams decodable but uniform JPEGs, so the
    freeze watchdog never trips. Re-applying the day/night profile does not
    clear it either (verified 2026-09-12: the 06:00 NIGHT->DUSK switch moved
    brightness 5.0 -> 64.1 and detail still never came back). Toggling AEC/AGC
    off and back on does, at the cost of two HTTP writes and no downtime —
    cheaper and, on the 2026-09-11 episode, more effective than the LAN reboot
    this replaced, which that wedge survived five times.

    - ``"none"``    — below the strike threshold, or inside the cooldown.
    - ``"unwedge"`` — rewrite AEC/AGC.
    - ``"giveup"``  — ``max_attempts`` rewrites did not restore detail; the
      cause is not the exposure loop. Stop writing and let the caller alert.
    """
    if consecutive_flat < strikes:
        return "none"
    if attempts >= max_attempts:
        return "giveup"
    if (now - last_action) < cooldown:
        return "none"
    return "unwedge"


def box_iou(first, second) -> float | None:
    """Return intersection-over-union for two xyxy boxes, or None without both."""
    if first is None or second is None:
        return None
    x0 = max(first[0], second[0])
    y0 = max(first[1], second[1])
    x1 = min(first[2], second[2])
    y1 = min(first[3], second[3])
    intersection = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if not intersection:
        return 0.0
    first_area = (first[2] - first[0]) * (first[3] - first[1])
    second_area = (second[2] - second[0]) * (second[3] - second[1])
    union = first_area + second_area - intersection
    return intersection / union if union > 0 else 0.0


# At most one guard Telegram per this many seconds; the spoken warning has its own cooldown.
GUARD_NOTICE_SECONDS = 60.0
_GUARD_NOTICE_LOCK = threading.Lock()
# How often an armed guard asks the presence gate whether the phone is home.
GUARD_PRESENCE_SECONDS = 30.0


def _send_opening_notice_async(notifier, log_prefix, text, media_path):
    """Send the "door opened" Telegram on its own thread.

    The door is already open when this runs; the photo upload took 18 s on
    2026-11-19 (behind clip encoding) and must not hold the door lock or the
    unlock worker. The thread also removes the temporary unlock photo.
    """

    def run():
        try:
            delivered = notifier.send_telegram(
                text, media_path=media_path, bypass_cooldown=True, critical=True,
            )
            if not delivered:
                logging.warning(f"{log_prefix} Face opening notification was not delivered")
        finally:
            if media_path and os.path.basename(media_path).startswith("unlock_"):
                try:
                    os.remove(media_path)
                except OSError:
                    pass

    threading.Thread(target=run, name="unlock-notice", daemon=True).start()


CLIP_JPEG_QUALITY = 90


class JpegFrames(Sequence):
    """Read-only sequence of JPEG bytes that decodes to BGR arrays on access."""

    def __init__(self, jpegs: list) -> None:
        self._jpegs = list(jpegs)

    def __len__(self) -> int:
        return len(self._jpegs)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return JpegFrames(self._jpegs[index])
        return cv2.imdecode(np.frombuffer(self._jpegs[index], np.uint8), cv2.IMREAD_COLOR)


def _guard_auto_disarm(self, reason: str, name: str = "") -> None:
    """An authorised person is here: switch guard mode off and say so.

    Idempotent; only the call that actually changes the state notifies.
    The Telegram goes out on its own thread and its failure is swallowed.
    """
    try:
        guard = getattr(self, "guard", None)
        if guard is None or not guard.disarm(reason):
            return
    except Exception:
        logging.exception(f"{getattr(self, 'log_prefix', '')} Guard auto-disarm failed")
        return
    if reason == "resident recognised" and name:
        text = "Guard mode off: resident recognised ({})".format(name)
    elif reason == "resident recognised":
        text = "Guard mode off: resident recognised"
    elif reason == "door unlocked":
        text = "Guard mode off: door unlocked"
    elif reason == "phone at home":
        text = "Guard mode off: phone at home"
    else:
        text = "Guard mode off"

    def run():
        try:
            self.notifier.send_telegram(text, bypass_cooldown=True, critical=True)
        except Exception:
            logging.exception(f"{getattr(self, 'log_prefix', '')} Guard disarm Telegram failed")

    threading.Thread(target=run, name="guard-disarm", daemon=True).start()


class DetectionPipeline:
    """Orchestrates motion detection, YOLO inference, sensor fusion, and notifications."""

    def __init__(
        self,
        runtime_config,
        detector,
        notifier,
        mqtt_client,
        db,
        stats,
        audio_monitor,
        ha_monitor,
        force_yolo_event: threading.Event,
        shared_state: dict,
        status_monitor,
        script_dir: str,
    ):
        self.runtime_config = runtime_config
        self.detector = detector
        self.notifier = notifier
        self.mqtt_client = mqtt_client
        self.db = db
        self.stats = stats
        self.audio_monitor = audio_monitor
        self.ha_monitor = ha_monitor
        self.force_yolo_event = force_yolo_event
        self.shared_state = shared_state
        self.status_monitor = status_monitor
        self.running = True
        self.camera_id = str(runtime_config.get("camera_id", "esp32_cam")).strip() or "esp32_cam"
        self.camera_name = str(runtime_config.get("camera_name", self.camera_id)).strip() or self.camera_id
        self.telegram_label = str(runtime_config.get("telegram.camera_label", self.camera_name)).strip()
        self.log_prefix = f"[{self.camera_id}:{self.camera_name}]"
        self.latest_frame = None

        # Frame buffer for GIF/MP4 creation. Keep it small and PIR-gated:
        # full-resolution decoded camera frames are too expensive to retain.
        self.clip_fps = max(1, int(runtime_config.get("clip_buffer_fps", 5)))
        self.clip_frame_size = (
            max(160, int(runtime_config.get("clip_frame_width", 640))),
            max(120, int(runtime_config.get("clip_frame_height", 480))),
        )
        # Separate size for Telegram preview — smaller than local clip buffer
        self.telegram_preview_size = (
            int(runtime_config.get("telegram_preview_width", 640)),
            int(runtime_config.get("telegram_preview_height", 480)),
        )
        self.last_clip_buffer_sample = 0.0
        self.clip_buffer_interval = 1.0 / self.clip_fps
        self.recording_buffer_until = 0.0
        self.clip_pre_seconds = max(
            0, int(runtime_config.get("clip_pre_seconds", runtime_config.get("gif.duration_seconds", 5)))
        )
        self.post_buffer_seconds = max(0, int(runtime_config.get("clip_post_seconds", 15)))
        buffer_seconds = self.clip_pre_seconds + self.post_buffer_seconds + 2
        self.frame_buffer: deque = deque(maxlen=max(1, self.clip_fps * buffer_seconds))

        # How far past the trigger post frames can still be recovered from the rolling
        # deque. It holds `clip_fps * buffer_seconds` samples and is filled at clip_fps
        # during an active window, so it retains `buffer_seconds` seconds of history —
        # no more. adaptive_clip.max_post_seconds may ask to wait up to 60 s, but post
        # frames are read from the *live* deque after that wait, so anything older than
        # buffer_seconds had already been evicted: the clip came out as pre-frames
        # (held by reference, so they survived) plus only the last ~buffer_seconds,
        # with a silent gap of tens of seconds in the middle.
        #
        # Clamp the wait to what can actually be delivered: a shorter continuous clip
        # beats a longer one with a hole. To get longer clips raise clip_post_seconds,
        # which sizes the buffer — raising max_post_seconds on its own cannot help.
        self._max_retainable_post_seconds = max(1, buffer_seconds - 1)
        self._logged_post_clamp = False

        # Screenshot folder
        self.screenshot_folder = os.path.join(script_dir, "screenshots")
        os.makedirs(self.screenshot_folder, exist_ok=True)

        # Cooldowns
        self.last_save_time: dict[str, float] = {}

        # Counters (thread-safe)
        self._counter_lock = threading.Lock()
        self.motion_frame_counter = 0
        self.yolo_check_interval = runtime_config.get("yolo.check_interval", 5)
        self.person_notify_confidence = runtime_config.get(
            "yolo.notify_confidence_threshold",
            runtime_config.get("yolo.confidence_threshold", 0.55),
        )
        self.pir_person_notify_confidence = runtime_config.get(
            "yolo.pir_notify_confidence_threshold",
            min(self.person_notify_confidence, 0.45),
        )
        self.person_confirmations_required = max(
            1, int(runtime_config.get("yolo.person_confirmations", 2))
        )
        self.pir_person_confirmations_required = max(
            1, int(runtime_config.get("yolo.pir_person_confirmations", 1))
        )
        self.configure_face_checks(runtime_config.get("face_recognition", {}) or {})

        self.person_confirmation_streaks = {"camera": 0, "pir": 0}
        self.person_confirmation_boxes = {"camera": None, "pir": None}
        self.person_confirmation_seen_at = {"camera": 0.0, "pir": 0.0}
        self.person_track_ids = {"camera": None, "pir": None}
        self.person_confirmation_iou = max(
            0.0, min(1.0, float(runtime_config.get("yolo.person_confirmation_iou", 0.10)))
        )
        self.person_confirmation_max_gap = max(
            0.0, float(runtime_config.get("yolo.person_confirmation_max_gap_seconds", 8.0))
        )

        # FPS tracking
        # Do not emit a misleading startup heartbeat with Frames: 1. The first
        # heartbeat should describe a real interval after the stream is running.
        self.last_heartbeat = time.time()
        self.heartbeat_interval = 30
        self.frame_count = 0
        self.stream_fps = 10  # updated from heartbeat

        # Periodic YOLO
        self.last_periodic_yolo = 0
        self.external_yolo_interval = float(
            runtime_config.get("external_trigger_yolo_interval_seconds", 2.0)
        )
        self.last_external_yolo = 0.0

        # Event scoring
        self.event_scoring_enabled = bool(runtime_config.get("event_scoring.enabled", True))
        self.pir_recording_enabled = bool(runtime_config.get("pir_recording.enabled", True))
        self.pir_recording_label = str(runtime_config.get("pir_recording.label", "motion")).strip() or "motion"
        self.pir_recording_send_telegram = bool(
            runtime_config.get("pir_recording.send_telegram", True)
        )
        self.pir_recording_bypass_cooldown = bool(
            runtime_config.get("pir_recording.bypass_cooldown", True)
        )
        self.pir_recording_require_yolo = bool(
            runtime_config.get("pir_recording.require_yolo_for_telegram", False)
        )
        self.last_pir_record_time = 0.0
        self.last_pir_sensor_activity_recorded = 0.0

        # Media cleanup
        self.last_cleanup = 0.0
        self.cleanup_interval = max(
            60, int(runtime_config.get("media_cleanup_interval_seconds", 3600))
        )
        # The 0.25 floor only stops a small non-zero value from sweeping media
        # away within minutes; 0 still means "keep forever" as documented.
        self.cleanup_max_age_days = retention_days(
            runtime_config.get("media_retention_days", 2), 0.25
        )
        self.decision_audit_retention_days = max(
            0.0, float(runtime_config.get("decision_audit_retention_days", 30))
        )
        # Person media and candidate snapshots are learning data: they must
        # outlive the default 2-day media sweep, or week-old audit rows point
        # at deleted files.
        self.person_media_retention_days = retention_days(
            runtime_config.get("person_media_retention_days", 30),
            self.cleanup_max_age_days,
        )
        self.candidate_snapshot_enabled = bool(
            runtime_config.get("candidate_snapshot_enabled", True)
        )
        self.candidate_snapshot_min_interval = max(
            0.0, float(runtime_config.get("candidate_snapshot_min_interval_seconds", 1.0))
        )
        self._last_candidate_snapshot = 0.0
        self.miss_snapshot_enabled = bool(
            runtime_config.get("miss_snapshot_enabled", True)
        )
        # Misses get their own limiter: sharing one with candidates would let a
        # busy candidate stream starve the population that has no other record.
        self.miss_snapshot_min_interval = max(
            0.0, float(runtime_config.get("miss_snapshot_min_interval_seconds", 5.0))
        )
        self._last_miss_snapshot = 0.0

        # Async notification worker
        queue_maxsize = max(1, int(runtime_config.get("notification_queue_maxsize", 10)))
        self.notification_queue: queue.Queue = queue.Queue(maxsize=queue_maxsize)
        self._notify_thread = threading.Thread(target=self._notification_worker, daemon=True)
        self._notify_thread.start()

        self._last_face_unlock_at = 0.0
        own_lock_names = runtime_config.get("face_unlock.own_lock_names", ["NukiHub"])
        if isinstance(own_lock_names, str):
            own_lock_names = own_lock_names.split(",")
        # Written by the unlock worker, read by the MQTT thread.
        self._own_unlock_commands: deque = deque(maxlen=16)
        self._own_unlock_commands_lock = threading.Lock()
        self.nuki_activity = NukiActivity(
            own_lock_names or [], on_opening=self._announce_lock_opening, on_lock=self._record_lock_action,
        )
        self._last_lock_query_at = 0.0
        self._last_manual_open_at = 0.0
        # Built from face_unlock.* by _face_unlock_window(), after the HA
        # settings below are known (the presence gate needs them).
        self.face_window = None
        self.face_quality_policy = None
        self.presence_gate = None
        self._face_unlock_settings = None
        # Newest saved face crop, attached to the dry-run Telegram message.
        self._last_face_crop_path = None
        self._last_face_crop_at = None
        # The lock's own person track (see _update_face_track).
        self._face_track_id = None
        self._face_track_seen_at = 0.0
        # Face-check budget, refilled while somebody keeps standing there.
        self._face_budget_since = 0.0
        self._face_budget_base = (0, 0)
        # One door action at a time; held by the worker until HA has answered.
        self._door_busy = threading.Lock()

        self.guard = self._build_guard(runtime_config)

        # Groq vision face recognition (optional, off without GROQ_API_KEY)
        self.groq_vision = None
        self._groq_queue: queue.Queue = queue.Queue(maxsize=4)
        self._groq_thread = threading.Thread(target=self._groq_worker, daemon=True)
        groq_api_key = runtime_config.get("groq_api_key", "")
        groq_faces_dir = os.path.join(script_dir, "known_faces")
        if groq_api_key:
            from .groq_vision import GroqVision
            self.groq_vision = GroqVision(groq_api_key, groq_faces_dir)
            self._groq_thread.start()
            logging.info(f"{self.log_prefix} Groq vision face recognition enabled")
        else:
            logging.info(f"{self.log_prefix} Groq vision disabled (no GROQ_API_KEY)")

        # HA URL for Nuki unlock
        self.ha_url = runtime_config.get("home_assistant_url", "")
        self.ha_token = runtime_config.get("home_assistant_token", "")
        self.nuki_entity_id = runtime_config.get("nuki_lock_entity_id", "lock.nuki_smart_lock")
        self._face_unlock_window()

        # Suppress motion Telegram when known person was recently identified
        self._known_person_until = 0.0
        # Person alerts are muted for a short window after the door confirmed a
        # face opening for a resident (OCCUPANT_SUPPRESS_AFTER_UNLOCK_SECONDS).
        # Any stranger verdict since that opening cancels the mute.
        self._last_face_unlock_confirmed_at = 0.0
        self._last_stranger_at = 0.0

        # Brightness watchdog — detects AEC freeze (OV3660 UXGA issue)
        self.configure_frame_health_watchdog(runtime_config)
        # Persist notification timestamps so restarting A12 cannot flood the chat.
        self.flat_state = FlatEpisodeState(os.path.join(script_dir, "flat_episode_state.json"))

        # Stream-freeze escalation: a "Stream frozen"/"stream_ended" break
        # already forces a reconnect (the __main__ loop redials immediately),
        # so unlike the flat-frame ladder there is no separate reconnect rung
        # — only whether freezes keep recurring close together for long enough
        # to call it a storm rather than background noise. The camera's own
        # health telemetry (send_fail_count climbing, last_errno=104,
        # uptime_seconds never resetting) points at a wedged socket/heap state
        # on the ESP32 itself that reconnecting cannot clear — only a device
        # reboot does.
        self.configure_stream_freeze_ladder(runtime_config)
        self.freeze_state = FlatEpisodeState(os.path.join(script_dir, "stream_freeze_state.json"))

    def _trigger_nuki_unlock(self, name: str, faces=None, manual: bool = False):
        """Open the lock without holding up frame processing.

        The HA call and the wait for the lock to report back take seconds, and
        this runs on the detection loop, so it goes to a short-lived thread.
        A manual (Telegram) opening has no face behind it, so it carries no
        photo: the last face crop could be hours old and of anyone.
        """
        if not self._door_busy.acquire(blocking=False):
            # A second open while the first is still settling sees no state
            # change and reports a false "not confirmed".
            logging.info(f"{self.log_prefix} Nuki opening for '{name}' skipped: door action in progress")
            if not manual:
                self._allow_face_unlock_retry()
            return False
        try:
            media_path = None if manual else self._snapshot_face_crop()
            threading.Thread(
                target=self._nuki_unlock_worker,
                args=(name, faces, media_path, manual),
                daemon=True,
            ).start()
        except BaseException:
            # The worker owns the release; if it never started nobody would.
            self._door_busy.release()
            raise
        return True

    def _allow_face_unlock_retry(self):
        """A face opening that did not happen must not cost the resident the
        whole cooldown at a closed door. The next confirmation may try again
        after a short pause, which also keeps a blocked motor from being
        driven every second."""
        cooldown = float(self.runtime_config.get("face_unlock.cooldown_seconds", 60.0))
        self._last_face_unlock_at = time.time() - max(cooldown - FACE_UNLOCK_RETRY_SECONDS, 0.0)

    def _fresh_face_crop_path(self, now=None):
        """The last checked face crop, or None when it is too old to be the
        face that just matched."""
        path = getattr(self, "_last_face_crop_path", None)
        taken = getattr(self, "_last_face_crop_at", None)
        now = time.time() if now is None else now
        if not path or taken is None or now - taken > FACE_CROP_MAX_AGE_SECONDS:
            return None
        return path

    def _snapshot_face_crop(self):
        """Copy the fresh crop aside: past the debug quota the source file is
        overwritten by every later check while HA is still answering."""
        path = self._fresh_face_crop_path()
        if not path:
            return None
        try:
            fd, copy = tempfile.mkstemp(prefix="unlock_", suffix=".jpg")
            os.close(fd)
            shutil.copyfile(path, copy)
            return copy
        except OSError as e:
            logging.debug(f"Could not copy the unlock photo: {e}")
            return None

    def _nuki_unlock_worker(self, name: str, faces=None, media_path=None, manual: bool = False):
        try:
            started = time.time()
            meanwhile = getattr(self, "_opened_by_someone_else_meanwhile", None)
            if not manual and meanwhile is not None and meanwhile(name):
                return
            logging.info(f"{self.log_prefix} Nuki opening timing: log check took {time.time() - started:.1f}s")
            handed_off = self._nuki_unlock_report(name, faces, media_path, manual)
            logging.info(f"{self.log_prefix} Nuki opening timing: whole opening took {time.time() - started:.1f}s")
        finally:
            self._door_busy.release()
            if media_path and os.path.basename(media_path).startswith("unlock_") and not handed_off:
                try:
                    os.remove(media_path)
                except OSError:
                    pass

    def _nuki_unlock_report(self, name: str, faces=None, media_path=None, manual: bool = False):
        activity = getattr(self, "nuki_activity", None)
        lock_log = activity.result_since if activity is not None else None
        command_result = activity.command_result_since if activity is not None else None
        cfg = getattr(self, "runtime_config", None)
        confirm = float(cfg.get("face_unlock.confirm_seconds", 25.0)) if cfg is not None else 25.0
        self._note_own_unlock_command()
        called = time.time()
        opened, detail = ha_unlock(
            self.ha_url, self.ha_token, self.nuki_entity_id, lock_log=lock_log, command_result=command_result,
            settle_seconds=confirm,
        )
        if not opened and detail.startswith("open_refused:busy"):
            # The lock was talking to a phone and turned the command away; it
            # is free a moment later and nobody is told about a miss yet.
            logging.info(f"{self.log_prefix} Nuki busy, retrying the opening for '{name}'")
            time.sleep(FACE_UNLOCK_BUSY_RETRY_SECONDS)
            self._note_own_unlock_command()
            opened, detail = ha_unlock(
                self.ha_url, self.ha_token, self.nuki_entity_id, lock_log=lock_log, command_result=command_result,
                settle_seconds=confirm,
            )
        publish = getattr(getattr(self, "mqtt_client", None), "publish_nuki_action", None)
        if (
            not opened
            and detail.startswith(("state_before_open_failed", "service_call_failed"))
            and publish is not None
            and command_result is not None
        ):
            # Home Assistant is down or refused the call (restart, update,
            # expired token), not the lock: Nuki Hub can still be told directly.
            logging.warning(f"{self.log_prefix} HA unreachable ({detail}), unlatching through Nuki Hub directly")
            self._note_own_unlock_command()
            opened, detail = mqtt_unlatch(publish, command_result, settle_seconds=confirm)
        # The door's own time; "whole opening took" also counts the Telegram photo.
        answered = time.time() - called
        logging.info(f"{self.log_prefix} Nuki opening timing: lock answered after {answered:.1f}s ({detail})")
        if opened:
            logging.info(f"{self.log_prefix} Nuki opening confirmed for '{name}' ({detail})")
            # The value is the lock's answer time, for the daily summary. Rows
            # written before 2026-11-03 hold a flat 1.0 there instead.
            self.db.log_event("unlock", name, round(answered, 2))
            _guard_auto_disarm(self, "door unlocked")
            if not manual:
                # Only a face verdict earns the mute; a phone button says
                # nothing about who is walking in behind the opener.
                self._last_face_unlock_confirmed_at = time.time()
                self._last_face_unlock_started_at = called
            if manual:
                # The person who asked is walking in: the face must not open
                # the door behind them again.
                self._last_manual_open_at = time.time()
                self._last_manual_open_by = name
            # More than one face in view is worth a line: the door followed the
            # largest one, and whoever stood beside it got no say.
            if manual:
                text = "Latch opening confirmed ({}).".format(name)
            elif faces and faces > 1:
                text = "Face recognised: {}. Latch opening confirmed ({} faces in view).".format(name, faces)
            else:
                text = "Face recognised: {}. Latch opening confirmed.".format(name)
            # The door is already open: the photo upload (it took 18 s on
            # 2026-11-19, behind clip encoding) must not hold the door lock or
            # this worker. The upload runs on its own thread, which then also
            # removes the temporary unlock photo.
            _send_opening_notice_async(self.notifier, self.log_prefix, text, media_path)
            return True
        else:
            # Never report an unlock that HA did not confirm: an expired token
            # or a dead Nuki bridge looks like success to a fire-and-forget POST.
            logging.error(f"{self.log_prefix} Nuki opening for '{name}' NOT CONFIRMED: {detail}")
            self.db.log_event("unlock_failed", name, 0.0)
            if not manual:
                self._allow_face_unlock_retry()
            if manual:
                text = "Latch opening NOT confirmed, requested by {} ({})".format(name, detail)
            else:
                text = "Latch opening NOT confirmed for {} ({})".format(name, detail)
            self.notifier.send_telegram(
                text,
                media_path=media_path,
                bypass_cooldown=True,
                critical=True,
            )

    def _note_stranger_verdicts(self, *results) -> None:
        for result in results:
            if result is not None and getattr(result, "outcome", None) is FaceOutcome.STRANGER:
                self._last_stranger_at = time.time()

    def _suppress_after_unlock_active(self) -> bool:
        """True while a confirmed resident opening still mutes person alerts.

        A stranger outcome at or after the opening ends the mute at once, so
        someone tailgating the resident in is still reported.
        """
        window = float(self.runtime_config.get("occupant_suppress_after_unlock_seconds", 120.0) or 0.0)
        opened_at = getattr(self, "_last_face_unlock_confirmed_at", 0.0)
        if window <= 0 or opened_at <= 0:
            return False
        if time.time() - opened_at > window:
            return False
        # Strangers seen while the lock was still confirming count too.
        started_at = getattr(self, "_last_face_unlock_started_at", opened_at)
        return getattr(self, "_last_stranger_at", 0.0) < started_at

    def _note_own_unlock_command(self):
        with self._own_unlock_commands_lock:
            self._own_unlock_commands.append(time.time())

    def _record_lock_action(self, who, action, trigger, at, own):
        """Keep a record of every lock action the lock's own log shows, who
        or what caused it included (a phone's geofence, a button, auto-lock,
        Home Assistant). Nothing is announced: this is history, so that "did
        it lock when I left?" has an answer. A12's own `/za` shows here too,
        under the Nuki Hub name."""
        when = datetime.fromtimestamp(at).strftime("%H:%M:%S")
        logging.info(
            f"{self.log_prefix} Nuki log: {action} by '{who}' trigger={trigger or '-'} at {when}"
        )
        label = f"{who} ({trigger})" if trigger else who
        self.db.log_event("lock_seen", label, 1.0)

    def _announce_lock_opening(self, who, action, at, own):
        """Tell Telegram about a door opening nobody here asked for. Home
        Assistant buttons and automations unlock through Nuki Hub, so their
        entries carry the same name as A12's own; those A12 did not command
        itself are the news. Phones and the like are not announced."""
        # Any confirmed recent opening (phone, keypad, fob, HA) means somebody
        # authorised is at the door.
        _guard_auto_disarm(self, "door unlocked")
        if not own:
            return
        with self._own_unlock_commands_lock:
            commands = list(self._own_unlock_commands)
        deltas = ", ".join(f"{at - sent:+.0f}s" for sent in commands[-3:]) or "none"
        offset = getattr(getattr(self, "nuki_activity", None), "clock_offset", None)
        if any(-OWN_COMMAND_LOG_LEAD_SECONDS <= at - sent <= OWN_COMMAND_LOG_LAG_SECONDS for sent in commands):
            return
        if any(0.0 <= time.time() - sent <= OWN_COMMAND_RECENT_SECONDS for sent in commands):
            logging.info(
                f"{self.log_prefix} Lock log opening by '{who}' counted as A12's own: entry minus own "
                f"command [{deltas}], lock clock offset {offset}"
            )
            return
        logging.info(
            f"{self.log_prefix} Opening by '{who}' not matched to an own command: entry minus own "
            f"command [{deltas}], lock clock offset {offset}"
        )
        when = datetime.fromtimestamp(at).strftime("%H:%M:%S")
        logging.info(f"{self.log_prefix} Door opened from Home Assistant at {when} ({action})")
        self.db.log_event("unlock_external", who, 1.0)
        self.notifier.send_telegram(
            f"Door opened from Home Assistant ({when}).", bypass_cooldown=True, critical=True,
        )

    def _trigger_nuki_lock(self, name: str = "Telegram Admin"):
        """Lock the door without holding up caller or frame processing."""
        if not self._door_busy.acquire(blocking=False):
            logging.info(f"{self.log_prefix} Nuki locking for '{name}' skipped: door action in progress")
            return False
        try:
            threading.Thread(
                target=self._nuki_lock_worker,
                args=(name,),
                daemon=True,
            ).start()
        except BaseException:
            self._door_busy.release()
            raise
        return True

    def _nuki_lock_worker(self, name: str):
        try:
            self._nuki_lock_report(name)
        finally:
            self._door_busy.release()

    def _nuki_lock_report(self, name: str):
        locked, detail = ha_lock(self.ha_url, self.ha_token, self.nuki_entity_id)
        if locked:
            logging.info(f"{self.log_prefix} Nuki locking confirmed for '{name}' ({detail})")
            self.db.log_event("lock", name, 1.0)
            self.notifier.send_telegram(
                f"🔒 Door locked ({name}).", bypass_cooldown=True, critical=True,
            )
        else:
            logging.error(f"{self.log_prefix} Nuki locking for '{name}' NOT CONFIRMED: {detail}")
            self.db.log_event("lock_failed", name, 0.0)
            self.notifier.send_telegram(
                f"⚠️ Door locking NOT confirmed for {name} ({detail})",
                bypass_cooldown=True,
                critical=True,
            )

    def _face_unlock_window(self):
        """The confirmation window for the current face_unlock.* settings.

        Rebuilt when a setting changes at runtime (MQTT can change them), so a
        new threshold applies at once and old confirmations made under the old
        one do not carry over. An invalid setting leaves no window, and no
        window means the door never opens from a face.
        """
        cfg = self.runtime_config

        def as_tuple(value):
            # A runtime (MQTT) set can deliver "a,b" where a list is expected;
            # tuple("alice") would be five one-letter names.
            if isinstance(value, str):
                value = value.split(",")
            return tuple(str(v).strip() for v in (value or []) if str(v).strip())

        settings = (
            as_tuple(cfg.get("face_unlock.names", [])),
            cfg.get("face_unlock.min_score", 0.60),
            cfg.get("face_unlock.confirmations", 2),
            cfg.get("face_unlock.window_seconds", 10.0),
            cfg.get("face_unlock.min_face_size", 60.0),
            cfg.get("face_unlock.min_sharpness", 0.0),
            cfg.get("face_unlock.min_visible_fraction", 0.9),
            cfg.get("face_unlock.liveness_min_parallax", 0.06),
            cfg.get("face_unlock.min_look_seconds", 1.0),
            cfg.get("face_unlock.look_gap_seconds", 1.5),
            cfg.get("face_unlock.frontal_min_eye_ratio", 0.35),
            cfg.get("face_unlock.frontal_max_nose_offset", 0.30),
            cfg.get("face_unlock.presence_entity", "") or "",
            as_tuple(cfg.get("face_unlock.presence_states", ["home"])),
            getattr(self, "ha_url", ""),
            getattr(self, "ha_token", ""),
        )
        if settings == getattr(self, "_face_unlock_settings", None):
            return self.face_window
        self._face_unlock_settings = settings
        (names, min_score, confirmations, seconds, min_size, min_sharpness,
         min_visible, min_parallax, min_look, look_gap, min_eye_ratio, max_nose_offset,
         presence_entity, presence_states, ha_url, ha_token) = settings
        try:
            self.face_window = FaceUnlockWindow(
                allowed_names=names,
                min_score=float(min_score),
                confirmations=int(confirmations),
                seconds=float(seconds),
                liveness_policy=LivenessPolicy(min_parallax=float(min_parallax)),
                min_look_seconds=float(min_look),
                look_gap_seconds=float(look_gap),
                min_eye_ratio=float(min_eye_ratio),
                max_nose_offset=float(max_nose_offset),
            )
            self.face_quality_policy = QualityPolicy(
                min_size=float(min_size),
                min_sharpness=float(min_sharpness),
                min_visible_fraction=float(min_visible),
            )
        except (TypeError, ValueError) as e:
            logging.error(f"{self.log_prefix} Face unlock settings invalid, unlock off: {e}")
            self.face_window = None
            self.face_quality_policy = None
        self.presence_gate = (
            PresenceGate(ha_url, ha_token, presence_entity, presence_states)
            if str(presence_entity).strip() else None
        )
        return self.face_window

    @staticmethod
    def _pose_text(pose) -> str:
        """eyes=eye distance/face width, nose=offset from the eye midpoint."""
        if pose is None:
            return "-"
        return f"eyes{pose.eye_ratio:.2f}/nose{pose.nose_offset:+.2f}"

    def _record_shadow_unlock(self, window, check, now, track_id, quality_ok, allowed) -> None:
        """Run a looser threshold alongside the real one, log only.

        A lower `face_unlock.min_score` is a security decision; this gathers
        the evidence for it (would it have opened, and for whom) without ever
        touching the lock. 0 turns it off.
        """
        shadow = float(self.runtime_config.get("face_unlock.shadow_min_score", 0.0) or 0.0)
        if not 0.0 < shadow < window.min_score:
            return
        key = (id(window), shadow)
        if getattr(self, "_shadow_key", None) != key:
            self._shadow_key = key
            self._shadow_window = FaceUnlockWindow(
                allowed_names=window.allowed_names,
                min_score=shadow,
                confirmations=window.confirmations,
                seconds=window.seconds,
                liveness_policy=window.liveness_policy,
                min_look_seconds=window.min_look_seconds,
                look_gap_seconds=window.look_gap_seconds,
                min_eye_ratio=window.min_eye_ratio,
                max_nose_offset=window.max_nose_offset,
            )
        opened, _reason = self._shadow_window.record(
            check, at=now, track_id=track_id, quality_ok=quality_ok, face_row=check.face_row,
        )
        if opened and not allowed:
            score = self._shadow_window.confirmed_score
            logging.info(
                f"{self.log_prefix} Face unlock SHADOW: min_score {shadow:.2f} would open "
                f"for '{check.lead_name}' (weakest {score:.3f}); real rule {window.min_score:.2f} did not"
            )
            self.db.log_event("unlock_shadow", check.lead_name, float(score))

    def _recent_external_opening(self, now):
        """(time, who) when the door was opened other than by a face within
        face_unlock.skip_after_external_open_seconds: by a phone or anyone else
        in the lock's log, or by a Telegram opening through A12 itself."""
        within = float(self.runtime_config.get("face_unlock.skip_after_external_open_seconds", 300.0))
        if within <= 0:
            return None
        manual_at = getattr(self, "_last_manual_open_at", 0.0)
        if manual_at and 0 <= now - manual_at <= within:
            return manual_at, getattr(self, "_last_manual_open_by", "Telegram")
        activity = getattr(self, "nuki_activity", None)
        if activity is None:
            return None
        return activity.recent_opening(now, within)

    def _query_lock_log(self, now, force=False):
        """Have Nuki Hub fetch the lock's log, at most every 20 s unless forced:
        a phone opening reaches A12 only through it."""
        query = getattr(getattr(self, "mqtt_client", None), "query_nuki_lock", None)
        if query is None or getattr(self, "nuki_activity", None) is None:
            return False
        if not force and now - getattr(self, "_last_lock_query_at", 0.0) < 20.0:
            return False
        self._last_lock_query_at = now
        return bool(query())

    def _opened_by_someone_else_meanwhile(self, name):
        """Before a face opens the door: ask for the lock's log and wait for it
        (face_unlock.external_open_hold_seconds at most). A phone's opening at
        the same moment as the face is otherwise still on its way."""
        if self._recent_external_opening(time.time()) is None:
            hold = float(self.runtime_config.get("face_unlock.external_open_hold_seconds", 5.0))
            activity = getattr(self, "nuki_activity", None)
            asked = time.time()
            fresh = activity is not None and asked - activity.received_at <= LOCK_LOG_FRESH_SECONDS
            if hold > 0 and activity is not None and not fresh and self._query_lock_log(asked, force=True):
                while time.time() - asked < hold and activity.received_at < asked:
                    time.sleep(0.25)
        opened = self._recent_external_opening(time.time())
        if opened is not None:
            logging.info(
                f"{self.log_prefix} Face unlock skipped for '{name}': door opened by "
                f"'{opened[1]}' {time.time() - opened[0]:.0f}s ago"
            )
        return opened is not None

    def _guard_block_face_unlock(self, check, window, now: float) -> None:
        """Log (and, for a resident match, announce once a minute) a blocked unlock."""
        matched = check.is_resident and check.lead_name in window.allowed_names
        logging.info(
            f"{self.log_prefix} Face unlock blocked: guard mode is on "
            f"(lead={check.lead_name or '-'} matched={'yes' if matched else 'no'})"
        )
        if not matched:
            return
        last = getattr(self, "_guard_face_notice_at", None)
        if last is not None and now - last < GUARD_NOTICE_SECONDS:
            return
        self._guard_face_notice_at = now
        text = "Guard mode is on: {} recognised, door not unlocked".format(check.lead_name)

        def run():
            try:
                self.notifier.send_telegram(text, bypass_cooldown=True, critical=True)
            except Exception:
                logging.exception(f"{self.log_prefix} Guard face notice failed")

        threading.Thread(target=run, daemon=True).start()

    def _maybe_unlock_for_face(self, face, check=None) -> None:
        """Open the door for an enrolled resident, or say what it would have done.

        `face` is the episode verdict and is NOT evidence for the lock: it is an
        aggregate handed back on every frame, so feeding it in would count one
        sighting many times. Only `check`, the face check that actually ran on
        this frame (None when none ran), goes into the confirmation window.
        """
        cfg = self.runtime_config
        if not bool(cfg.get("face_unlock.enabled", False)) or check is None:
            return
        window = self._face_unlock_window()
        if window is None:
            return
        now = time.time()
        # Guard mode means nobody is home: a face is not enough to open the door.
        # Fail closed, and tell the chat when the face matched a resident.
        guard = getattr(self, "guard", None)
        if guard is not None and guard.armed:
            self._guard_block_face_unlock(check, window, now)
            return
        # Only on request: have the lock's log fresh by the time a face
        # confirms, in case their phone is opening the door right now. Off by
        # default because the first check of an approach is usually a far or
        # turned face, so the query left 0-3 s before the unlatch, which then
        # waited behind the log read (3-9 s on 2026-10-29). Nuki Hub publishes
        # the log by itself when the lock reports a change. Never once a
        # resident is recognised, so the lock is free for the opening.
        if check.is_resident and check.lead_name in window.allowed_names:
            self._resident_at_door_at = now
        if (
            bool(cfg.get("face_unlock.query_lock_on_approach", False))
            and now - getattr(self, "_resident_at_door_at", 0.0) > RESIDENT_LOCK_QUERY_PAUSE_SECONDS
        ):
            self._query_lock_log(now)
        track_ids = getattr(self, "person_track_ids", None) or {}
        track_id = (
            (getattr(self, "_face_track_id", None) if self._face_track_fresh(now) else None)
            or track_ids.get("pir") or track_ids.get("camera")
        )
        policy = self.face_quality_policy
        # An unmeasured face (no box, no policy) is not a good-quality face.
        quality_ok = policy is not None and not quality_reasons(check.quality, policy)
        allowed, reason = window.record(
            check, at=now, track_id=track_id, quality_ok=quality_ok, face_row=check.face_row,
        )
        # One line per check, every outcome: a failed unlock is otherwise
        # impossible to explain afterwards (which check, what score, which gate).
        lead_score = check.lead_score
        if policy is None:
            quality = "no_policy"
        else:
            quality = ",".join(quality_reasons(check.quality, policy)) or "ok"
        logging.info(
            f"{self.log_prefix} Face check: outcome={getattr(check.outcome, 'value', check.outcome)} "
            f"lead={check.lead_name or '-'} "
            f"score={'-' if lead_score is None else format(lead_score, '.3f')} "
            f"min={window.min_score:.2f} faces={check.faces} track={track_id or '-'} "
            f"quality={quality} "
            f"landmarks={'yes' if check.face_row is not None else 'no'} "
            f"pose={self._pose_text(window.pose)} "
            f"look={window.look_seconds:.1f}/{window.min_look_seconds:.1f}s "
            f"-> {reason} ({len(window.hits)}/{window.confirmations})"
            f"{self._arc_text()}"
        )
        self._record_shadow_unlock(window, check, now, track_id, quality_ok, allowed)
        if not allowed:
            return
        name, score, look = check.lead_name, window.confirmed_score, window.look_seconds
        if now - self._last_face_unlock_at < float(cfg.get("face_unlock.cooldown_seconds", 60.0)):
            logging.debug(f"{self.log_prefix} Face unlock for '{name}' within cooldown")
            return
        opened = self._recent_external_opening(now)
        if opened is not None:
            # Counts as this visit's opening: the cooldown keeps the rest of
            # the walk-in from repeating the line on every confirmation.
            self._last_face_unlock_at = now
            logging.info(
                f"{self.log_prefix} Face unlock skipped for '{name}': door opened by "
                f"'{opened[1]}' {now - opened[0]:.0f}s ago"
            )
            return
        gate = getattr(self, "presence_gate", None)
        if gate is not None:
            present, presence_reason = gate.allows()
            if not present:
                logging.info(f"{self.log_prefix} Face unlock denied for '{name}': {presence_reason}")
                return
        self._last_face_unlock_at = now
        faces = check.faces or 1
        if cfg.get("face_unlock.dry_run", True):
            logging.info(
                f"{self.log_prefix} Face unlock DRY RUN: would open for "
                f"'{name}' (score {score:.3f}, looked {look:.1f}s, faces in view: {faces})"
            )
            self.db.log_event("unlock_dry_run", name, float(score))
            self.notifier.send_telegram(
                "DRY RUN: would unlock for {} (score {}, faces in view: {})".format(
                    name, f"{score:.2f}", faces
                ),
                media_path=self._fresh_face_crop_path(),
                bypass_cooldown=True,
                critical=True,
            )
            return
        logging.info(
            f"{self.log_prefix} Face unlock confirmed for '{name}' (score {score:.3f}, looked {look:.1f}s)"
        )
        self._trigger_nuki_unlock(name, faces)

    def _caption(self, template: str, value) -> str:
        """Render one piece of a clip caption in the operator's language.

        Captions are built by concatenation — "Person detected (Video)", then
        " (Alice)", then " - local MP4 saved" — so the finished sentence is
        never a catalogue key and cannot be translated on the way out like a
        standalone alert. Each piece is rendered as it is added instead.
        """
        language = getattr(self.notifier, "language", None)
        return translate(template, language() if language else "cz").format(value)

    def _label_name(self, label: str) -> str:
        """A detection label in the operator's language ("Person" -> "Osoba")."""
        language = getattr(self.notifier, "language", None)
        return translate(LABEL_NAMES.get(label, label.title()), language() if language else "cz")

    def _telegram_message(self, message: str) -> str:
        if self.telegram_label:
            return f"{self.telegram_label}: {message}"
        return message

    def _media_name(self, label: str, timestamp: str, suffix: str) -> str:
        return f"{self.camera_id}_{label}_{timestamp}{suffix}"

    def _send_recovery_snapshot(self, frame) -> None:
        try:
            tmp_path = os.path.join(self.screenshot_folder, f"{self.camera_id}_recovery.jpg")
            cv2.imwrite(tmp_path, frame)
            self.notifier.send_telegram(
                self._telegram_message("Camera view after recovery:"), media_path=tmp_path, bypass_cooldown=True
            )
        except Exception as e:
            logging.warning(f"{self.log_prefix} Recovery snapshot failed: {e}")

    def configure_frame_health_watchdog(self, runtime_config) -> None:
        """Read every frame-health knob and reset its counters.

        Split out of __init__ so the wiring is reachable without building the
        whole pipeline (__init__ starts threads and creates directories). Test
        harnesses call this instead of re-declaring the attribute list by hand,
        so a knob that __init__ forgets can no longer pass the suite.
        """
        self._dark_frame_threshold = int(runtime_config.get("brightness_watchdog_threshold", 30))
        self._dark_consecutive_required = int(runtime_config.get("brightness_watchdog_strikes", 1))
        self._flat_frame_std_threshold = float(runtime_config.get("flat_frame_std_threshold", 1.0))
        self._dark_consecutive_count = 0
        self._frame_fault_log = EpisodeLogGate(interval=900.0)
        self._last_exposure_reset = 0.0
        # Image appearance cannot prove a sensor fault, especially at night, so
        # the only recovery driven from here is a non-disruptive AEC/AGC rewrite.
        self._flat_reconnect_strikes = int(runtime_config.get("flat_frame_reconnect_strikes", 5))
        self._flat_healthy_required = int(runtime_config.get("flat_frame_healthy_required", 10))
        # AEC/AGC rewrite budget. Cheap (two POSTs, no outage) and a no-op on a
        # genuinely dark but healthy scene, so it is safe on ambiguous evidence
        # — unlike the reboot ladder this replaced.
        self._flat_max_unwedge_attempts = int(
            runtime_config.get("flat_frame_max_unwedge_attempts", 3)
        )
        self._flat_unwedge_cooldown = float(
            runtime_config.get("flat_frame_unwedge_cooldown", 300)
        )
        self._flat_notify_interval = float(runtime_config.get("flat_frame_notify_interval", 3600))
        # The give-up is the one low-detail message worth sending, and at most
        # once a night. The PIR light closes and reopens an episode every time
        # it switches on and off, so a per-episode latch alone let an evening
        # of light cycles through: 36 give-ups in the week of 2026-09-21.
        self._flat_giveup_notify_interval = float(
            runtime_config.get("flat_frame_giveup_notify_interval", 43200)
        )
        self._last_flat_unwedge = 0.0
        self._flat_consecutive_count = 0
        self._flat_forced_reconnects = 0
        self._flat_nonflat_count = 0
        # A repeated frame is proof of a stopped readout, not ambiguous evidence
        # like uniform pixels, so this ladder may do what the unwedge one must
        # not: reboot. On 2026-09-14 a reboot restored readout and three AEC/AGC
        # rewrites did not.
        self._frozen_strikes = int(runtime_config.get("frozen_frame_strikes", 3))
        self._frozen_max_reboots = int(runtime_config.get("frozen_frame_max_reboots", 3))
        self._frozen_reboot_cooldown = float(
            runtime_config.get("frozen_frame_reboot_cooldown", 120.0)
        )
        self._frozen_consecutive_count = 0
        self._frozen_unwedges_seen = 0
        self._last_frozen_reboot = 0.0
        self._last_health_gray = None

    def configure_stream_freeze_ladder(self, runtime_config) -> None:
        """Read every stream-freeze knob and reset its counters.

        Same contract as configure_frame_health_watchdog(): one place both
        __init__ and the test harnesses call, so a harness cannot keep passing
        against an attribute list production has since changed.
        """
        self._freeze_reboot_after = int(runtime_config.get("stream_freeze_reboot_after", 5))
        self._freeze_max_reboots = int(runtime_config.get("stream_freeze_max_reboots", 3))
        self._freeze_healthy_gap = float(runtime_config.get("stream_freeze_healthy_gap_seconds", 600))
        self._freeze_action_cooldown = float(runtime_config.get("stream_freeze_reboot_cooldown", 120))
        self._freeze_notify_interval = float(runtime_config.get("stream_freeze_notify_interval", 3600))
        self._freeze_consecutive_count = 0
        self._last_freeze_time = 0.0
        self._last_freeze_action = 0.0
        self._freeze_healthy_frames = 0

    def _frame_is_frozen(self, gray) -> bool:
        """Is this heartbeat's frame a byte-for-byte repeat of the previous one?

        Called on every heartbeat, not only flat ones, so the baseline stays the
        most recent frame — comparing against a stale one would eventually call
        a live sensor frozen.
        """
        frozen = frames_are_identical(self._last_health_gray, gray)
        self._last_health_gray = gray
        return frozen

    def _note_flat_frame(self, current_time: float, frozen: bool = False) -> None:
        """Track a uniform frame and route it to the remedy its cause needs.

        ``frozen`` — the frame repeated the previous one exactly — narrows the
        cause but does not settle it. A uniformly clipped frame encodes to
        identical JPEG bytes with the sensor reading out perfectly well:
        measured on 2026-09-15, a camera held in the firmware's NIGHT profile
        (AGC off, because the enclosure seals the lux sensor) served
        min=max=40, std=0.00, byte-identical — and one exposure write turned it
        into std=14.5, min=0, max=188. So the cheap rewrite is spent first, and
        only frames that stay identical *after* it say the readout has stopped.

        Without it, uniform pixels still cannot tell darkness from a fault, so
        that path never reboots. Rewriting the exposure registers costs two HTTP
        writes, no downtime, and is a no-op on a genuinely dark but healthy
        scene — which is what makes it safe on evidence that ambiguous.
        """
        self._refund_failed_reboot()
        if self.shared_state.pop("unwedge_write_failed", False):
            # The write never reached the camera, so it says nothing about the
            # exposure loop. Give the attempt back and report the real problem.
            self.flat_state.refund_unwedge()
            # And give back the frozen ladder's view of it too. That counter is
            # the whole gate on rebooting, and a rewrite that was requested but
            # never delivered is no evidence that the readout has stopped —
            # crediting it reopens the false positive the ordering fix closed.
            self._frozen_unwedges_seen = max(0, self._frozen_unwedges_seen - 1)
            if self.flat_state.should_notify(
                "unwedge_failed", current_time, self._flat_notify_interval
            ):
                self.notifier.send_telegram(
                    self._telegram_message(
                        "Camera image has almost no detail and the exposure rewrite "
                        "could not be applied — the camera is not answering on port 80. "
                        "(rate-limited alert)"
                    ),
                    bypass_cooldown=True,
                )

        self._flat_consecutive_count += 1
        self._flat_nonflat_count = 0
        self._frozen_consecutive_count = (
            self._frozen_consecutive_count + 1 if frozen else 0
        )
        # Ignore brief low-detail blips before opening an episode.
        if self._flat_consecutive_count == self._flat_reconnect_strikes:
            self.flat_state.mark_active()

        # Escalate to a reboot only once the exposure rewrite has actually been
        # spent and the bytes still have not moved. Two HTTP writes and no
        # downtime is the cheaper half of the discriminator; ordering it after
        # the reboot cost a real camera three reboots and a pointless request
        # to pull the plug.
        if (
            self._frozen_consecutive_count >= self._frozen_strikes
            and self._frozen_unwedges_seen > 0
        ):
            self.flat_state.mark_active()
            self._note_frozen_sensor(current_time)
            return

        if self._flat_consecutive_count < self._flat_reconnect_strikes:
            return

        action = aec_unwedge_action(
            self._flat_consecutive_count,
            self._flat_reconnect_strikes,
            self.flat_state.unwedge_count(),
            self._flat_max_unwedge_attempts,
            current_time,
            self._last_flat_unwedge,
            self._flat_unwedge_cooldown,
        )

        if action == "unwedge":
            attempts = self.flat_state.record_unwedge()
            self._last_flat_unwedge = current_time
            logging.warning(
                f"{self.log_prefix} Image has had no detail for "
                f"{self._flat_consecutive_count} checks — rewriting AEC/AGC "
                f"({attempts}/{self._flat_max_unwedge_attempts})"
            )
            self.shared_state["unwedge_camera"] = True
            # Restart the frozen run: only repeats measured AFTER an exposure
            # change are evidence that the readout itself has stopped.
            self._frozen_consecutive_count = 0
            self._frozen_unwedges_seen += 1
            # Silent on purpose: a rewrite that works needs no operator, and
            # one that does not is reported once, by the give-up below.
        elif action == "giveup" and self.flat_state.set_gaveup():
            logging.critical(
                f"{self.log_prefix} Image still has no detail after "
                f"{self._flat_max_unwedge_attempts} AEC/AGC rewrites — "
                "the exposure loop is not the cause"
            )
            if self.flat_state.should_notify(
                "flat_giveup", current_time, self._flat_giveup_notify_interval
            ):
                self.notifier.send_telegram(
                    self._telegram_message(
                        "Camera image still has no detail after repeated exposure "
                        "rewrites. The sensor is still producing new frames, so the "
                        "readout has not stopped — what is left is the scene "
                        "itself: a genuinely dark or featureless view, or a "
                        "blocked lens."
                    ),
                    bypass_cooldown=True,
                )

    def _refund_failed_reboot(self) -> None:
        """Credit back a reboot request that never reached the camera.

        The cooldown is deliberately NOT refunded: an unreachable camera should
        not be hammered every heartbeat, and the budget is the thing that must
        only count what happened.
        """
        who = self.shared_state.pop("reboot_failed", None)
        if not who:
            return
        # Resolved lazily: touching the other ladder's state here would drag it
        # into every call, including paths where it does not exist yet.
        if who == "flat":
            self.flat_state.refund_reboot()
        elif who == "freeze":
            self.freeze_state.refund_reboot()
        else:
            return
        logging.warning(
            f"{self.log_prefix} Camera reboot request never landed — giving the "
            f"attempt back to the {who} ladder rather than spending it"
        )

    def _note_frozen_sensor(self, current_time: float) -> None:
        """A repeated frame means the readout stopped; reboot to restart it.

        Unlike uniform pixels this is not ambiguous, which is what allows a
        reboot here after commit 099fa12 removed reboots from the flat path.
        The budget is persisted so a crash-looping A12 cannot reboot the camera
        all night.
        """
        action = flat_recovery_action(
            self._frozen_consecutive_count,
            self._frozen_strikes,
            0,
            self.flat_state.reboot_count(),
            0,
            self._frozen_max_reboots,
            current_time,
            self._last_frozen_reboot,
            self._frozen_reboot_cooldown,
        )

        if action == "reboot":
            reboots_used = self.flat_state.record_reboot()
            self._last_frozen_reboot = current_time
            logging.warning(
                f"{self.log_prefix} Camera has repeated the same frame for "
                f"{self._frozen_consecutive_count} checks — the sensor stopped "
                f"reading out; rebooting camera over LAN "
                f"({reboots_used}/{self._frozen_max_reboots})"
            )
            # Tagged, not just True: two ladders share this flag and keep
            # separate budgets, so a failure report has to say whose it was.
            self.shared_state["reboot_camera"] = "flat"
            # A hung sensor keeps serving valid MJPEG — uniform frames decode
            # fine — so the stream never ends on its own, and __main__ only
            # drains `reboot_camera` after `process_stream()` returns. Without
            # this the budget is spent and the camera is never rebooted.
            self.shared_state["force_stream_reconnect"] = True
            if self.flat_state.should_notify(
                "frozen_alert", current_time, self._flat_notify_interval
            ):
                self.notifier.send_telegram(
                    self._telegram_message(
                        "Camera is sending the same frame over and over — the "
                        "sensor has stopped reading out (this is not darkness). "
                        "Rebooting it over the LAN. (rate-limited alert)"
                    ),
                    bypass_cooldown=True,
                )
        elif action == "giveup" and self.flat_state.set_gaveup("gaveup_frozen"):
            logging.critical(
                f"{self.log_prefix} Sensor still repeating the same frame after "
                f"{self._frozen_max_reboots} reboots — needs a power cycle"
            )
            self.notifier.send_telegram(
                self._telegram_message(
                    "Camera sensor is still repeating the same frame after "
                    f"{self._frozen_max_reboots} reboots. A soft restart cannot "
                    "clear it — the camera needs a physical power cycle."
                ),
                critical=True,
            )

    def _flat_ladder_note_nonflat(self, current_time: float) -> None:
        """End the low-detail episode only after sustained textured images."""
        self._flat_nonflat_count += 1
        if self._flat_nonflat_count < self._flat_healthy_required:
            return

        self._flat_forced_reconnects = 0

        # Only a reboot is news when it ends. An exposure-only episode ends
        # every time the PIR light comes on, and "healthy again" then just
        # says somebody walked in — which the person alert already said.
        rebooted = self.flat_state.reboot_count() > 0
        if self.flat_state.clear() and rebooted and self.flat_state.should_notify(
            "recovered", current_time, self._flat_notify_interval
        ):
            self.notifier.send_telegram(
                self._telegram_message("Stream recovered — frames are healthy again."),
                bypass_cooldown=True,
            )

    def _note_stream_frame_health(self, healthy: bool, now: float) -> None:
        """Only sustained healthy images can end a stream-freeze episode."""
        if not healthy:
            self._freeze_healthy_frames = 0
            return
        self._freeze_healthy_frames += 1
        if (self._freeze_healthy_frames < self._flat_healthy_required
                or now - self._last_freeze_time < self._freeze_healthy_gap):
            return
        self._freeze_consecutive_count = 0
        if self.freeze_state.clear() and self.freeze_state.should_notify(
            "recovered", now, self._freeze_notify_interval
        ):
            self.notifier.send_telegram(
                self._telegram_message("Stream stable again; sustained healthy frames confirmed."),
                bypass_cooldown=True,
            )

    def note_stream_freeze(self, reason: str) -> None:
        """Register a "frozen"/"stream_ended" stream break; reboot the camera
        over LAN if they keep recurring without a healthy gap between them.

        Called once per break from the __main__ reconnect loop, after the
        stream teardown already happened — so unlike the flat-frame ladder
        this never itself tears down a live connection, it only escalates to
        ``shared_state["reboot_camera"]`` for __main__ to act on before its
        next ``get_stream()`` call.
        """
        self._refund_failed_reboot()
        now = time.time()
        if now - self._last_freeze_time >= self._freeze_healthy_gap:
            self._freeze_consecutive_count = 0
        self._freeze_healthy_frames = 0
        self._last_freeze_time = now
        self._freeze_consecutive_count += 1

        if self._freeze_consecutive_count == self._freeze_reboot_after:
            self.freeze_state.mark_active()

        action = flat_recovery_action(
            self._freeze_consecutive_count, self._freeze_reboot_after,
            0, self.freeze_state.reboot_count(), 0, self._freeze_max_reboots,
            now, self._last_freeze_action, self._freeze_action_cooldown,
        )
        if action == "reboot":
            reboots_used = self.freeze_state.record_reboot()
            logging.critical(
                f"{self.log_prefix} Stream froze {self._freeze_consecutive_count}x "
                f"({reason}) without a healthy gap — rebooting camera over LAN "
                f"({reboots_used}/{self._freeze_max_reboots})"
            )
            self.shared_state["reboot_camera"] = "freeze"
            self._last_freeze_action = now
            self._freeze_consecutive_count = 0
            if self.freeze_state.should_notify("freeze_reboot", now, self._freeze_notify_interval):
                self.notifier.send_telegram(
                    self._telegram_message(
                        "Camera stream keeps freezing — rebooting it over the LAN"
                        " to recover. (rate-limited alert)"
                    ),
                    bypass_cooldown=True,
                )
        elif action == "giveup" and self.freeze_state.set_gaveup():
            logging.critical(
                f"{self.log_prefix} Stream freezes survived {self._freeze_max_reboots} "
                "camera reboots — giving up, hardware needs a manual look"
            )
            self.notifier.send_telegram(
                self._telegram_message(
                    "Camera keeps freezing even after repeated reboots — needs a manual look."
                ),
                critical=True,
            )

    def process_frame(self, frame) -> None:
        """Main per-frame processing callback."""
        if not self.running:
            return

        self.latest_frame = frame

        if self.shared_state.pop("send_recovery_snapshot", False):
            self._send_recovery_snapshot(frame)

        self.frame_count += 1
        self.shared_state["last_frame"] = time.time()

        current_time = time.time()
        self._guard_poll_presence(current_time)

        # Heartbeat logging
        if current_time - self.last_heartbeat > self.heartbeat_interval:
            # Close a face episode that has gone quiet, so the row carries the
            # time the visit actually ended. Waiting for the next occurrence to
            # recycle the episode would stamp last night's visitor with this
            # morning's timestamp and land them in the wrong daily summary.
            if current_time - self._last_face_check_at >= self._face_episode_gap:
                self.close_face_episode(reason="quiet")
            elapsed = current_time - self.last_heartbeat
            fps = self.frame_count / elapsed if elapsed > 0 else 0
            if fps > 1:
                self.stream_fps = round(fps)
            rssi = self.status_monitor.current_rssi if self.status_monitor else 0
            pipeline_state = self.shared_state.get("pipeline_state", "unknown")
            decode_fps = int(self.shared_state.get("stream_decode_fps", 0))
            logging.info(
                f"{self.log_prefix} Stream active | state={pipeline_state} | FPS: {fps:.1f} "
                f"| target_decode_fps={decode_fps} | Frames: {self.frame_count} "
                f"| buffer={len(self.frame_buffer)} | queue={self.notification_queue.qsize()} "
                f"| RSSI: {rssi}dBm"
            )
            self.mqtt_client.publish("camera/status/pipeline_state", pipeline_state, retain=True)
            self.mqtt_client.publish("camera/status/stream_fps", f"{fps:.1f}")
            self.mqtt_client.publish("camera/status/decode_fps_target", str(decode_fps), retain=True)
            self.mqtt_client.publish("camera/status/frame_buffer_len", str(len(self.frame_buffer)))
            self.mqtt_client.publish("camera/status/notification_queue", str(self.notification_queue.qsize()))
            self.last_heartbeat = current_time
            self.frame_count = 0

            # Observe image quality independently of camera-setting callbacks.
            gray = cv2.cvtColor(cv2.resize(frame, (160, 120)), cv2.COLOR_BGR2GRAY)
            brightness = float(np.mean(gray))
            flatness = float(np.std(gray))
            # Every heartbeat, not only the flat ones, so the baseline this
            # compares against is always the previous frame.
            frozen = self._frame_is_frozen(gray)
            self.shared_state["last_frame_brightness"] = brightness
            frame_fault = classify_frame_health(
                brightness, flatness, self._dark_frame_threshold, self._flat_frame_std_threshold
            )
            self._note_stream_frame_health(frame_fault is None, current_time)
            if frame_fault:
                self._dark_consecutive_count += 1
                logged = self._frame_fault_log.note()
                if logged is not None:
                    count, elapsed = logged
                    since = (
                        f", {count} checks over {EpisodeLogGate.describe(elapsed)} so far"
                        if count > 1 else ""
                    )
                    logging.warning(
                        f"{self.log_prefix} {frame_fault.capitalize()} frame detected"
                        f" (brightness={brightness:.1f}, std={flatness:.1f},"
                        f" strike {self._dark_consecutive_count}/{self._dark_consecutive_required}"
                        f"{since})"
                    )
                # Both black and gray uniform frames can be legitimate low-light
                # images. Report their appearance without diagnosing a hang.
                route = route_low_detail_frame(
                    frame_fault, flatness, self._flat_frame_std_threshold
                )
                if route == "unwedge":
                    self._note_flat_frame(current_time, frozen=frozen)
                elif route == "healthy":
                    # Texture ends the low-detail episode even on a dark night.
                    self._flat_consecutive_count = 0
                    self._flat_ladder_note_nonflat(current_time)
                # route == "hold": an unlit room. Logged above, acted on nowhere.
            else:
                ended = self._frame_fault_log.recover()
                if ended is not None:
                    logging.info(
                        f"{self.log_prefix} Frame back to normal after {ended[0]} low-quality"
                        f" checks over {EpisodeLogGate.describe(ended[1])}"
                    )
                self._dark_consecutive_count = 0
                self._flat_consecutive_count = 0
                self._flat_ladder_note_nonflat(current_time)

        # Motion detection
        # Primary: OpenCV frame differencing (disabled when motion.threshold=0)
        motion_enabled = self.runtime_config.get("motion.threshold", 50) > 0
        motion_detected = self.detector.detect_motion(frame) if motion_enabled else False
        # Secondary: ESP32 firmware motion signal received via MQTT (esp32cam/<device>/motion).
        # Uses a 3-second sticky window — camera publishes OFF every 500ms between checks,
        # so a boolean flag would reset before A12 processes the next frame.
        esp32_motion_window = 3.0
        esp32_motion_detected = (
            time.time() - float(self.shared_state.get("last_esp32_motion", 0.0)) < esp32_motion_window
        )
        if esp32_motion_detected:
            motion_detected = True

        if motion_detected:
            self.mqtt_client.publish("motion", "ON")
            with self._counter_lock:
                self.motion_frame_counter += 1
                counter_val = self.motion_frame_counter
        else:
            self.mqtt_client.publish("motion", "OFF")
            # Motion ended: the next episode counts from 1 again.
            self.motion_frame_counter = 0
            counter_val = 0

        # Decide whether to run YOLO
        run_yolo = False
        yolo_reason = ""
        trigger_source = ""

        if self.force_yolo_event.is_set():
            source = self.shared_state.get("external_yolo_source", "external_trigger")
            logging.info(f"Forced YOLO check ({source})!")
            run_yolo = True
            yolo_reason = "external_trigger"
            trigger_source = str(source)
            self.last_external_yolo = current_time
            self.force_yolo_event.clear()
        elif self._external_yolo_window_open(current_time):
            if current_time - self.last_external_yolo >= self.external_yolo_interval:
                source = self.shared_state.get("external_yolo_source", "external_trigger")
                logging.info(
                    "External trigger YOLO window active "
                    f"({source}, interval={self.external_yolo_interval:.1f}s)"
                )
                run_yolo = True
                yolo_reason = "external_trigger_window"
                trigger_source = str(source)
                self.last_external_yolo = current_time
        elif motion_detected and counter_val % self.yolo_check_interval == 0:
            run_yolo = True
            yolo_reason = "motion_detected"
            trigger_source = yolo_reason
        elif (current_time - self.last_periodic_yolo) > self.periodic_yolo_interval:
            logging.info(f"Periodic YOLO check (no motion for {self.periodic_yolo_interval}s)")
            run_yolo = True
            yolo_reason = "periodic"
            trigger_source = yolo_reason
            self.last_periodic_yolo = current_time

        self._note_sharp_frame(frame, current_time)
        self._buffer_clip_frame_if_needed(frame, current_time)
        self._handle_pir_recording(frame, current_time)

        if not run_yolo:
            # Between 2-second YOLO cycles, if someone is actively in the doorway
            # (PIR active) and a person box was recently established, run the cheap
            # face check on intermediate frames at `_face_min_check_interval` (0.5s).
            # This allows 2-confirmation face unlock in 1.0s instead of 4-6s.
            if (
                getattr(self, "groq_vision", None) is None
                and getattr(self, "runtime_config", {}).get("face_recognition", {}).get("enabled", False)
                and self._pir_window_active(current_time)
                and getattr(self.detector, "last_person_box", None) is not None
                and current_time - self._last_face_check_at >= self._face_min_check_interval
                and self._face_track_fresh(current_time)
            ):
                face, check = self._face_check(frame)
                self._maybe_unlock_for_face(face, check)
            return

        # YOLO inference
        all_detections = self._run_inference(frame)

        person_candidates = [(label, confidence) for label, confidence in all_detections if label == "person"]
        is_pir_triggered = yolo_reason.startswith("external_trigger")
        detection_profile = "pir" if is_pir_triggered else "camera"
        notify_confidence = (
            self.pir_person_notify_confidence
            if is_pir_triggered
            else self.person_notify_confidence
        )
        confirmations_required = (
            self.pir_person_confirmations_required
            if is_pir_triggered
            else self.person_confirmations_required
        )
        person_detections = [
            (label, confidence)
            for label, confidence in person_candidates
            if confidence >= notify_confidence
        ]
        animal_detections = [
            (label, confidence) for label, confidence in all_detections if label != "person"
        ]

        person_found = len(person_detections) > 0
        max_person_confidence = max((c for _label, c in person_candidates), default=0.0)
        candidate_label = "person" if person_candidates else ""
        yolo_confidence_threshold = float(
            self.runtime_config.get("yolo.confidence_threshold", notify_confidence)
        )
        audit_context = self._build_audit_context(
            trigger_source=trigger_source or yolo_reason,
            candidate_label=candidate_label,
            candidate_confidence=max_person_confidence if person_candidates else None,
            yolo_confidence_threshold=yolo_confidence_threshold,
            notify_confidence=notify_confidence,
            confirmations_required=confirmations_required,
        )
        logging.info(
            "YOLO calibration: profile=%s reason=%s candidate=%.3f notify_threshold=%.3f accepted=%s",
            detection_profile, yolo_reason, max_person_confidence, notify_confidence, person_found,
        )
        # The lock has its own, looser idea of "somebody is there": a 0.5 box
        # is not worth an alert, but it is still a person whose face can be
        # checked, and the face match is the identity gate anyway.
        if self._update_face_track(current_time, max_person_confidence) and not person_found:
            if self.groq_vision is None and self.runtime_config.get("face_recognition", {}).get("enabled", False):
                face, check = self._face_check(frame)
                self._maybe_unlock_for_face(face, check)
        if person_candidates and not person_found:
            max_conf = max(c for _l, c in person_candidates)
            logging.info(
                "Person candidate below notify threshold: "
                f"{max_conf:.2f} < {notify_confidence:.2f} "
                f"(profile={detection_profile}, reason={yolo_reason})"
            )

        if person_found:
            candidate_box = getattr(self.detector, "last_person_box", None)
            prior_box = self.person_confirmation_boxes[detection_profile]
            prior_seen = self.person_confirmation_seen_at[detection_profile]
            overlap = box_iou(prior_box, candidate_box)
            if self.person_confirmation_streaks[detection_profile] and (
                current_time - prior_seen > self.person_confirmation_max_gap
                or (overlap is not None and overlap < self.person_confirmation_iou)
            ):
                logging.info(
                    "Person confirmation reset: gap=%.1fs iou=%s",
                    current_time - prior_seen,
                    "none" if overlap is None else f"{overlap:.2f}",
                )
                self.person_confirmation_streaks[detection_profile] = 0
            if getattr(self, "person_track_ids", None) is not None and (
                self.person_confirmation_streaks[detection_profile] == 0
                or self.person_track_ids.get(detection_profile) is None
            ):
                self.person_track_ids[detection_profile] = f"{detection_profile}_{int(current_time * 1000)}"
            self.person_confirmation_streaks[detection_profile] += 1
            self.person_confirmation_boxes[detection_profile] = candidate_box
            self.person_confirmation_seen_at[detection_profile] = current_time
            confirmation_streak = self.person_confirmation_streaks[detection_profile]
            other_profile = "camera" if detection_profile == "pir" else "pir"
            self.person_confirmation_streaks[other_profile] = 0
            if getattr(self, "person_track_ids", None) is not None:
                self.person_track_ids[other_profile] = None
            if confirmation_streak < confirmations_required:
                max_conf = max(c for _l, c in person_detections)
                logging.info(
                    "Person candidate held for confirmation "
                    f"({confirmation_streak}/{confirmations_required}, "
                    f"confidence={max_conf:.2f}, profile={detection_profile}, "
                    f"reason={yolo_reason})"
                )
                person_found = False
                person_detections = []
        else:
            self.person_confirmation_streaks[detection_profile] = 0
            self.person_confirmation_boxes[detection_profile] = None
            self.person_confirmation_seen_at[detection_profile] = 0.0
            if getattr(self, "person_track_ids", None) is not None:
                self.person_track_ids[detection_profile] = None
        if not person_candidates:
            self._log_decision_audit(
                audit_context, 0, None, None, None, "no_person_candidate",
                frame=frame,
            )
        elif not person_detections:
            outcome = (
                "below_notify_confidence"
                if max_person_confidence < notify_confidence
                else "awaiting_confirmation"
            )
            self._log_decision_audit(
                audit_context,
                self.person_confirmation_streaks[detection_profile],
                None,
                None,
                None,
                outcome,
                frame=frame,
            )


        self.stats.record_motion_event(esp32_motion_detected, motion_detected, person_found)
        self.mqtt_client.publish("person", "ON" if person_found else "OFF")

        if self.runtime_config.get("debug_detection", False):
            logging.debug(f"YOLO: person={person_found}, detections={len(person_detections)}")

        if person_detections:
            self.shared_state["last_person_activity"] = current_time
            self.shared_state["last_event_activity"] = current_time
            confirmation_streak = self.person_confirmation_streaks[detection_profile]
            self._handle_person_detections(
                frame,
                person_detections,
                yolo_reason,
                detection_profile,
                confirmation_streak,
                audit_context,
            )

        if animal_detections:
            self._handle_animal_detections(frame, animal_detections)

    def _run_inference(self, frame):
        """Run the object detector and remember what it cost.

        ScorerStats keeps p50/p95/max in memory and loses them on every
        restart, so a slow spell could never be correlated with the decisions
        it produced. Recorded in a `finally` because a slow *failure* — a
        scorer timing out — is the case worth seeing afterwards.
        """
        started = time.perf_counter()
        try:
            return self.detector.detect_objects(frame)
        finally:
            self._last_inference_seconds = round(time.perf_counter() - started, 4)

    def _build_audit_context(
        self,
        *,
        trigger_source: str,
        candidate_label: str,
        candidate_confidence: float | None,
        yolo_confidence_threshold: float,
        notify_confidence: float,
        confirmations_required: int,
    ) -> dict:
        """Everything about a decision that is fixed the moment YOLO answers.

        Extracted so the wiring is reachable without driving a whole frame
        through the pipeline — the same reason configure_frame_health_watchdog()
        and configure_face_checks() exist.
        """
        return {
            "trigger_source": trigger_source,
            "backend": str(getattr(self.detector, "last_backend", "local")),
            "candidate_label": candidate_label,
            "candidate_confidence": candidate_confidence,
            "yolo_confidence_threshold": yolo_confidence_threshold,
            "notify_confidence_threshold": float(notify_confidence),
            "confirmations_required": confirmations_required,
            "notify_threshold": self.event_notify_threshold,
            "local_record_threshold": self.event_local_record_threshold,
            "inference_seconds": getattr(self, "_last_inference_seconds", None),
        }

    def _log_decision_audit(
        self,
        audit_context: dict,
        confirmation_streak: int,
        sensor_confirmed: bool | None,
        active_sensors: list[str] | None,
        event_score: int | None,
        decision_outcome: str,
        frame=None,
    ) -> int | None:
        """Add the final policy state to one YOLO audit record.

        Returns the audit row id so the caller can attach the media it goes on
        to save.
        """
        audit = dict(audit_context)
        audit.update(
            confirmation_streak=confirmation_streak,
            sensor_confirmed=sensor_confirmed,
            active_sensors=active_sensors,
            event_score=event_score,
            decision_outcome=decision_outcome,
        )
        audit_id = self.db.log_decision_audit(**audit)
        if frame is None:
            return audit_id
        if audit.get("candidate_label"):
            if decision_outcome not in OUTCOMES_WITH_OWN_MEDIA:
                self._save_candidate_snapshot(
                    frame, audit_id, audit.get("candidate_confidence"), decision_outcome
                )
        elif decision_outcome == "no_person_candidate":
            self._save_miss_snapshot(
                frame, audit_id, audit.get("trigger_source"))
        return audit_id

    def _save_candidate_snapshot(
        self, frame, audit_id: int | None, confidence: float | None, outcome: str
    ) -> str | None:
        """Keep the frame behind a person-candidate audit row.

        Rejected and unconfirmed candidates otherwise leave no image, so their
        audit rows can never be verified against ground truth — the one thing
        threshold calibration and dataset mining need. Files live in
        screenshots/candidates/ and age out with the decision audit, not with
        the 2-day media sweep.
        """
        if not self.candidate_snapshot_enabled:
            return None
        now = time.time()
        if now - self._last_candidate_snapshot < self.candidate_snapshot_min_interval:
            return None
        try:
            folder = os.path.join(self.screenshot_folder, "candidates")
            os.makedirs(folder, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            conf = f"{confidence:.2f}" if confidence is not None else "na"
            name = f"cand_{stamp}_a{audit_id if audit_id is not None else 'x'}_{conf}_{outcome}.jpg"
            path = os.path.join(folder, name)
            if not cv2.imwrite(path, frame):
                return None
            self._last_candidate_snapshot = now
            return path
        except Exception as e:
            logging.warning(f"Candidate snapshot failed: {e}")
            return None

    def _save_miss_snapshot(
        self, frame, audit_id: int | None, trigger_source: str | None
    ) -> str | None:
        """Keep the frame behind a sensor-triggered "nobody here" decision.

        A sensor fired and YOLO found no candidate at all. That is either a real
        miss — the failure this project cares most about — or a cat, a branch or
        rain, and the two are indistinguishable without the image. These rows
        carry no candidate_label, so the candidate gate above never covers them,
        which left the largest population in the audit as the only one with no
        evidence at all. Files live in screenshots/misses/ and age out with the
        decision audit.
        """
        if not self.miss_snapshot_enabled:
            return None
        if not trigger_source or trigger_source in UNTRIGGERED_SOURCES:
            return None
        now = time.time()
        if now - self._last_miss_snapshot < self.miss_snapshot_min_interval:
            return None
        try:
            folder = os.path.join(self.screenshot_folder, "misses")
            os.makedirs(folder, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            name = f"miss_{stamp}_a{audit_id if audit_id is not None else 'x'}.jpg"
            path = os.path.join(folder, name)
            if not cv2.imwrite(path, frame):
                return None
            self._last_miss_snapshot = now
            return path
        except Exception as e:
            logging.warning(f"Miss snapshot failed: {e}")
            return None

    def _score_event(
        self,
        confidence: float,
        sensor_confirmed: bool,
        is_pir_triggered: bool,
        confirmation_streak: int,
    ) -> int:
        """Score a person event so PIR-assisted detections can be faster than camera-only ones."""
        if not self.event_scoring_enabled:
            return self.event_notify_threshold

        yolo_score = int(self.runtime_config.get("event_scoring.yolo_person_score", 55))
        sensor_score = int(self.runtime_config.get("event_scoring.sensor_active_score", 45))
        pir_score = int(self.runtime_config.get("event_scoring.pir_trigger_score", 15))
        confirmation_score = int(self.runtime_config.get("event_scoring.confirmation_score", 15))
        confidence_bonus_score = int(
            self.runtime_config.get("event_scoring.confidence_bonus_score", 25)
        )

        score = yolo_score
        if sensor_confirmed:
            score += sensor_score
        if is_pir_triggered:
            score += pir_score
        if confirmation_streak >= 2:
            score += confirmation_score

        confidence_floor = self.pir_person_notify_confidence if is_pir_triggered else self.person_notify_confidence
        confidence_span = max(0.01, 1.0 - confidence_floor)
        confidence_ratio = max(0.0, min(1.0, (confidence - confidence_floor) / confidence_span))
        score += round(confidence_bonus_score * confidence_ratio)
        return score

    def _local_only_clip_message(self, event_score: int | None, mp4_path: str) -> str:
        """Say WHY a clip stayed local. score=None used to read as a scoring
        failure — but None means no event score was ever computed: the clip came
        from the PIR path, which suppresses Telegram until YOLO confirms a person."""
        if event_score is None:
            return (
                "Telegram suppressed (clip without confirmed person); "
                f"local MP4 saved (path={mp4_path})"
            )
        return (
            "Telegram skipped by event score; local MP4 saved "
            f"(score={event_score}, path={mp4_path})"
        )

    def _update_face_track(self, now: float, confidence: float) -> bool:
        """Keep one track id per person at the door across YOLO gaps.

        The alert track is dropped on every rejected YOLO run, and a new id
        resets the unlock window, so one weak frame between two good ones
        threw away the first confirmation. This track survives gaps up to
        `face_unlock.track_gap_seconds` while the sensor is on. Returns
        whether there is a fresh box to check a face on.
        """
        cfg = self.runtime_config
        box = getattr(self.detector, "last_person_box", None)
        if (
            box is None
            or confidence < float(cfg.get("face_unlock.track_min_confidence", 0.40))
            or not self._pir_window_active(now)
        ):
            return False
        if not self._face_track_fresh(now):
            self._face_track_id = f"face_{int(now * 1000)}"
        self._face_track_seen_at = now
        return True

    def _face_track_fresh(self, now: float) -> bool:
        gap = float((getattr(self, "runtime_config", None) or {}).get("face_unlock.track_gap_seconds", 4.0))
        track_id = getattr(self, "_face_track_id", None)
        return track_id is not None and now - getattr(self, "_face_track_seen_at", 0.0) <= gap

    def _groq_unlock_allowed(self, name):
        """The Groq path must pass the same switches as the local face path:
        enabled, not a dry run, a listed name, outside the cooldown."""
        cfg = self.runtime_config
        if not bool(cfg.get("face_unlock.enabled", False)):
            return False, "disabled"
        if cfg.get("face_unlock.dry_run", True):
            return False, "dry_run"
        # One vision-LLM verdict skips the window, liveness and quality gates,
        # so it may open the door only when explicitly trusted.
        if not cfg.get("face_unlock.groq_may_unlock", False):
            return False, "groq_not_trusted"
        names = cfg.get("face_unlock.names", [])
        if isinstance(names, str):
            names = names.split(",")
        if name not in {str(n).strip() for n in names or []}:
            return False, "name_not_allowed"
        cooldown = float(cfg.get("face_unlock.cooldown_seconds", 60.0))
        if time.time() - getattr(self, "_last_face_unlock_at", 0.0) < cooldown:
            return False, "cooldown"
        if self._recent_external_opening(time.time()) is not None:
            return False, "opened_by_phone"
        return True, "ok"

    def _external_yolo_window_open(self, current_time: float) -> bool:
        """Is the PIR-triggered YOLO window open?

        The on-edge opens it for a fixed time, but somebody standing still and
        looking into the lens keeps the sensor on without a new edge. Closing
        then stopped person detection, and with it every face check, exactly
        while they waited for the door. So it stays open while a sensor is on,
        up to a cap in case a sensor sticks on.
        """
        if current_time < float(self.shared_state.get("external_yolo_until", 0.0)):
            return True
        if not (self.ha_monitor and self.ha_monitor.is_any_sensor_active()):
            return False
        last_edge = float(self.shared_state.get("last_sensor_activity", 0.0))
        hold = float(self.runtime_config.get("external_trigger_yolo_hold_seconds", 120.0))
        if current_time - last_edge >= hold:
            return False
        if getattr(self, "_yolo_hold_logged_edge", None) != last_edge:
            self._yolo_hold_logged_edge = last_edge
            logging.info(
                f"{self.log_prefix} YOLO window held open: sensor still on "
                f"(up to {hold:.0f}s after the trigger)"
            )
        return True

    def _should_buffer_clip_frames(self, current_time: float) -> bool:
        """Buffer clips only after PIR/HA activity or while a clip is being completed."""
        if current_time < float(self.shared_state.get("external_yolo_until", 0.0)):
            return True
        if current_time < self.recording_buffer_until:
            return True
        return bool(self.ha_monitor and self.ha_monitor.is_any_sensor_active())

    def _pir_window_active(self, current_time: float) -> bool:
        """Is somebody standing in front of the camera right now?

        `external_yolo_until` is the sticky window opened by a PIR on-edge; the
        live sensor level covers the case where the window has already lapsed
        but the person has not left. The recording buffer is deliberately NOT
        consulted here — it stays open long after the occurrence ends.
        """
        if current_time < float(self.shared_state.get("external_yolo_until", 0.0)):
            return True
        return bool(self.ha_monitor and self.ha_monitor.is_any_sensor_active())

    # --- runtime-config views -------------------------------------------
    #
    # Read at the point of use, not cached in __init__. These six keys are
    # settable over MQTT and `update_from_mqtt` publishes a confirmation that
    # the change landed; caching them made that confirmation a lie until the
    # next A12 restart. `RuntimeConfig.get()` is a locked dict walk, which is
    # nothing against a YOLO inference.

    @property
    def cooldown_seconds(self):
        return self.runtime_config.get("detection_cooldown_seconds", 5)

    @property
    def periodic_yolo_interval(self):
        return self.runtime_config.get("periodic_yolo_interval", 30)

    @property
    def event_notify_threshold(self) -> int:
        return int(self.runtime_config.get("event_scoring.notify_threshold", 70))

    @property
    def event_local_record_threshold(self) -> int:
        return int(self.runtime_config.get("event_scoring.local_record_threshold", 45))

    @property
    def require_sensor_for_recording(self) -> bool:
        return bool(self.runtime_config.get("require_sensor_for_recording", True))

    @property
    def pir_recording_cooldown(self) -> int:
        # The floor lived in __init__; a negative cooldown would make every
        # comparison against it true and disable the gate entirely.
        return max(0, int(self.runtime_config.get("pir_recording.cooldown_seconds", 30)))

    def _current_face_episode(self, current_time: float) -> FaceEpisode:
        """The episode in progress, starting a fresh one after a quiet gap.

        Without this, two people a minute apart would share a verdict and the
        second one would inherit the first one's suppression.
        """
        if current_time - self._last_face_check_at >= self._face_episode_gap:
            self.close_face_episode(reason="new_occurrence")
            self._face_episode.reset()
            self._face_episode_logged = False
        return self._face_episode

    def close_face_episode(self, reason: str = "idle") -> None:
        """Write the occurrence's verdict once, when it is over.

        The verdict belongs to the episode, so the row does too. Logging every
        check wrote one row per frame — a single visit produced `unavailable`
        followed by the same name four times, and the daily summary read
        "4 known faces" for one person.
        """
        # Confirmations for the lock never outlive the occurrence they came from.
        window = getattr(self, "face_window", None)
        if window is not None:
            window.reset()
        if self._face_episode_logged or self._face_episode.checks_done == 0:
            return
        verdict = self._face_episode.verdict()
        label = verdict.name if verdict.is_resident else verdict.outcome.value
        self.db.log_event("face", label, 1.0 if verdict.is_resident else 0.0)
        self.mqtt_client.publish("face", label)
        self._face_episode_logged = True
        logging.info(
            f"{self.log_prefix} Face episode closed ({reason}): {label} "
            f"after {self._face_episode.checks_done} checks"
        )

    def configure_face_checks(self, face_cfg: dict) -> None:
        """Everything the face check needs to know, in one place.

        Split out of __init__ so tests reach the real wiring instead of
        re-declaring the attribute list by hand — a stub that drifts from
        __init__ passes while production raises AttributeError.
        """
        # The check is only affordable, and only answerable, while the PIR says
        # somebody is standing in the doorway.
        self._face_episode_logged = False
        self._face_require_pir_window = bool(face_cfg.get("require_pir_window", True))
        self._face_max_checks = max(1, int(face_cfg.get("max_checks_per_episode", 20)))
        self._face_max_attempts = max(
            self._face_max_checks, int(face_cfg.get("max_attempts_per_episode", 30)),
        )
        # Consecutive no_face checks after which the burst stops (0 = never).
        self._face_no_face_stop_after = max(0, int(face_cfg.get("no_face_stop_after", 8)))
        # A burst stopped because no face was ever seen still probes once every
        # this many seconds while the person is in the window (0 = never). On
        # 2026-11-14 a resident walked up, the face only turned to the camera
        # after eight no_face, and nothing was checked for the next 30 s.
        self._face_no_face_probe_seconds = max(
            0.0, float(face_cfg.get("no_face_probe_seconds", 2.0))
        )
        self._face_min_check_interval = max(
            0.0, float(face_cfg.get("min_check_interval_seconds", 0.5))
        )
        self._face_box_margin = max(0.0, float(face_cfg.get("person_box_margin", 0.25)))
        self._face_episode_gap = max(1.0, float(face_cfg.get("episode_gap_seconds", 30.0)))
        self._face_episode = FaceEpisode(face_cfg.get("episode_resident_confirmations", 2))
        self._last_face_check_at = 0.0
        # Tuning aid: keep the exact crop that was checked, named by outcome
        # and score. It is the only way to tell "the face was too small" from
        # "the crop missed" from "the threshold is wrong" — the verdict alone
        # hides all three. Off unless a directory is configured.
        self._face_debug_dir = str(face_cfg.get("debug_crop_dir", "") or "")
        self._face_debug_limit = max(0, int(face_cfg.get("debug_crop_limit", 200)))
        # Seeded from what is already on disk. A plain counter restarted at zero
        # in every process, so each A12 restart granted a fresh quota — and a
        # camera crash loop restarts A12 repeatedly, which is exactly when the
        # directory would run away.
        self._face_debug_written = self._count_face_debug_crops()
        self.face_shadow = self._load_face_shadow(face_cfg)
        self._last_arc = None
        # Sharpest frame between checks (face_unlock.sharpest_frame_mode). The
        # worker and its own face models are only built on the first job.
        self._sharp_tracker = SharpestFrameTracker()
        self._sharp_worker = None
        self._sharp_face_row = (None, 0.0)
        self._sharp_on_warned = False

    def _build_guard(self, runtime_config):
        """Guard mode ("strezeni"); None when it cannot even be constructed."""
        try:
            cfg = runtime_config.get("guard") or {}
            def get(key, default=None):
                return runtime_config.get(f"guard.{key}", cfg.get(key, default))

            base = os.environ.get("A12_DATA_DIR", "") or "."
            return GuardMode(
                os.path.join(base, "guard_state.json"),
                get("speaker_url") or "",
                get("speaker_user") or "",
                get("speaker_password") or "",
                get("wav_path") or "",
                self._guard_volume(get("volume", 80)),
                float(get("cooldown_seconds", 300.0) or 0.0),
            )
        except Exception:
            logging.exception(f"{self.log_prefix} Guard mode unavailable")
            return None

    @staticmethod
    def _guard_volume(value) -> int:
        """0 is a valid (silent) volume; anything unusable falls back to 80."""
        try:
            return max(0, min(100, int(value)))
        except (TypeError, ValueError):
            return 80

    def _guard_auto_disarm(self, reason: str, name: str = "") -> None:
        """An authorised person is here: switch guard mode off and say so."""
        _guard_auto_disarm(self, reason, name)

    def _guard_poll_presence(self, now: float) -> None:
        """While armed, notice the owner's phone coming home (at most every 30 s).

        The HA call runs on its own thread so the frame loop never waits on it.
        """
        guard = getattr(self, "guard", None)
        gate = getattr(self, "presence_gate", None)
        if guard is None or gate is None:
            return
        if not guard.armed:
            self._guard_phone_home_prev = None
            return
        last = getattr(self, "_guard_presence_at", None)
        if last is not None and now - last < GUARD_PRESENCE_SECONDS:
            return
        self._guard_presence_at = now

        def run():
            try:
                present, _reason = gate.allows()
                present = bool(present)
            except Exception:
                logging.exception(f"{self.log_prefix} Guard presence check failed")
                present = False
            prev = getattr(self, "_guard_phone_home_prev", None)
            self._guard_phone_home_prev = present
            # Only the arrival (away -> home) disarms; a phone that was already
            # home when the guard was armed is the owner's choice.
            if prev is False and present:
                self._guard_auto_disarm("phone at home")

        threading.Thread(target=run, name="guard-presence", daemon=True).start()

    def _guard_react(self, media_path: str) -> None:
        """Unknown person while armed: play the warning and tell Telegram.

        Runs on its own thread; neither the speaker nor the upload may hold
        the detection loop. A failed warning never stops the Telegram.
        """
        guard = getattr(self, "guard", None)
        if guard is None or not guard.armed:
            return
        def run():
            if not guard.armed:
                return
            try:
                result = guard.play_warning()
            except Exception:
                logging.exception(f"{self.log_prefix} Guard warning failed")
                result = "failed"
            if result == "played":
                text = "Guard mode: stranger at the door. Warning played."
            elif result == "cooldown":
                text = "Guard mode: stranger at the door. Warning played recently."
            elif result == "busy":
                text = "Guard mode: stranger at the door. The speaker is busy."
            elif result == "not_configured":
                text = "Guard mode: stranger at the door. The speaker is not configured."
            else:
                text = "Guard mode: stranger at the door. The warning could not be played."
            with _GUARD_NOTICE_LOCK:
                now = time.monotonic()
                last = getattr(self, "_guard_notice_at", None)
                if last is not None and now - last < GUARD_NOTICE_SECONDS:
                    return
                self._guard_notice_at = now
            try:
                self.notifier.send_telegram(
                    text, media_path=media_path, bypass_cooldown=True, critical=True,
                )
            except Exception:
                logging.exception(f"{self.log_prefix} Guard Telegram failed")

        threading.Thread(target=run, name="guard-react", daemon=True).start()

    def _load_face_shadow(self, face_cfg: dict):
        """The ArcFace second opinion, or None when it is not configured or
        does not load. It only writes into the log, so failing is harmless."""
        model = str(face_cfg.get("shadow_arcface_model", "") or "")
        gallery = str(face_cfg.get("shadow_arcface_gallery", "") or "")
        if not model or not gallery:
            return None
        base = os.environ.get("A12_DATA_DIR", "")
        model, gallery = (p if os.path.isabs(p) else os.path.join(base, p) for p in (model, gallery))
        try:
            shadow = ArcFaceShadow.from_paths(model, gallery)
        except Exception as e:
            logging.warning(f"ArcFace shadow off: {e}")
            return None
        sizes = ", ".join(f"{name} {len(rows)}" for name, rows in sorted(shadow.gallery.items()))
        logging.info(f"ArcFace shadow ready (log only): {sizes}")
        return shadow

    def _arc_text(self) -> str:
        """` arc=name:score` for the "Face check:" line while the shadow runs."""
        if getattr(self, "face_shadow", None) is None:
            return ""
        arc = getattr(self, "_last_arc", None)
        return " arc=-" if arc is None else f" arc={arc[0]}:{arc[1]:.3f}"

    def _count_face_debug_crops(self) -> int:
        if not self._face_debug_dir:
            return 0
        try:
            return len(os.listdir(self._face_debug_dir))
        except OSError:
            return 0

    def _face_debug_files(self) -> deque:
        """Saved crop names, oldest first (the names start with the time)."""
        files = getattr(self, "_face_debug_names", None)
        if files is None:
            try:
                names = os.listdir(self._face_debug_dir)
            except OSError:
                names = []
            files = deque(sorted(n for n in names if n.endswith(".jpg")))
            self._face_debug_names = files
        return files

    def _save_face_debug_crop(self, crop, result: FaceResult, when: float) -> None:
        """Best-effort: a debug convenience must never cost a detection.

        Bounded by rotation: past the limit the oldest crop makes room. The
        folder used to stop at the limit, which froze both the evidence and
        the unlock photo (taken from here) at whatever filled it last.
        """
        if not self._face_debug_dir or self._face_debug_limit <= 0:
            return
        try:
            os.makedirs(self._face_debug_dir, exist_ok=True)
            files = self._face_debug_files()
            while len(files) >= self._face_debug_limit:
                oldest = files.popleft()
                try:
                    os.remove(os.path.join(self._face_debug_dir, oldest))
                except FileNotFoundError:
                    pass
            name = debug_crop_name(when, result, seq=self._face_debug_written)
            path = os.path.join(self._face_debug_dir, name)
            if cv2.imwrite(path, crop):
                files.append(name)
                self._face_debug_written += 1
                self._last_face_crop_path = path
                self._last_face_crop_at = when
        except Exception as e:
            logging.debug(f"Could not save face debug crop: {e}")

    def _face_budget_used(self, now: float, episode) -> tuple:
        """(attempts, usable checks) spent in the current budget period.

        The budget used to be per episode: about 20 s of checks, then nothing
        for the rest of a two-minute wait at the door. While the sensor stays
        on it now refills every `face_recognition.budget_refill_seconds`.
        """
        refill = float((getattr(self, "runtime_config", None) or {}).get(
            "face_recognition.budget_refill_seconds", 30.0
        ))
        if episode.checks_done == 0 or (
            now - getattr(self, "_face_budget_since", 0.0) >= refill and self._pir_window_active(now)
        ):
            self._face_budget_since = now
            self._face_budget_base = (episode.checks_done, episode.usable_checks)
        base_attempts, base_usable = getattr(self, "_face_budget_base", (0, 0))
        return episode.checks_done - base_attempts, episode.usable_checks - base_usable

    def _face_verdict(self, frame) -> FaceResult:
        """Spend at most one face check on this frame, then answer for the episode."""
        return self._face_check(frame)[0]

    def _face_burst_is_pointless(self, episode, now: "float | None" = None) -> bool:
        """Stop the burst after a run of empty checks, but never before a decision.

        After the person has passed (resident confirmed, or the lock already
        handled in this episode) or when no face was ever seen, a long run of
        no_face only wastes CPU. With a face seen and nothing decided, keep going.

        "No face seen yet" is not "nobody there": somebody walking up shows the
        top of the head first. So that stop is only a slowdown — one probe every
        `no_face_probe_seconds`; the first probe that finds a face resets the run
        and the burst resumes. Once the occurrence is handled, it is a real stop.
        """
        stop_after = getattr(self, "_face_no_face_stop_after", 0)
        if stop_after <= 0 or episode.consecutive_no_face < stop_after:
            return False
        started = episode.started_at
        unlocked = started is not None and getattr(self, "_last_face_unlock_at", 0.0) >= started
        handled = unlocked or episode.verdict().is_resident
        stop = episode.should_stop_on_no_face(stop_after, handled)
        if stop and not handled:
            probe = getattr(self, "_face_no_face_probe_seconds", 0.0)
            now = time.time() if now is None else now
            if probe > 0 and now - self._last_face_check_at >= probe:
                return False
        if stop and getattr(self, "_face_stop_logged", None) is not episode:
            self._face_stop_logged = episode
            logging.info(
                f"{self.log_prefix} Face checks stopped after "
                f"{episode.consecutive_no_face} consecutive no_face "
                f"({'decision handled' if handled else 'no face seen'})"
            )
        return stop

    def _face_check(self, frame):
        """Spend at most one face check on this frame: (episode verdict, check).

        The check only runs while somebody is actually at the door, on the
        person box rather than the whole frame, a bounded number of times per
        occurrence. The verdict is always the episode's — what alerts and the
        audit use. `check` is this frame's own result when a check ran, else
        None; it is the only thing the lock may count, with its face row moved
        from crop to frame pixels so two checks on different crops compare.
        """
        now = time.time()
        episode = self._current_face_episode(now)
        check = None
        attempts, usable = self._face_budget_used(now, episode)
        if attempts < self._face_max_attempts and not self._face_burst_is_pointless(episode, now) and should_run_face_check(
            enabled=True,
            pir_window_active=self._pir_window_active(now),
            require_pir_window=self._face_require_pir_window,
            have_person_box=self.detector.last_person_box is not None,
            checks_done=usable,
            max_checks=self._face_max_checks,
            now=now,
            last_check_at=self._last_face_check_at,
            min_interval=self._face_min_check_interval,
        ):
            # The box is already computed and thrown away today; a face is a
            # few percent of a 640x480 frame.
            crop, origin = crop_person_box_with_origin(
                frame, self.detector.last_person_box, self._face_box_margin
            )
            check = self.detector.identify_person(crop)
            self._save_face_debug_crop(crop, check, now)
            # Same face, same crop pixels, before the row moves to the frame.
            shadow = getattr(self, "face_shadow", None)
            row = getattr(check, "face_row", None)
            self._last_arc = shadow.best(crop, row) if shadow is not None and row is not None else None
            if getattr(check, "face_row", None) is not None:
                check = check._replace(face_row=face_row_in_frame(check.face_row, origin))
            if episode.started_at is None:
                episode.started_at = now
            episode.record(check)
            self._last_face_check_at = now
            self.stats.record_face_attempt(check)
            self._sharp_after_check(frame, check, now)
        verdict = episode.verdict()
        self._note_stranger_verdicts(verdict, check)
        return verdict, check

    # --- sharpest frame between face checks (shadow) ----------------------
    #
    # Read-only towards every decision: nothing here touches the episode, the
    # unlock window, the budget, notifications or the lock. See sharp_frame.py.

    def _sharp_mode(self) -> str:
        cfg = getattr(self, "runtime_config", None) or {}
        mode = parse_mode(cfg.get("face_unlock.sharpest_frame_mode", "off"))
        if mode == "on":
            if not getattr(self, "_sharp_on_warned", False):
                self._sharp_on_warned = True
                logging.warning(
                    f"{self.log_prefix} face_unlock.sharpest_frame_mode=on is not "
                    "implemented yet; running as shadow (log only)"
                )
            # TODO(sharpest-frame step 2): check the best candidate instead of
            # the newest frame once the shadow data says it helps.
            mode = "shadow"
        return mode

    def _note_sharp_frame(self, frame, now: float) -> None:
        """Score this frame and keep it if it is the sharpest since the last check."""
        tracker = getattr(self, "_sharp_tracker", None)
        if tracker is None or self._sharp_mode() == "off":
            if tracker is not None and tracker.best is not None:
                tracker.reset()
            return
        try:
            box = getattr(self.detector, "last_person_box", None)
            # The same conditions that let a face check run at all.
            if (
                box is None
                or getattr(self, "groq_vision", None) is not None
                or not (getattr(self, "runtime_config", None) or {}).get(
                    "face_recognition", {}
                ).get("enabled", False)
                or not self._pir_window_active(now)
            ):
                tracker.reset()
                return
            row, row_at = getattr(self, "_sharp_face_row", (None, 0.0))
            region, source = choose_region(
                row, now - row_at if row is not None else None, box
            )
            score = sharpness_score(frame, region)
            if score is None:
                return
            clock = getattr(self, "frame_capture_ms", None)
            capture_ms = clock() if callable(clock) else None
            tracker.offer(Candidate(frame, score, region, source, box, now, capture_ms))
        except Exception as e:
            tracker.reset()
            logging.debug(f"Sharp frame scoring failed: {e}")

    def _sharp_worker_get(self) -> ShadowWorker:
        worker = getattr(self, "_sharp_worker", None)
        if worker is None:
            detector = self.detector

            def factory():
                make = getattr(detector, "shadow_copy", None)
                return make() if make is not None else None

            worker = ShadowWorker(
                factory, lambda frame, box, margin: crop_person_box_with_origin(frame, box, margin)[0]
            )
            self._sharp_worker = worker
        return worker

    def _sharp_after_check(self, frame, check, now: float) -> None:
        """After a real check: hand the sharpest earlier frame to the shadow.

        Never blocks: a busy worker drops the job. The check itself, and what
        the caller does with it, are not affected in any way.
        """
        tracker = getattr(self, "_sharp_tracker", None)
        if tracker is None:
            return
        try:
            if self._sharp_mode() == "off":
                tracker.reset()
                return
            row = getattr(check, "face_row", None)
            if row is not None:
                self._sharp_face_row = (row, now)
            best, newest, count = tracker.take()
            if best is None:
                return
            info = summarise_check(check)
            checked = newest if newest is not None and newest.frame is frame else None
            info["sharp"] = checked.score if checked is not None else None
            if best.frame is frame:
                logging.info(f"{self.log_prefix} " + shadow_line(info, None, n_candidates=count))
                return
            if checked is not None:
                age = age_ms(checked, best)
            else:
                age = int(round((now - best.at) * 1000))
            job = ShadowJob(best, info, count, age, self._face_box_margin, self.log_prefix)
            self._sharp_worker_get().submit(job)
        except Exception as e:
            tracker.reset()
            logging.debug(f"Sharp frame shadow skipped: {e}")

    def _buffer_clip_frame_if_needed(self, frame, current_time: float) -> None:
        """Keep a rolling pre-event buffer at idle FPS; ramp to clip_fps during active windows.

        Always buffering (even in idle) ensures pre-event frames exist when the first
        PIR trigger fires — without this the 5s pre-buffer would always be empty.
        """
        if self._should_buffer_clip_frames(current_time):
            interval = self.clip_buffer_interval  # full clip FPS during active window
        else:
            idle_fps = max(1, int(self.runtime_config.get("stream_idle_decode_fps", 2)))
            interval = 1.0 / idle_fps

        if current_time - self.last_clip_buffer_sample < interval:
            return

        clip_frame = cv2.resize(frame, self.clip_frame_size)
        # Keep JPEG bytes (~30-60 KB) instead of the raw array (~900 KB): the buffer
        # and every queued notification's pre_frames would otherwise pin ~100 MB + 23 MB each.
        ok, encoded = cv2.imencode(".jpg", clip_frame, [cv2.IMWRITE_JPEG_QUALITY, CLIP_JPEG_QUALITY])
        if not ok:
            return
        self.frame_buffer.append((current_time, encoded.tobytes()))
        self.last_clip_buffer_sample = current_time

    def _handle_person_detections(
        self,
        frame,
        detections: list,
        yolo_reason: str,
        detection_profile: str,
        confirmation_streak: int,
        audit_context: dict,
    ) -> None:
        """Process person detections with sensor fusion logic."""
        for label, confidence in detections:
            logging.info(f"Detected: {label} ({confidence:.2f})")

            # Sensor fusion
            security_mode = self.runtime_config.get("security.mode", "MONITOR")
            require_confirmation = self.runtime_config.get("security.require_sensor_confirmation", False)
            sensor_window = self.runtime_config.get("security.sensor_fusion_window_seconds", 10.0)

            sensor_confirmed = False
            active_sensors = []

            if self.ha_monitor:
                current_active_sensors = self.ha_monitor.get_active_sensors()
                recent_active_sensors = self.ha_monitor.get_recently_active_sensors(sensor_window)
                active_sensors = sorted(set(current_active_sensors + recent_active_sensors))
                sensor_confirmed = len(active_sensors) > 0

            # ESP32 firmware motion signal counts as sensor confirmation
            if not sensor_confirmed:
                esp32_motion_age = time.time() - float(self.shared_state.get("last_esp32_motion", 0.0))
                if esp32_motion_age < sensor_window:
                    sensor_confirmed = True
                    active_sensors.append("esp32_motion")

            # Event classification
            event_classification = "CAMERA_ONLY"
            event_priority = "normal"
            should_notify = True
            alarm_triggered = False
            is_pir_triggered = detection_profile == "pir"
            event_score = self._score_event(
                float(confidence),
                sensor_confirmed,
                is_pir_triggered,
                confirmation_streak,
            )

            if security_mode == "SECURITY":
                if sensor_confirmed:
                    event_classification = "CONFIRMED_ALARM"
                    event_priority = "critical"
                    alarm_triggered = True
                    logging.warning(
                        f"CONFIRMED ALARM: Person + {len(active_sensors)} sensor(s)"
                    )
                    self.mqtt_client.publish("camera/alarm/trigger", "ON")
                else:
                    event_classification = "UNCONFIRMED_CAMERA"
                    event_priority = "low"
                    if require_confirmation:
                        logging.info(f"UNCONFIRMED: Person detected, no sensor ({sensor_window}s)")
                        should_notify = False
                        self.db.log_event("unconfirmed_detection", label, float(confidence))
                    else:
                        logging.info("Person detected (no sensor confirmation - allowed)")

            elif security_mode == "MONITOR":
                event_classification = "MONITOR_MODE"
                if sensor_confirmed:
                    logging.info("Person detected + Sensor active (MONITOR mode)")

            else:  # TEST mode
                event_classification = "TEST_MODE"
                event_priority = "debug"
                logging.info(f"TEST MODE: Person={label}, Sensors={sensor_confirmed}")

            self.mqtt_client.publish("camera/detection/classification", event_classification)
            self.mqtt_client.publish("camera/detection/priority", event_priority)
            self.mqtt_client.publish(
                "camera/detection/sensor_confirmed",
                "true" if sensor_confirmed else "false",
            )
            self.mqtt_client.publish("camera/detection/score", str(event_score))

            if self.require_sensor_for_recording and not sensor_confirmed:
                self._log_decision_audit(
                    audit_context, confirmation_streak, sensor_confirmed,
                    active_sensors, event_score, "not_recorded_sensor_required",
                    frame=frame,
                )
                logging.info(
                    "Person event ignored for recording: no PIR/HA sensor confirmation "
                    f"(profile={detection_profile}, reason={yolo_reason}, score={event_score})"
                )
                continue

            should_record_locally = event_score >= self.event_local_record_threshold
            if event_score < self.event_notify_threshold:
                should_notify = False
                logging.info(
                    "Person event kept local only "
                    f"(score={event_score}, notify_threshold={self.event_notify_threshold}, "
                    f"profile={detection_profile}, reason={yolo_reason})"
                )

            if not should_record_locally:
                self._log_decision_audit(
                    audit_context, confirmation_streak, sensor_confirmed,
                    active_sensors, event_score, "not_recorded_below_local_threshold",
                    frame=frame,
                )
                logging.info(
                    "Person event ignored below local record threshold "
                    f"(score={event_score}, threshold={self.event_local_record_threshold})"
                )
                continue

            # Face checks and the lock have their own budgets and cooldown.
            # A recording's five-second cooldown must not delay the second
            # matching face or spend the PIR window waiting to save a clip.
            face = None
            if self.groq_vision is None and self.runtime_config.get("face_recognition", {}).get("enabled", False):
                face, check = self._face_check(frame)
                self._maybe_unlock_for_face(face, check)

            # Recording/notification cooldown
            if label in self.last_save_time:
                if (time.time() - self.last_save_time[label]) < self.cooldown_seconds:
                    self._log_decision_audit(
                        audit_context, confirmation_streak, sensor_confirmed,
                        active_sensors, event_score, "suppressed_by_cooldown",
                        frame=frame,
                    )
                    continue

            audit_outcome = "recorded_and_notified" if should_notify else "recorded_local_only"
            unlock_muted = self._suppress_after_unlock_active()
            if should_notify and unlock_muted:
                should_notify = False
                audit_outcome = "suppressed_after_unlock"
                logging.info("Person alert muted: resident opened the door moments ago")
            guard_fires = (
                should_notify and not unlock_muted
                and not (face is not None and face.is_resident)
            )
            audit_id = self._log_decision_audit(
                audit_context, confirmation_streak, sensor_confirmed, active_sensors, event_score,
                audit_outcome,
                frame=frame,
            )

            self.stats.record_detection(label)
            self.db.log_event("detection", label, float(confidence))

            # Reuse the local face verdict; never check the same frame twice.
            person_name = ""
            skip_telegram = False

            groq_deferred = self.groq_vision is not None
            if groq_deferred:
                pass  # identify() does HTTPS; runs on the groq worker below

            elif face is not None:
                # Only a resident may put a name into the caption. Appending the
                # raw result used to produce "Person detected (Video) (No face)".
                person_name = notification_name(face)
                # The row is written once, when the episode closes.
                whitelist = self.runtime_config.get(
                    "face_recognition.whitelisted_names", []
                )
                if face.is_resident and face.name in whitelist:
                    skip_telegram = True
                    logging.info(f"Known person: {face.name} - Telegram skipped")
                # A recognised resident never disarms the guard: it ends only
                # via /st, the phone arriving or a confirmed lock opening.

            # Save & notify
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            label_folder = os.path.join(self.screenshot_folder, label)
            os.makedirs(label_folder, exist_ok=True)
            self.last_save_time[label] = time.time()

            # Always save JPG locally
            jpg_path = os.path.join(label_folder, self._media_name(label, timestamp, ".jpg"))
            cv2.imwrite(jpg_path, frame)
            self.db.log_event("media", "jpg", 0.0, jpg_path)
            # Close the audit → media link while both are still in scope.
            self.db.set_decision_audit_media(audit_id, jpg_path)

            display_label = label
            if alarm_triggered:
                display_label = "ALARM! " + label.upper()

            if groq_deferred:
                self._submit_groq_job(
                    frame, display_label, timestamp, label_folder, should_notify, event_score,
                    guard_media=jpg_path if guard_fires else "",
                )
                continue

            if skip_telegram:
                continue

            if guard_fires:
                self._guard_react(jpg_path)

            self._queue_notification(
                display_label,
                timestamp,
                person_name,
                label_folder,
                send_telegram=should_notify,
                event_score=event_score,
            )

    def _submit_groq_job(self, frame, display_label, timestamp, label_folder,
                         send_telegram, event_score, guard_media="") -> None:
        """Hand the Groq lookup to its worker so the frame callback never waits on HTTPS.

        One worker, FIFO, bounded queue: notifications keep their order. When
        the queue is full the lookup is skipped and the alert goes out unnamed
        rather than being lost.
        """
        job = (frame, display_label, timestamp, label_folder, send_telegram, event_score, guard_media)
        try:
            self._groq_queue.put_nowait(job)
        except queue.Full:
            logging.warning(f"{self.log_prefix} Groq queue full - notifying without face lookup")
            if guard_media:
                self._guard_react(guard_media)
            self._queue_notification(
                display_label, timestamp, "", label_folder,
                send_telegram=send_telegram, event_score=event_score,
            )

    def _groq_worker(self) -> None:
        while self.running:
            try:
                job = self._groq_queue.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self._run_groq_job(*job)
            except Exception:
                logging.exception(f"{self.log_prefix} Groq job failed")
                try:
                    _f, label, ts, folder, send, score, gmedia = job
                    if gmedia:
                        self._guard_react(gmedia)
                    self._queue_notification(label, ts, "", folder, send_telegram=send, event_score=score)
                except Exception:
                    logging.exception(f"{self.log_prefix} Groq fallback notification failed")

    def _run_groq_job(self, frame, display_label, timestamp, label_folder,
                      send_telegram, event_score, guard_media="") -> None:
        person_name = ""
        skip_telegram = False
        gname, gconf, gdecision = self.groq_vision.identify(frame)
        if gdecision != "cooldown":
            self.db.log_event("face", gname or "unknown", gconf)
            self.mqtt_client.publish("face", gname or "unknown")
            logging.info(f"{self.log_prefix} Groq face: {gname} ({gconf:.2f}) → {gdecision}")

        if gdecision == "auto":
            person_name = gname
            skip_telegram = True
            self._known_person_until = time.time() + 60.0
            allowed, why = self._groq_unlock_allowed(gname)
            if allowed:
                logging.info(f"{self.log_prefix} Known person '{gname}' — Telegram skipped, unlock queued")
                self._last_face_unlock_at = time.time()
                self._trigger_nuki_unlock(gname)
            else:
                logging.info(f"{self.log_prefix} Groq unlock for '{gname}' not allowed: {why}")
        elif gdecision == "confirm":
            # A guess, not an identification: say so in the caption.
            person_name = f"{gname}?" if gname else ""

        if skip_telegram:
            return
        if guard_media and gdecision not in ("auto", "cooldown"):
            self._guard_react(guard_media)
        self._queue_notification(
            display_label, timestamp, person_name, label_folder,
            send_telegram=send_telegram, event_score=event_score,
        )

    def _handle_pir_recording(self, frame, current_time: float) -> None:
        """Create a clip for each new PIR/HA trigger even when YOLO finds no person."""
        if not self.pir_recording_enabled:
            return

        sensor_activity = float(self.shared_state.get("last_sensor_activity", 0.0))
        if sensor_activity <= 0 or sensor_activity <= self.last_pir_sensor_activity_recorded:
            return

        external_window_active = current_time < float(
            self.shared_state.get("external_yolo_until", 0.0)
        )
        sensor_active = bool(self.ha_monitor and self.ha_monitor.is_any_sensor_active())
        if not external_window_active and not sensor_active:
            return

        if current_time - self.last_pir_record_time < self.pir_recording_cooldown:
            logging.info(
                "PIR recording cooldown active "
                f"({current_time - self.last_pir_record_time:.0f}s / "
                f"{self.pir_recording_cooldown}s)"
            )
            self.last_pir_sensor_activity_recorded = sensor_activity
            return

        label = self.pir_recording_label
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        label_folder = os.path.join(self.screenshot_folder, label)
        os.makedirs(label_folder, exist_ok=True)

        jpg_path = os.path.join(label_folder, self._media_name(label, timestamp, ".jpg"))
        cv2.imwrite(jpg_path, frame)
        self.db.log_event("detection", label, 1.0)
        self.db.log_event("media", "jpg", 0.0, jpg_path)
        self.stats.record_detection(label)

        self.last_pir_record_time = current_time
        self.last_pir_sensor_activity_recorded = sensor_activity
        self.shared_state["last_event_activity"] = current_time

        known_person_active = current_time < self._known_person_until
        logging.info("PIR trigger queued recording without YOLO confirmation")
        # When require_yolo_for_telegram is True, suppress Telegram from the PIR path.
        # The existing external_yolo_until window is already open; if YOLO confirms a person,
        # _handle_person_detections will send Telegram through its own path.
        pir_send_telegram = (
            self.pir_recording_send_telegram
            and not known_person_active
            and not self.pir_recording_require_yolo
        )
        self._queue_notification(
            label,
            timestamp,
            "",
            label_folder,
            send_telegram=pir_send_telegram,
            bypass_telegram_cooldown=self.pir_recording_bypass_cooldown,
            event_score=None,
        )

    def _handle_animal_detections(self, frame, detections: list) -> None:
        """Process animal detections with security mode filtering."""
        security_mode = self.runtime_config.get("security.mode", "MONITOR")
        detect_animals = self.runtime_config.get("security.animal_detection", True)

        if not detect_animals:
            return

        for label, confidence in detections:
            if security_mode == "SECURITY":
                logging.info(f"Animal ignored in SECURITY mode: {label} ({confidence:.2f})")
                continue

            if label in self.last_save_time:
                if (time.time() - self.last_save_time[label]) < self.cooldown_seconds:
                    continue

            logging.info(f"Animal Detected: {label} ({confidence:.2f})")
            self.mqtt_client.publish("camera/detection/animal", label)
            self.db.log_event("detection", label, float(confidence))
            self.stats.record_detection(label)

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            label_folder = os.path.join(self.screenshot_folder, label)
            os.makedirs(label_folder, exist_ok=True)
            self.last_save_time[label] = time.time()

            jpg_path = os.path.join(label_folder, self._media_name(label, timestamp, ".jpg"))
            cv2.imwrite(jpg_path, frame)
            self.db.log_event("media", "jpg", 0.0, jpg_path)

            self._queue_notification(
                label,
                timestamp,
                "",
                label_folder,
                send_telegram=bool(self.runtime_config.get("security.animal_telegram", True)),
                event_score=None,
            )

    def _queue_notification(
        self,
        label: str,
        timestamp: str,
        person_name: str,
        label_folder: str,
        send_telegram: bool = True,
        bypass_telegram_cooldown: bool = False,
        event_score: int | None = None,
    ) -> None:
        """Queue async notification task for GIF/MP4 creation."""
        audio_data = None
        if self.audio_monitor and self.audio_monitor.running:
            audio_data = self.audio_monitor.get_audio_data()

        queued_at = time.time()
        max_post_seconds = self._effective_max_post_seconds(self.post_buffer_seconds)
        self.recording_buffer_until = max(
            self.recording_buffer_until,
            queued_at + max_post_seconds + 2,
        )
        self.shared_state["recording_buffer_until"] = self.recording_buffer_until
        pre_cutoff = queued_at - self.clip_pre_seconds
        pre_frames = [
            buffered_frame
            for frame_ts, buffered_frame in list(self.frame_buffer)
            if frame_ts >= pre_cutoff and frame_ts <= queued_at
        ]

        task = {
            "label": label,
            "pre_frames": pre_frames,
            "frame_buffer_ref": self.frame_buffer,
            "post_seconds": self.post_buffer_seconds,
            "queued_at": queued_at,
            "stream_fps": self.stream_fps,
            "audio_data": audio_data,
            "timestamp": timestamp,
            "person_name": person_name,
            "label_folder": label_folder,
            "send_telegram": send_telegram,
            "bypass_telegram_cooldown": bypass_telegram_cooldown,
            "event_score": event_score,
        }
        try:
            self.notification_queue.put_nowait(task)
        except queue.Full:
            logging.warning(
                f"{self.log_prefix} Notification queue full; dropping {label} event "
                f"at {timestamp}"
            )

    def _retention_days_for(self, top_folder: str) -> float:
        """Learning data outlives the default media sweep: person clips follow
        their own retention, candidate snapshots follow the decision audit's.

        The audit keeps its own raw value because EventDB.prune_decision_audit
        needs 0 to mean "do not prune"; retention_days maps it to infinity for
        the file sweep so the images survive with the rows.
        """
        if top_folder == "person":
            return self.person_media_retention_days
        if top_folder in ("candidates", "misses"):
            return retention_days(self.decision_audit_retention_days)
        return self.cleanup_max_age_days

    def _cleanup_old_media(self) -> None:
        """Remove media files past their folder's retention from screenshots."""
        now = time.time()
        removed = 0
        try:
            for root, _dirs, files in os.walk(self.screenshot_folder):
                rel = os.path.relpath(root, self.screenshot_folder)
                top = "" if rel == "." else rel.split(os.sep)[0]
                cutoff = now - self._retention_days_for(top) * 86400
                for fname in files:
                    fpath = os.path.join(root, fname)
                    if os.path.getmtime(fpath) < cutoff:
                        os.remove(fpath)
                        removed += 1
            if removed:
                logging.info(f"Cleanup: removed {removed} media files past retention")
        except Exception as e:
            logging.error(f"Cleanup error: {e}")

    def _run_scheduled_cleanup(self, now: float) -> None:
        if now - self.last_cleanup <= self.cleanup_interval:
            return
        self._cleanup_old_media()
        self.db.prune_decision_audit(self.decision_audit_retention_days)
        self.last_cleanup = now

    def _sample_preview_frames(self, frames: list, seconds: int, fps: int) -> list:
        """Sample a short preview across the whole local clip."""
        if not frames:
            return []
        target_count = max(1, min(len(frames), int(seconds) * int(fps)))
        if target_count >= len(frames):
            return frames
        if target_count == 1:
            return [frames[len(frames) // 2]]
        last = len(frames) - 1
        return [frames[round(i * last / (target_count - 1))] for i in range(target_count)]

    def _effective_max_post_seconds(self, base_post_seconds: int) -> int:
        """Longest post window that still yields a gap-free clip.

        See `_max_retainable_post_seconds` in __init__: the configured maximum is
        capped by how much history the rolling frame buffer actually keeps.
        """
        configured = max(
            base_post_seconds,
            int(self.runtime_config.get("adaptive_clip.max_post_seconds", 60)),
        )
        effective = min(configured, self._max_retainable_post_seconds)
        if effective < configured and not self._logged_post_clamp:
            self._logged_post_clamp = True
            logging.info(
                f"{self.log_prefix} Adaptive clip post window capped at {effective}s "
                f"(configured {configured}s) — the frame buffer only retains "
                f"{self._max_retainable_post_seconds}s. Raise clip_post_seconds to extend it."
            )
        return effective

    def _wait_for_event_tail(self, queued_at: float, base_post_seconds: int) -> float:
        """Wait for post-event frames, extending while PIR/YOLO activity continues."""
        if base_post_seconds <= 0:
            return queued_at

        if not bool(self.runtime_config.get("adaptive_clip.enabled", True)):
            time.sleep(base_post_seconds)
            return queued_at + base_post_seconds

        idle_seconds = max(1, int(self.runtime_config.get("adaptive_clip.idle_seconds", 10)))
        max_post_seconds = self._effective_max_post_seconds(base_post_seconds)
        min_deadline = queued_at + base_post_seconds
        max_deadline = queued_at + max_post_seconds

        while self.running:
            now = time.time()
            if now >= max_deadline:
                logging.info(f"Adaptive clip reached max post window ({max_post_seconds}s)")
                return max_deadline

            last_activity = max(
                float(self.shared_state.get("last_person_activity", 0.0)),
                float(self.shared_state.get("last_sensor_activity", 0.0)),
                min(float(self.shared_state.get("external_yolo_until", 0.0)), now),
            )
            if self.ha_monitor and self.ha_monitor.is_any_sensor_active():
                last_activity = now

            if now >= min_deadline and now - last_activity >= idle_seconds:
                return now

            time.sleep(0.5)

        return time.time()

    def _notification_worker(self) -> None:
        """Background thread to handle media creation and Telegram notifications."""
        logging.info(f"{self.log_prefix} Notification worker started")
        while self.running:
            try:
                task = self.notification_queue.get(timeout=1)
                label = task["label"]
                audio_data = task.get("audio_data")
                timestamp = task["timestamp"]
                person_name = task.get("person_name", "")
                label_folder = task["label_folder"]
                send_telegram = bool(task.get("send_telegram", True))
                bypass_telegram_cooldown = bool(task.get("bypass_telegram_cooldown", False))
                event_score = task.get("event_score")

                # Wait for post-detection frames
                post_seconds = task.get("post_seconds", 0)
                if post_seconds > 0:
                    post_deadline = self._wait_for_event_tail(task.get("queued_at", time.time()), post_seconds)
                    if self.audio_monitor and self.audio_monitor.running:
                        audio_data = self.audio_monitor.get_audio_data()
                else:
                    post_deadline = task.get("queued_at", time.time())

                # Merge pre + post frames by timestamp. This keeps a real
                # event window instead of whatever happens to remain in deque.
                pre_frames = task.get("pre_frames", [])
                buf_ref = task.get("frame_buffer_ref")
                queued_at = task.get("queued_at", time.time())
                post_deadline = post_deadline + 0.5
                buffered = list(buf_ref) if buf_ref is not None else []
                post_frames = [
                    buffered_frame
                    for frame_ts, buffered_frame in buffered
                    if frame_ts > queued_at and frame_ts <= post_deadline
                ]
                # Decode lazily, one frame at a time, only while the clip is written.
                frames = JpegFrames(pre_frames + post_frames)

                # Try MP4 first. Audio is optional; if MP4 fails, keep GIF as
                # the fallback so Telegram still gets a motion preview.
                mp4_created = False
                mp4_path = os.path.join(label_folder, self._media_name(label, timestamp, ".mp4"))
                msg = self._caption(
                    "{} detected (AV Clip)" if audio_data else "{} detected (Video)",
                    self._label_name(label),
                )
                if person_name:
                    msg += f" ({person_name})"

                # fps must match the rate the frames were *sampled* at, not the rate
                # the stream was decoded at. These come from frame_buffer, which
                # _buffer_clip_frame_if_needed fills at clip_fps during an active
                # window. Writing them at stream_fps (~10 while a window is open)
                # played every real event back at roughly double speed; it only
                # looked right when testing idle, where the two rates happen to match.
                if self.notifier.create_mp4(frames, audio_data, mp4_path, fps=self.clip_fps):
                    self.db.log_event("media", "mp4", 0.0, mp4_path)
                    mp4_created = True

                    media_mode = str(
                        self.runtime_config.get("telegram.media_mode", "mp4")
                    ).lower()
                    if not send_telegram:
                        logging.info(self._local_only_clip_message(event_score, mp4_path))
                    elif media_mode == "mp4":
                        self.notifier.send_telegram(
                            self._telegram_message(msg), mp4_path, bypass_cooldown=bypass_telegram_cooldown
                        )
                    elif media_mode == "preview_mp4":
                        preview_path = os.path.join(label_folder, self._media_name(label, timestamp, "_preview.mp4"))
                        preview_seconds = int(self.runtime_config.get("telegram.preview_seconds", 4))
                        preview_fps = int(self.runtime_config.get("telegram.preview_fps", 4))
                        preview_frames = self._sample_preview_frames(
                            frames, preview_seconds, preview_fps
                        )
                        if self.notifier.create_mp4(
                            preview_frames,
                            None,
                            preview_path,
                            fps=preview_fps,
                            size=self.telegram_preview_size,
                            crf=28,
                            min_size=1_000,
                        ):
                            self.notifier.send_telegram(
                                self._telegram_message(self._caption("{} - local MP4 saved", msg)),
                                preview_path,
                                bypass_cooldown=bypass_telegram_cooldown,
                            )
                            self.db.log_event("media", "mp4_preview", 0.0, preview_path)
                        else:
                            self.notifier.send_telegram(
                                self._telegram_message(self._caption("{} - local MP4 saved", msg)),
                                bypass_cooldown=bypass_telegram_cooldown,
                            )
                    elif media_mode == "snapshot":
                        jpg_path = os.path.join(label_folder, self._media_name(label, timestamp, ".jpg"))
                        self.notifier.send_telegram(
                            self._telegram_message(self._caption("{} - local MP4 saved", msg)),
                            jpg_path,
                            bypass_cooldown=bypass_telegram_cooldown,
                        )
                    elif media_mode == "text":
                        self.notifier.send_telegram(
                            self._telegram_message(self._caption("{} - local MP4 saved", msg)),
                            bypass_cooldown=bypass_telegram_cooldown,
                        )
                    elif media_mode == "none":
                        logging.info(f"Telegram media skipped; local MP4 saved: {mp4_path}")
                    else:
                        logging.warning(f"Unknown telegram.media_mode={media_mode}; sending text only")
                        self.notifier.send_telegram(
                            self._telegram_message(self._caption("{} - local MP4 saved", msg)),
                            bypass_cooldown=bypass_telegram_cooldown,
                        )

                # Fallback to GIF
                gif_created = False
                if not mp4_created:
                    gif_path = os.path.join(label_folder, self._media_name(label, timestamp, ".gif"))
                    if self.notifier.create_gif(frames, gif_path):
                        msg = self._caption("{} detected", self._label_name(label))
                        if person_name:
                            msg += f" ({person_name})"
                        if send_telegram:
                            self.notifier.send_telegram(
                                self._telegram_message(msg), gif_path, bypass_cooldown=bypass_telegram_cooldown
                            )
                        else:
                            logging.info(
                                "Telegram GIF skipped by event score; local GIF saved "
                                f"(score={event_score}, path={gif_path})"
                            )
                        self.db.log_event("media", "gif", 0.0, gif_path)
                        gif_created = True

                # Fallback to JPEG snapshot
                if not mp4_created and not gif_created:
                    jpg_path = os.path.join(label_folder, self._media_name(label, timestamp, ".jpg"))
                    if os.path.exists(jpg_path) and send_telegram:
                        msg = self._caption("{} detected", self._label_name(label))
                        if person_name:
                            msg += f" ({person_name})"
                        self.notifier.send_telegram(
                            self._telegram_message(msg), jpg_path, bypass_cooldown=bypass_telegram_cooldown
                        )
                        self.db.log_event("media", "jpg_notify", 0.0, jpg_path)

                self.notification_queue.task_done()
                self._run_scheduled_cleanup(time.time())
            except queue.Empty:
                self._run_scheduled_cleanup(time.time())
                continue
            except Exception as e:
                logging.error(f"Notification worker error: {e}")

    def stop(self) -> None:
        self.running = False
