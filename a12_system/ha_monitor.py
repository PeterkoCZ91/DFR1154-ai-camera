"""Home Assistant sensor polling for motion/door sensor fusion."""

import logging
import threading
import time
from typing import Callable, Optional

import requests


class OutageTracker:
    """Per-entity outage state: one alert once an entity has been unavailable
    or unknown for `threshold_seconds`, and one more when it comes back.

    `notify(kind, entity_id, state)` returns True when the message was
    delivered. kind is "down" (state = the bad state) or "recovered"
    (state = the new state). Only a delivered message changes state, so a
    failed send is retried after `retry_seconds`.
    """

    BAD_STATES = frozenset(("unavailable", "unknown"))

    def __init__(self, threshold_seconds: float, retry_seconds: float = 60.0):
        self.threshold = float(threshold_seconds)
        self.retry_seconds = float(retry_seconds)
        self._down_since: dict[str, float] = {}
        # Entities whose outage alert was delivered and whose recovery is not yet delivered.
        self._alerted: set[str] = set()
        self._retry_at: dict[tuple[str, str], float] = {}

    def _send(self, notify: Callable, kind: str, entity_id: str, state: str, now: float) -> bool:
        if self._retry_at.get((kind, entity_id), 0.0) > now:
            return False
        if notify(kind, entity_id, state):
            self._retry_at.pop((kind, entity_id), None)
            return True
        self._retry_at[(kind, entity_id)] = now + self.retry_seconds
        return False

    def observe(self, entity_id: str, state: Optional[str], now: float, notify: Callable) -> None:
        if state is None or state in self.BAD_STATES:
            since = self._down_since.setdefault(entity_id, now)
            if entity_id not in self._alerted and now - since >= self.threshold:
                if self._send(notify, "down", entity_id, str(state), now):
                    self._alerted.add(entity_id)
            return

        self._down_since.pop(entity_id, None)
        if entity_id in self._alerted and self._send(notify, "recovered", entity_id, state, now):
            self._alerted.discard(entity_id)


