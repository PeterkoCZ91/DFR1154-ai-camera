"""Openings the lock made on someone else's say-so, read from its activity log.

A phone opens the door over Bluetooth straight to the lock: neither HA nor A12
sends anything. Unlatching an unlocked lock ends in the same `unlocked` state,
so the HA lock entity often never shows it. The lock's own activity log does:
Nuki Hub publishes it (needs the lock PIN and "Publish authorization log") as a
JSON list of entries such as

    {"authorizationName": "Phone", "type": "LockAction", "action": "Unlatch",
     "timeYear": 2026, "timeMonth": 10, "timeDay": 20,
     "timeHour": 18, "timeMinute": 30, "timeSecond": 55, ...}

with the time in UTC. Face unlock uses the latest such opening to stay quiet
while the resident walks in through a door their phone already opened.

The lock keeps its own clock, and it drifts: +9 s on 2026-10-28, -25 s right
after Nuki Hub set it the next day. Nuki Hub's state JSON carries the lock's
`currentTime`, so the offset is measured from it and taken off every entry;
otherwise A12's own opening reads as someone else's.
"""

import json
import logging
import threading
import statistics
import time
from collections import deque
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional, Tuple

OPENING_ACTIONS = frozenset({"unlatch", "unlock", "locknagounlatch", "lockngounlatch"})
# Lock actions (the door going locked, by a phone's geofence, a button, auto-lock,
# HA ...): logged for the record, they never open anything.
LOCK_ACTIONS = frozenset({"lock", "locknago", "lockngo", "fulllock"})
# An entry older than this is history (a retained log read after a restart),
# not an opening worth telling anyone about.
ANNOUNCE_MAX_AGE_SECONDS = 120.0
# The offset is the median of this many recent readings of the lock's clock,
# so one reading delayed in Nuki Hub does not move it.
CLOCK_SAMPLES = 5


