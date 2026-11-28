"""Background status monitor: heartbeat, sabotage detection, day/night profiles."""

import logging
import os
import statistics
import threading
import time
from datetime import date, datetime

import requests

from .face_result import summarise_face_labels
from .mdns_resolver import resolve_camera_url
from .messages import translate


class StatusMonitor(threading.Thread):
    """
    Background thread for polling ESP32 status without blocking the video stream.
    Handles IR status, Audio status, Health checks, and SABOTAGE WATCHDOG.
    """

    def __init__(self, runtime_config, mqtt_client, notifier, db, shared_state, http_session=None, stats=None, camera=None):
        super().__init__(name="StatusMonitor")
        self.runtime_config = runtime_config
        self.mqtt_client = mqtt_client
        self.notifier = notifier
        self.db = db
        self.shared_state = shared_state  # {'last_frame': timestamp}
        self.stats = stats
        self.daemon = True
        self.running = True

        self.http_session = http_session or requests.Session()
        # /settings is behind basic auth; only the camera client carries the
        # credentials (a plain session gets 401), plus retries and mDNS refresh.
        self.camera = camera

        # Polling intervals
        config = runtime_config.get_all()
        self.status_interval = config.get("ir_control", {}).get("poll_interval", 10)
        self.health_interval = 3600
        self.adaptive_interval = 60
        self.heartbeat_interval = 5

        # Timers
        self.last_status = 0
        self.last_health = 0
        self.last_adaptive = 0
        self.last_heartbeat = 0

        # State
        self.current_rssi = 0
        self.current_lux = -1.0
        self.current_profile = "UNKNOWN"
        self.sabotage_triggered = False

        # Profile hysteresis — prevents oscillation at lux thresholds
        # Seconds in manual exposure before handing control back to auto. The
        # off-write is what breaks the wedge; give the sensor a few frames in
        # manual before re-arming AEC/AGC so the loop restarts from a clean state.
        self._unwedge_settle_seconds = 2.0

        self._pending_profile: str | None = None
        self._pending_since: float = 0.0
        self._profile_confirm_seconds: int = 90
        self._profile_apply_disabled_logged = False

        # Daily summary
        data_dir = os.environ.get("A12_DATA_DIR") or os.environ.get("A12_CONFIG_DIR")
        self._daily_summary_state_path = (
            os.path.join(data_dir, "daily_summary_date.txt") if data_dir else None
        )
        self._last_daily_date: date | None = self._load_daily_summary_date()
        # Memory monitor: sampled once per calendar day (and at startup).
        self._last_memory_date: date | None = None
        self._last_memory_mib: float | None = None
        # Resource monitoring
        self.resource_check_interval = 60
        self.last_resource_check = 0
        self._resource_alert_sent = False

        # Health restart tracking. Firmware power_health is based on lifetime counters,
        # so alert only when the counter increases or uptime is freshly short.
        self._last_total_restarts: int | None = None

        # Health alert state. The camera reports the same degraded issues on every
        # hourly poll for as long as they last, so alert only on the way into
        # degraded (or when a new issue joins), and once more on the way out.
        # None = no alert outstanding; otherwise the issues of the last degraded poll.
        self._health_alert_issues: frozenset[str] | None = None

        # Newer firmware puts ambient_light_lux and uptime_seconds in /health, so
        # the fast poll can skip the much larger /status. Learned from the last
        # /health reply; older firmware without the key keeps polling /status.
        self._health_has_lux = False

    def _camera_url(self, *, force: bool = False) -> str:
        return resolve_camera_url(self.runtime_config.get("camera_url"), force=force)

    def _run_watchdog(self, current_time: float) -> None:
        """Heartbeat and stream watchdog."""
        self.mqtt_client.publish("camera/status/heartbeat", "ON")

        last_frame = self.shared_state.get("last_frame", current_time)
        stream_lag = current_time - last_frame

        timeout = self.runtime_config.get("security.sabotage_timeout", 60.0)

        if stream_lag > timeout:
            if not self.sabotage_triggered:
                logging.error(f"SABOTAGE DETECTED! Stream lost for {stream_lag:.1f}s")
                self.mqtt_client.publish("camera/status/sabotage", "ON")
                self.mqtt_client.publish("camera/status/connection", "offline")

                if self.runtime_config.get("security.mode") == "SECURITY":
                    # bypass_cooldown: this is the highest-priority alert the system
                    # has, and it was the only one subject to the global Telegram
                    # cooldown — the *less* urgent MONITOR message below always
                    # bypassed it. A routine clip sent a minute earlier silently
                    # swallowed the sabotage alarm.
                    self.notifier.send_telegram(
                        f"SABOTAGE! Camera signal lost ({int(stream_lag)}s)!",
                        bypass_cooldown=True,
                        critical=True,
                    )
                    self.mqtt_client.publish("camera/alarm/trigger", "ON")
                else:
                    self.notifier.send_telegram(
                        f"Camera stream lost ({int(stream_lag)}s) — reconnecting...",
                        bypass_cooldown=True,
                        critical=True,
                    )

                self.sabotage_triggered = True
        else:
            if self.sabotage_triggered:
                logging.info("Stream recovered (Sabotage cleared)")
                self.mqtt_client.publish("camera/status/sabotage", "OFF")
                self.mqtt_client.publish("camera/status/connection", "online")
                # Pairs with the loss alert above: suppressing the recovery message
                # leaves an operator staring at an unresolved alarm.
                self.notifier.send_telegram("Camera signal recovered.", bypass_cooldown=True, critical=True)
                self.sabotage_triggered = False

            self.mqtt_client.publish("camera/status/connection", "online")

    def run(self) -> None:
        logging.info("Status Monitor started (Watchdog + Day/Night active)")
        while self.running:
            # One unhandled exception used to take this whole thread down, and with
            # it the sabotage watchdog, the heartbeat, day/night profiles and the
            # resource alerts — permanently, while the process kept running and the
            # logs kept looking healthy. A camera that went dark after that was
            # never reported. HAMonitor and AudioMonitor already guard their loops;
            # this one was the exception.
            try:
                current_time = time.time()

                if current_time - self.last_heartbeat > self.heartbeat_interval:
                    self._run_watchdog(current_time)
                    self.last_heartbeat = current_time

                # Not on the status_interval timer: a blind camera should not
                # wait out a poll period before anything is attempted.
                self._service_unwedge_request()

                if current_time - self.last_status > self.status_interval:
                    self._poll_status()
                    self._run_day_night_logic()
                    self.last_status = current_time

                if current_time - self.last_adaptive > self.adaptive_interval:
                    self._run_adaptive_logic()
                    self._check_daily_summary()
                    self._check_memory()
                    self._check_nuki_hub(current_time)
                    self.last_adaptive = current_time

                if current_time - self.last_resource_check > self.resource_check_interval:
                    self._check_resources()
                    self.last_resource_check = current_time

                if current_time - self.last_health > self.health_interval:
                    self._check_health()
                    self.last_health = current_time
            except Exception as e:
                # Timestamps were already advanced for whatever ran, so a failing
                # sub-check cannot spin: the next iteration waits out its interval.
                logging.exception(f"Status Monitor iteration failed: {e}")

            time.sleep(1)

    def _service_unwedge_request(self) -> None:
        """Rewrite the camera's AEC/AGC registers when the pipeline asks.

        This runs here rather than in the pipeline because a wedged exposure
        loop keeps the stream perfectly alive: __main__ stays blocked inside
        process_stream() and never reaches its own recovery hook, and the
        decode callback must not block on HTTP. Re-applying the day/night
        profile is not a substitute — the 06:00 NIGHT->DUSK switch on
        2026-09-12 moved brightness 5.0 -> 64.1 and restored no detail at all.
        """
        if not self.shared_state.pop("unwedge_camera", False):
            return
        if self.camera is None:
            # Misconfiguration, not a camera fault — but staying silent would
            # look exactly like a recovery that ran and did not help.
            logging.error("AEC/AGC unwedge requested but no camera client is wired")
            self.shared_state["unwedge_write_failed"] = True
            return

        # Dropping out of auto is the write that actually clears the wedge
        # (verified 2026-09-12: detail returned on this write alone).
        ok = self.camera.set_camera_settings(
            {"aec": 0, "agc": 0, "agc_gain": 0, "aec_value": 300}
        )
        if ok:
            time.sleep(self._unwedge_settle_seconds)
            # Hand exposure back to the profile's full-auto control. If only
            # this half fails the camera is left on a fixed exposure, so the
            # failure still has to be reported and retried.
            ok = self.camera.set_camera_settings({"aec": 1, "agc": 1})

        if ok:
            logging.warning("AEC/AGC rewritten to clear a suspected exposure wedge")
        else:
            # Port 80 is starved while port 81 streams, so these writes really
            # do time out. A write that never landed proves nothing about the
            # exposure loop — tell the pipeline so it refunds the attempt.
            logging.error("AEC/AGC unwedge write did not reach the camera")
            self.shared_state["unwedge_write_failed"] = True

    def _run_day_night_logic(self) -> None:
        """Switch camera profiles based on lux, with 90s hysteresis to prevent oscillation."""
        if self.current_lux < 0:
            return

        profiles = self.runtime_config.get("camera_profiles")
        if not profiles:
            return
        if not profiles.get("apply_from_a12", False):
            if not self._profile_apply_disabled_logged:
                logging.info("A12 camera profile writes disabled; firmware owns DAY/DUSK/NIGHT profiles")
                self._profile_apply_disabled_logged = True
            return

        thresholds = profiles.get("thresholds", {})
        day_thresh = thresholds.get("lux_day_threshold", 250.0)
        dusk_thresh = thresholds.get("lux_dusk_threshold", 5.0)

        if self.current_lux < dusk_thresh:
            target_profile = "NIGHT"
        elif self.current_lux > day_thresh:
            target_profile = "DAY"
        else:
            target_profile = "DUSK"

        if target_profile == self.current_profile:
            self._pending_profile = None
            return

        # Different profile required — require stable reading for confirm_seconds before switching
        if self._pending_profile != target_profile:
            self._pending_profile = target_profile
            self._pending_since = time.time()
            logging.debug(
                f"Profile {target_profile} pending "
                f"(lux={self.current_lux:.2f}, current={self.current_profile})"
            )
            return

        if time.time() - self._pending_since < self._profile_confirm_seconds:
            return

        # Stable for confirm_seconds — apply
        logging.info(
            f"Switching to {target_profile} profile "
            f"(Lux: {self.current_lux:.2f}, stable {self._profile_confirm_seconds}s)"
        )
        settings = profiles.get(target_profile)
        if settings:
            try:
                camera_url = self._camera_url()
                resp = self.http_session.post(
                    f"{camera_url}/settings", json=settings, timeout=5
                )
                if resp.status_code == 200:
                    logging.info(f"Camera profile {target_profile} applied")
                    self.current_profile = target_profile
                    self._pending_profile = None
                    self.mqtt_client.publish("camera/status/profile", target_profile)
                else:
                    logging.error(f"Failed to apply profile: {resp.status_code}")
            except Exception as e:
                logging.error(f"Error applying profile: {e}")

    def _poll_status(self) -> None:
        try:
            camera_url = self._camera_url()

            if self.runtime_config.get("ir_control", {}).get("enabled", False):
                try:
                    resp = self.http_session.get(f"{camera_url}/ir-status", timeout=5)
                    if resp.status_code == 200:
                        data = resp.json()
                        self.current_lux = data.get("lux", -1.0)
                        self.mqtt_client.publish("ir/status", resp.text)
                except Exception as e:
                    logging.debug(f"IR poll failed: {e}")
            else:
                # Both values the fast poll needs are in /health on firmware that
                # reports ambient_light_lux there; /status is ~190 keys for two.
                endpoint = "health" if self._health_has_lux else "status"
                try:
                    resp = self.http_session.get(f"{camera_url}/{endpoint}", timeout=5)
                    if resp.status_code == 200:
                        data = resp.json()
                        if endpoint == "health":
                            # Firmware rolled back to one without the key: fall
                            # back to /status from the next poll on. No alerting
                            # here — that stays on the hourly _check_health.
                            self._health_has_lux = "ambient_light_lux" in data
                        self._apply_light_and_uptime(data)
                except Exception as e:
                    logging.debug(f"Status poll ({endpoint}) failed: {e}")

            if self.runtime_config.get("audio_enabled", False):
                try:
                    resp = self.http_session.get(f"{camera_url}/audio-status", timeout=5)
                    if resp.status_code == 200:
                        self.mqtt_client.publish("audio/status", resp.text)
                except Exception as e:
                    logging.debug(f"Audio poll failed: {e}")

        except Exception as e:
            logging.error(f"Status polling error: {e}")
            time.sleep(5)

    def _apply_light_and_uptime(self, data: dict) -> None:
        """Take ambient light and detect a camera reboot from /status or /health."""
        self.current_lux = data.get("ambient_light_lux", -1.0)
        # Detect camera reboot: uptime < 3 min means NVS values are stale.
        # Reset current_profile so _run_day_night_logic re-applies the profile.
        uptime = data.get("uptime_seconds", 9999)
        if uptime < 180 and self.current_profile != "UNKNOWN":
            logging.info(
                f"Camera reboot detected (uptime={uptime}s) — "
                "resetting profile for re-application"
            )
            self.current_profile = "UNKNOWN"
            self._pending_profile = None

    @staticmethod
    def _parse_issues(raw) -> frozenset[str]:
        """The firmware sends issues as one comma-separated string."""
        if isinstance(raw, (list, tuple)):
            items = [str(item) for item in raw]
        else:
            items = str(raw or "").split(",")
        issues = frozenset(item.strip() for item in items if item.strip())
        return issues or frozenset({"unknown"})

    def _alert_health(self, health: dict) -> None:
        """Telegram on the transition into degraded, on a new issue, and on recovery.

        Every degraded poll is still logged; only the operator message is
        de-duplicated. A send that did not leave (rate limit, Telegram down)
        does not update the state, so the next hourly poll tries again.
        """
        status = health.get("overall_health")
        if status == "degraded":
            issues = self._parse_issues(health.get("issues"))
            issues_text = ", ".join(sorted(issues))
            msg = f"ESP32 Health Warning: {issues_text}"
            logging.warning(msg)
            previous = self._health_alert_issues
            if previous is None or not issues <= previous:
                sent = self.notifier.send_telegram(msg, bypass_cooldown=True)
                if sent is False:
                    return
            # Track the current set (not a union): an issue that clears and
            # later returns is news again.
            self._health_alert_issues = issues
        elif status == "ok" and self._health_alert_issues is not None:
            msg = f"ESP32 health is back to ok (was: {', '.join(sorted(self._health_alert_issues))})."
            logging.info(msg)
            sent = self.notifier.send_telegram(msg, bypass_cooldown=True)
            if sent is not False:
                self._health_alert_issues = None

    def _check_health(self) -> None:
        try:
            camera_url = self._camera_url()
            resp = self.http_session.get(f"{camera_url}/health", timeout=5)
            if resp.status_code == 200:
                health = resp.json()
                self.db.log_event("health", "check", 0.0, str(health))

                self.current_rssi = health.get("wifi_rssi", 0)
                self.mqtt_client.publish("rssi", str(self.current_rssi))

                self._health_has_lux = "ambient_light_lux" in health
                self._alert_health(health)

                total_restarts = int(health.get("total_restarts", 0) or 0)
                uptime_seconds = int(health.get("uptime_seconds", 0) or 0)
                restarts_increased = (
                    self._last_total_restarts is not None
                    and total_restarts > self._last_total_restarts
                )
                self._last_total_restarts = total_restarts

                if health.get("power_health") == "suspect":
                    if restarts_increased or uptime_seconds < 3600:
                        msg = (
                            "ESP32 Power Warning: "
                            f"reason={health.get('last_restart_reason_name', 'unknown')} "
                            f"total_restarts={total_restarts} "
                            f"poweron={health.get('power_restarts_poweron', 0)} "
                            f"brownout={health.get('power_restarts_brownout', 0)} "
                            f"uptime={uptime_seconds}s"
                        )
                        self.notifier.send_telegram(msg, bypass_cooldown=True)
                        logging.warning(msg)
                    else:
                        logging.info(
                            "Suppressing historical ESP32 power_health=suspect "
                            "(total_restarts=%s, uptime=%ss)",
                            total_restarts,
                            uptime_seconds,
                        )
        except Exception as e:
            logging.error(f"Health check failed: {e}")

    def _run_adaptive_logic(self) -> None:
        if self.current_rssi == 0:
            return

        if self.current_rssi < -80:
            logging.warning(f"Weak signal ({self.current_rssi} dBm)")
        elif self.current_rssi > -60:
            logging.debug(f"Strong signal ({self.current_rssi} dBm)")

    def _check_resources(self) -> None:
        """Check container memory via cgroup v2, alert via Telegram if critical."""
        try:
            mem_current = int(open("/sys/fs/cgroup/memory.current").read())
            mem_max_raw = open("/sys/fs/cgroup/memory.max").read().strip()
            if mem_max_raw == "max":
                return

            mem_max = int(mem_max_raw)

            # Subtract inactive page cache to match docker stats working set
            inactive_file = 0
            try:
                for line in open("/sys/fs/cgroup/memory.stat"):
                    if line.startswith("inactive_file "):
                        inactive_file = int(line.split()[1])
                        break
            except Exception:
                pass

            mem_used = max(0, mem_current - inactive_file)
            mem_pct = mem_used / mem_max * 100
            mem_mb = mem_used // (1024 * 1024)
            max_mb = mem_max // (1024 * 1024)

            self.mqtt_client.publish("camera/status/mem_mb", str(mem_mb), retain=True)
            self.mqtt_client.publish("camera/status/mem_pct", f"{mem_pct:.0f}", retain=True)

            if mem_pct > 85:
                if not self._resource_alert_sent:
                    msg = (
                        f"A12 resource warning\n"
                        f"RAM: {mem_mb}/{max_mb} MB ({mem_pct:.0f}%)\n"
                        f"Consider reducing clip buffer or raising mem_limit in compose."
                    )
                    logging.warning(msg)
                    self.notifier.send_telegram(msg, bypass_cooldown=True)
                    self._resource_alert_sent = True
            elif mem_pct < 70:
                self._resource_alert_sent = False

        except FileNotFoundError:
            pass
        except Exception as e:
            logging.debug(f"Resource check error: {e}")

    def _check_nuki_hub(self, now: float) -> None:
        """One message when Nuki Hub or the lock stops answering, one when it
        is back: without them the door opens neither by face nor by /od."""
        watch = getattr(self, "nuki_watch", None)
        if watch is None:
            return
        for event, minutes in watch.check(now):
            logging.warning(f"Nuki Hub watch: {event} ({minutes} min)")
            if event == "hub_silent":
                text = "Nuki Hub has been silent for {} min: the door opens neither by face nor by /od.".format(minutes)
            elif event == "hub_back":
                text = "Nuki Hub is answering again (out for {} min).".format(minutes)
            elif event == "lock_lost":
                text = "Nuki Hub cannot reach the lock for {} min: the door opens neither by face nor by /od.".format(minutes)
            else:
                text = "Nuki Hub reaches the lock again (lost for {} min).".format(minutes)
            self.notifier.send_telegram(text, bypass_cooldown=True, critical=True)

    def _load_daily_summary_date(self) -> date | None:
        if not self._daily_summary_state_path:
            return None
        try:
            with open(self._daily_summary_state_path, "r", encoding="utf-8") as handle:
                value = handle.read().strip()
            return date.fromisoformat(value) if value else None
        except FileNotFoundError:
            return None
        except Exception as e:
            logging.debug(f"Failed to load daily summary state: {e}")
            return None

    def _save_daily_summary_date(self, sent_date: date) -> None:
        if not self._daily_summary_state_path:
            return
        try:
            with open(self._daily_summary_state_path, "w", encoding="utf-8") as handle:
                handle.write(sent_date.isoformat())
        except Exception as e:
            logging.debug(f"Failed to save daily summary state: {e}")

    def _check_daily_summary(self) -> None:
        """Send daily stats summary at 8:00 AM (once per calendar day)."""
        now = datetime.now()
        today = date.today()
        if now.hour >= 8 and self._last_daily_date != today:
            # Only record the day once it actually went out. send_telegram()
            # returns False inside its 429 rate-limit window, and a summary
            # marked sent is never retried — one 429 at 08:00 used to lose the
            # day's summary permanently while the state file claimed delivery.
            if not self._send_daily_summary():
                return
            self._last_daily_date = today
            self._save_daily_summary_date(today)

    @staticmethod
    def read_process_memory_mib() -> float | None:
        """Anonymous memory in MiB: cgroup memory.stat anon, else VmRSS."""
        try:
            with open("/sys/fs/cgroup/memory.stat", encoding="utf-8") as handle:
                for line in handle:
                    key, _, value = line.partition(" ")
                    if key == "anon":
                        return int(value) / 1048576
        except (OSError, ValueError):
            pass
        try:
            with open("/proc/self/status", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) / 1024
        except (OSError, ValueError, IndexError):
            pass
        return None

    def _check_memory(self) -> None:
        """Log memory once per day; one warning per day above the threshold."""
        today = date.today()
        if self._last_memory_date == today:
            return
        mib = self.read_process_memory_mib()
        if mib is None:
            return
        self._last_memory_date = today
        self._last_memory_mib = mib
        if self.db:
            self.db.log_event("health", "memory", round(mib, 1))
        limit = float(self.runtime_config.get("memory_warn_mib", 800.0) or 0.0)
        if limit > 0 and mib > limit:
            text = "A12 memory is {} MiB (limit for warning: {} MiB). Check for a leak; a restart clears it.".format(
                f"{mib:.0f}", f"{limit:.0f}"
            )
            self.notifier.send_telegram(text)

    def _door_summary(self, count_type, t) -> str | None:
        """One line on the door's last 24 h, or None when nothing touched it.

        A slow lock shows up here as a rising median before it turns into
        missed openings, so the answer time is reported next to the counts.
        """
        opened = count_type("unlock")
        failed = count_type("unlock_failed")
        external = count_type("unlock_external")
        if not (opened or failed or external):
            return None
        line = t("Door (24h): {} opened / {} not confirmed / {} from outside A12").format(
            opened, failed, external
        )
        values_since = getattr(self.db, "get_event_values_since", None)
        if opened and values_since is not None:
            # Rows from before the answer time was stored carry a flat 1.0; a
            # measured time is a float difference and never exactly that.
            seconds = sorted(
                v for v in values_since("unlock", time.time() - 86400) if v > 0 and v != 1.0
            )
            if seconds:
                line += " " + t("(lock answered in {} s median, {} s slowest)").format(
                    f"{statistics.median(seconds):.1f}", f"{seconds[-1]:.1f}"
                )
        return line

    def _send_daily_summary(self) -> bool:
        """True only if the summary was actually delivered."""
        if not self.stats:
            return False
        summary = self.stats.get_summary()
        uptime = summary.get("session", {}).get("uptime_formatted", "?")

        counts = {}
        if self.db and hasattr(self.db, "get_event_counts_since"):
            counts = self.db.get_event_counts_since(time.time() - 86400)

        def count_type(event_type: str) -> int:
            return sum(value for (typ, _label), value in counts.items() if typ == event_type)

        # The summary is assembled from parts, so it cannot be looked up as one
        # sentence on the way out like an alert can — each label is rendered
        # here instead. Source text is English; messages.py holds the Czech.
        def t(text: str) -> str:
            return translate(text, self.notifier.language())

        summary_items = [
            ("PIR/HA triggers", count_type("ha_sensor")),
            ("Local clips", counts.get(("detection", "motion"), 0)),
            ("Confirmed person", counts.get(("detection", "person"), 0)),
            ("Dog", counts.get(("detection", "dog"), 0)),
            ("Audio alerts", counts.get(("audio", "LOUD_NOISE"), 0)),
            # Stalls are persisted to the events DB precisely because the docker
            # log rotates them away; leaving them out of the summary would mean
            # nobody ever sees them without querying SQLite by hand.
            ("Stream interruptions", count_type("stream_stall")),
        ]
        event_lines = "\n".join(
            f"  {t(label)}: {value}x" for label, value in summary_items if value > 0
        ) or f"  {t('(none)')}"

        msg = (
            f"{t('A12 daily summary')}\n"
            f"Uptime: {uptime}\n"
            f"{t('Events (24h):')}\n{event_lines}"
        )
        scorer_summary = summary.get("scorer", {})
        if scorer_summary.get("requests", 0) or scorer_summary.get("fallbacks", 0):
            # Scorer counters are cumulative since process start, unlike the 24h
            # event counts above — say so instead of implying a daily window.
            failures = scorer_summary.get("transport_failures", 0) + scorer_summary.get(
                "http_errors", 0
            )
            msg += "\n" + t(
                "Scorer (since start): {} OK / {} errors / {} fallbacks, p95 {}s"
            ).format(
                scorer_summary.get("successes", 0),
                failures,
                scorer_summary.get("fallbacks", 0),
                f"{scorer_summary.get('request_seconds_p95', 0):.2f}",
            )
        face_enabled = self.runtime_config.get("face_recognition.enabled", False)
        if face_enabled:
            faces = summarise_face_labels(counts)
            # Strangers and unreadable frames are reported apart on purpose: a
            # large no_face count beside a small stranger count means the alerts
            # are driven by frames nothing could be read from, not by people.
            if any(faces.values()):
                msg += "\n" + t(
                    "Faces (24h): {} known / {} strangers / {} with no readable face"
                ).format(faces["resident"], faces["stranger"], faces["no_face"])
        door = self._door_summary(count_type, t)
        if door:
            msg += "\n" + door
        memory_mib = getattr(self, "_last_memory_mib", None)
        if memory_mib is not None:
            msg += "\n" + t("Memory: {} MiB").format(f"{memory_mib:.0f}")
        if not self.notifier.send_telegram(msg, bypass_cooldown=True):
            logging.warning(
                "Daily summary could not be delivered — will retry on the next "
                "tick rather than record the day as done"
            )
            return False
        logging.info("Daily summary sent")
        return True

    def stop(self) -> None:
        self.running = False