class HAMonitor(threading.Thread):
    """Background thread polling HA sensors, triggering callbacks on state changes."""

    # Class-level defaults so a monitor built without __init__ (tests) still polls.
    outage_entities: list[str] = []
    _watch_states: Optional[dict[str, dict]] = None
    _outage: Optional[OutageTracker] = None

    def __init__(
        self,
        config: dict,
        callback: Optional[Callable] = None,
        outage_callback: Optional[Callable] = None,
    ):
        super().__init__(name="HAMonitor")
        self.config = config
        self.callback = callback
        self.daemon = True
        self.running = False

        self.ha_url = config.get("home_assistant_url", "http://homeassistant.local:8123")
        self.ha_token = config.get("home_assistant_token")

        if not self.ha_token:
            logging.error("HA Monitor: No Home Assistant token configured!")
            return

        self.headers = {
            "Authorization": f"Bearer {self.ha_token}",
            "Content-Type": "application/json",
        }

        self.poll_interval = config.get("ha_poll_interval", 1.0)
        self.monitored_sensors: list[str] = config.get("ha_monitored_sensors", [])

        # Outage alert: the trigger sensors plus the Nuki lock. Read from the
        # same /api/states answer, so it costs no extra HTTP request.
        lock_entity = config.get("nuki_lock_entity_id") or "lock.nuki_smart_lock"
        self.outage_entities: list[str] = list(dict.fromkeys(self.monitored_sensors + [lock_entity]))
        self._watch_states: Optional[dict[str, dict]] = None
        self._outage: Optional[OutageTracker] = None
        if outage_callback and config.get("ha_outage_alert_enabled", True):
            self._outage = OutageTracker(config.get("ha_outage_alert_threshold_seconds", 1800.0))
            self.outage_callback = outage_callback

        # State tracking
        self.sensor_states: dict[str, str] = {}
        self.sensor_last_active: dict[str, float] = {}
        # Last poll HA actually answered. A sensor that was "on" when HA went
        # away would otherwise stay "on" forever and hold every PIR window open.
        self._last_ok_at = 0.0
        self.max_state_age_seconds = float(config.get("ha_state_max_age_seconds", 30.0))

        logging.info(f"HA Monitor initialized (polling every {self.poll_interval}s)")
        logging.info(f"   Monitoring {len(self.monitored_sensors)} sensors")

    def _get_sensor_states(self) -> dict[str, dict]:
        """Fetch current states of monitored sensors from HA."""
        try:
            response = requests.get(
                f"{self.ha_url}/api/states",
                headers=self.headers,
                timeout=5,
            )
            if response.status_code == 200:
                all_states = response.json()
                self._last_ok_at = time.monotonic()
                self._watch_states = {
                    s["entity_id"]: s
                    for s in all_states
                    if s.get("entity_id") in self.outage_entities
                }
                return {
                    s["entity_id"]: s
                    for s in all_states
                    if s.get("entity_id") in self.monitored_sensors
                }
            else:
                logging.warning(f"HA API returned status {response.status_code}")
                self._watch_states = None
                return {}
        except requests.exceptions.Timeout:
            logging.warning("HA API timeout")
            self._watch_states = None
            return {}
        except Exception as e:
            logging.error(f"HA API error: {e}")
            self._watch_states = None
            return {}

    def _notify_outage(self, kind: str, entity_id: str, state: str) -> bool:
        logging.warning(f"HA outage: {entity_id} {kind} ({state})")
        try:
            return bool(self.outage_callback(kind, entity_id, state))
        except Exception as e:
            logging.error(f"HA outage callback error: {e}")
            return False

    def _check_outages(self) -> None:
        """Feed this poll's entity states to the outage tracker. A failed poll
        (no HA answer) is no observation, so it neither starts nor ends an outage."""
        if self._outage is None or not self._watch_states:
            return
        now = time.monotonic()
        for entity_id in self.outage_entities:
            state_obj = self._watch_states.get(entity_id)
            if state_obj is None:
                continue
            self._outage.observe(entity_id, state_obj.get("state"), now, self._notify_outage)

    def run(self) -> None:
        logging.info("HA Monitor thread started")
        self.running = True

        # Initialize states
        initial_states = self._get_sensor_states()
        for entity_id, state_obj in initial_states.items():
            self.sensor_states[entity_id] = state_obj.get("state")
            friendly_name = state_obj.get("attributes", {}).get("friendly_name", entity_id)
            logging.info(f"   Sensor: {friendly_name}: {self.sensor_states[entity_id]}")

        while self.running:
            try:
                current_states = self._get_sensor_states()
                self._check_outages()

                for entity_id, state_obj in current_states.items():
                    new_state = state_obj.get("state")
                    old_state = self.sensor_states.get(entity_id, "unknown")

                    if new_state in ("unavailable", "unknown", None):
                        # Remember it so a stale "on" is dropped, but a lost
                        # sensor is not an event: no callback.
                        if old_state == "on":
                            logging.info(f"HA Sensor: {entity_id} -> {new_state} (was on)")
                        self.sensor_states[entity_id] = new_state
                        continue

                    if old_state != new_state:
                        friendly_name = state_obj.get("attributes", {}).get("friendly_name", entity_id)
                        attributes = state_obj.get("attributes", {})

                        logging.info(f"HA Sensor: {friendly_name} -> {new_state}")
                        self.sensor_states[entity_id] = new_state

                        if new_state == "on":
                            self.sensor_last_active[entity_id] = time.time()

                        if self.callback:
                            try:
                                self.callback(
                                    entity_id=entity_id,
                                    sensor_name=friendly_name,
                                    old_state=old_state,
                                    new_state=new_state,
                                    attributes=attributes,
                                )
                            except Exception as e:
                                logging.error(f"HA callback error: {e}")

                time.sleep(self.poll_interval)

            except Exception as e:
                logging.error(f"HA Monitor error: {e}")
                time.sleep(5)

    def stop(self) -> None:
        logging.info("HA Monitor stopping...")
        self.running = False

    def get_current_states(self) -> dict[str, str]:
        return self.sensor_states.copy()

    def _state_fresh(self) -> bool:
        """True while HA keeps answering; stale states must not count as active."""
        return time.monotonic() - self._last_ok_at <= self.max_state_age_seconds

    def is_any_sensor_active(self) -> bool:
        """Check if any monitored binary sensor is currently active."""
        if not self._state_fresh():
            return False
        return any(state == "on" for state in self.sensor_states.values())

    def get_active_sensors(self) -> list[str]:
        """Get entity IDs of sensors that are currently active."""
        if not self._state_fresh():
            return []
        return [
            entity_id
            for entity_id, state in self.sensor_states.items()
            if state == "on"
        ]

    def is_any_sensor_recently_active(self, window_seconds: float = 10.0) -> bool:
        """Check if any sensor was active within the time window."""
        current_time = time.time()
        return any(
            (current_time - t) <= window_seconds
            for t in self.sensor_last_active.values()
        )

    def get_recently_active_sensors(self, window_seconds: float = 10.0) -> list[str]:
        """Get entity IDs of sensors active within the time window."""
        current_time = time.time()
        return [
            entity_id
            for entity_id, t in self.sensor_last_active.items()
            if (current_time - t) <= window_seconds
        ]