class NukiActivity:
    def __init__(
        self,
        own_names: Iterable[str] = ("NukiHub",),
        on_opening: Optional[Callable[[str, str, float, bool], None]] = None,
        clock=time.time,
        on_lock: Optional[Callable[[str, str, str, float, bool], None]] = None,
    ):
        # Openings A12 asked for go through Nuki Hub and carry its name; those
        # are A12's own and must not count as "someone else opened".
        self.own_names = frozenset(str(n).strip().lower() for n in own_names if str(n).strip())
        self._lock = threading.Lock()
        self._last: Optional[Tuple[float, str, str]] = None  # (epoch, who, action)
        # The newest opening A12 itself asked for and the lock's verdict on it
        # ("success", "busy", "motorBlocked"...): the lock answers a command
        # HA accepted with a plain `success` even when the motor then blocks.
        self._own: Optional[Tuple[float, str]] = None  # (epoch, completionStatus)
        # When the last log of any content arrived (our clock): lets a caller
        # that asked Nuki Hub for a fresh one see that it came.
        self.received_at = 0.0
        # Called once per new successful opening as (who, action, epoch,
        # is_own); the log repeats entries, so `index` says which are new.
        self.on_opening = on_opening
        # Called once per new successful lock action as
        # (who, action, trigger, epoch, is_own).
        self.on_lock = on_lock
        self._clock = clock
        self._announced = deque(maxlen=64)
        self._lock_announced = deque(maxlen=64)
        # Lock clock minus ours, in seconds; 0 until Nuki Hub reports it.
        self.clock_offset = 0.0
        self._clock_samples = deque(maxlen=CLOCK_SAMPLES)
        # Nuki Hub's verdict on the last lock action ("success", "failed",
        # "timeOut"...) and when it arrived (our clock).
        self._command_result: Optional[Tuple[float, str]] = None

    @staticmethod
    def _entry_time(entry: dict) -> Optional[float]:
        try:
            return datetime(
                int(entry["timeYear"]), int(entry["timeMonth"]), int(entry["timeDay"]),
                int(entry["timeHour"]), int(entry["timeMinute"]), int(entry["timeSecond"]),
                tzinfo=timezone.utc,
            ).timestamp()
        except (KeyError, TypeError, ValueError):
            return None

    def _observe_lock_clock(self, current_time, received_at: float) -> None:
        """Take the lock's `currentTime` ("YYYY-MM-DD HH:MM:SS", UTC) from Nuki
        Hub's state JSON. The lock reports whole seconds, hence the +0.5."""
        try:
            lock_now = datetime.strptime(str(current_time), "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            ).timestamp() + 0.5
        except ValueError:
            return
        with self._lock:
            self._clock_samples.append(lock_now - received_at)
            self.clock_offset = statistics.median(self._clock_samples)

    def observe(self, payload: str, received_at: Optional[float] = None) -> None:
        """Take one published log (a JSON list, or a single entry), or Nuki
        Hub's state JSON, which only says what the lock's clock reads."""
        try:
            entries = json.loads(payload)
        except (TypeError, ValueError):
            return
        if isinstance(entries, dict) and "currentTime" in entries and "type" not in entries:
            # Not a log: it must not read as the answer to a log query.
            self._observe_lock_clock(entries["currentTime"], self._clock() if received_at is None else received_at)
            return
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, list):
            return
        # Only a payload that really is a log counts as the answer to a query.
        self.received_at = time.time() if received_at is None else received_at
        announce = []
        locked = []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") != "LockAction":
                continue
            action = str(entry.get("action", "")).replace(" ", "").lower()
            who = str(entry.get("authorizationName", "")).strip()
            if action in LOCK_ACTIONS:
                at = self._entry_time(entry)
                index = entry.get("index")
                if (
                    at is not None
                    and str(entry.get("completionStatus", "success")).lower() == "success"
                    and isinstance(index, int)
                    and not isinstance(index, bool)
                    and abs(self._clock() - (at - self.clock_offset)) <= ANNOUNCE_MAX_AGE_SECONDS
                ):
                    with self._lock:
                        if index not in self._lock_announced:
                            self._lock_announced.append(index)
                            locked.append((
                                who or "?", entry.get("action", ""), str(entry.get("trigger", "")),
                                at - self.clock_offset, who.lower() in self.own_names,
                            ))
                continue
            if action not in OPENING_ACTIONS:
                continue
            at = self._entry_time(entry)
            if at is None:
                continue
            at -= self.clock_offset
            status = str(entry.get("completionStatus", "success"))
            own = who.lower() in self.own_names
            index = entry.get("index")
            if (
                status.lower() == "success"
                and isinstance(index, int)
                and not isinstance(index, bool)
                and abs(self._clock() - at) <= ANNOUNCE_MAX_AGE_SECONDS
            ):
                with self._lock:
                    if index not in self._announced:
                        self._announced.append(index)
                        announce.append((who or "?", entry.get("action", ""), at, own))
            if own:
                with self._lock:
                    if self._own is None or at >= self._own[0]:
                        self._own = (at, status)
                continue
            if status.lower() != "success":
                continue
            with self._lock:
                if self._last is None or at > self._last[0]:
                    self._last = (at, who or "?", entry.get("action", ""))
                    logging.info(
                        f"Nuki log: {self._last[2]} by '{self._last[1]}' at "
                        f"{datetime.fromtimestamp(at).strftime('%H:%M:%S')}"
                    )

        if self.on_lock is not None:
            for item in locked:
                try:
                    self.on_lock(*item)
                except Exception as e:
                    logging.error(f"Nuki lock callback failed: {e}")
        if self.on_opening is not None:
            for item in announce:
                try:
                    self.on_opening(*item)
                except Exception as e:
                    logging.error(f"Nuki opening callback failed: {e}")

    def observe_command_result(self, payload: str, received_at: Optional[float] = None) -> None:
        """Take Nuki Hub's `commandResult` (the caller skips the retained copy
        the broker hands over on subscribe: that is an old action's)."""
        at = self._clock() if received_at is None else received_at
        with self._lock:
            self._command_result = (at, str(payload).strip())

    def observe_retry(self, payload: str, received_at: Optional[float] = None) -> None:
        """Take Nuki Hub's `retry`: a count while it tries again, `failed` once
        it has given up on the action. Only giving up is a verdict."""
        if str(payload).strip().lower() != "failed":
            return
        at = self._clock() if received_at is None else received_at
        with self._lock:
            self._command_result = (at, "gave_up")

    def command_result_since(self, since: float) -> Optional[str]:
        """Nuki Hub's verdict on a lock action that arrived after `since`."""
        with self._lock:
            result = self._command_result
        if result is None or result[0] < since:
            return None
        return result[1]

    def result_since(self, since: float, skew: float = 3.0) -> Tuple[Optional[str], Optional[str]]:
        """What the lock logged for an opening asked at `since`: (A12's own
        completion status or None, who else opened successfully or None).
        Entries have one-second resolution, so `skew` seconds before `since`
        still count; the lock's clock may also run slightly off ours."""
        with self._lock:
            own, last = self._own, self._last
        own_status = own[1] if own is not None and own[0] >= since - skew else None
        other = last[1] if last is not None and last[0] >= since - skew else None
        return own_status, other

    def recent_opening(self, now: float, within: float) -> Optional[Tuple[float, str]]:
        """(time, who) of the latest outside opening no older than `within`
        seconds, else None. A lock clock a little ahead of ours still counts."""
        with self._lock:
            last = self._last
        if last is None or within <= 0:
            return None
        if -60.0 <= now - last[0] <= within:
            return last[0], last[1]
        return None


class NukiHubWatch:
    """Notices when Nuki Hub or the lock stops answering.

    Nuki Hub publishes its uptime every minute; silence for `silent_after`
    seconds means the hub is gone (power, Wi-Fi, crash). Its lock
    `availability` turns "offline" once it cannot read the lock over
    Bluetooth. Either way face opening and /od cannot work. `check` answers
    each outage once when it starts and once when it ends.
    """

    def __init__(self, silent_after: float = 300.0, clock=time.time):
        self.silent_after = float(silent_after)
        self._clock = clock
        # A12 may start while the hub is already gone: count from now.
        self.hub_seen_at = clock()
        self.lock_offline_since: Optional[float] = None
        self._hub_down_since: Optional[float] = None
        self._lock_reported = False
        self._lock = threading.Lock()

    def observe(self, topic: str, payload: str, received_at: Optional[float] = None) -> None:
        now = self._clock() if received_at is None else received_at
        with self._lock:
            if topic.endswith("/maintenance/uptime"):
                self.hub_seen_at = now
            elif topic.endswith("/availability"):
                if str(payload).strip().lower() == "offline":
                    if self.lock_offline_since is None:
                        self.lock_offline_since = now
                else:
                    self.lock_offline_since = None

    def check(self, now: Optional[float] = None) -> list:
        """[(event, minutes)] to tell someone about, each outage once:
        hub_silent / hub_back / lock_lost / lock_back."""
        now = self._clock() if now is None else now
        events = []
        if self.silent_after <= 0:
            return events
        with self._lock:
            silent = now - self.hub_seen_at
            if self._hub_down_since is None and silent >= self.silent_after:
                self._hub_down_since = self.hub_seen_at
                events.append(("hub_silent", round(silent / 60)))
            elif self._hub_down_since is not None and silent < self.silent_after:
                events.append(("hub_back", round((self.hub_seen_at - self._hub_down_since) / 60)))
                self._hub_down_since = None
            lost = self.lock_offline_since
            if not self._lock_reported and lost is not None and now - lost >= self.silent_after:
                self._lock_reported = True
                self._lock_lost_at = lost
                events.append(("lock_lost", round((now - lost) / 60)))
            elif self._lock_reported and lost is None:
                self._lock_reported = False
                events.append(("lock_back", round((now - self._lock_lost_at) / 60)))
        return events
