"""Guard mode: persisted armed flag plus a spoken warning.

The armed state survives restarts (small JSON file, written atomically).
A corrupt or missing file means disarmed. The warning WAV is POSTed to the
camera speaker; a cooldown stops repeated playback, but only a successful
play (HTTP 202) starts it. Busy (409) and any failure leave it unstarted.
"""

import json
import logging
import os
import threading
import time
from typing import Callable

import requests

log = logging.getLogger(__name__)


class GuardMode:
    def __init__(
        self,
        state_path: str,
        speaker_url: str,
        speaker_user: str,
        speaker_password: str,
        wav_path: str,
        volume: int = 80,
        cooldown_seconds: float = 300.0,
        *,
        post: Callable = requests.post,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.state_path = state_path
        self.speaker_url = (speaker_url or "").rstrip("/")
        self.speaker_user = speaker_user or ""
        self.speaker_password = speaker_password or ""
        self.wav_path = wav_path
        try:
            self.volume = max(0, min(100, int(volume)))
        except (TypeError, ValueError):
            self.volume = 80
        try:
            cd = float(cooldown_seconds)
            self.cooldown_seconds = cd if cd >= 0 else 300.0
        except (TypeError, ValueError):
            self.cooldown_seconds = 300.0
        self._post = post
        self._clock = clock
        self._lock = threading.Lock()
        self._last_played = None
        self._playing = False
        self._armed = self._load()

    def _load(self) -> bool:
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                return json.load(f).get("armed") is True
        except Exception:
            return False

    def _save(self, reason: str = "") -> None:
        tmp = f"{self.state_path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"armed": self._armed, "reason": reason}, f)
            os.replace(tmp, self.state_path)
        except Exception as e:
            log.warning("guard state not saved: %s", type(e).__name__)

    @property
    def armed(self) -> bool:
        with self._lock:
            return self._armed

    def set_armed(self, value: bool, reason: str = "") -> bool:
        """Set the state; True if it changed."""
        value = bool(value)
        with self._lock:
            if value == self._armed:
                return False
            self._armed = value
            self._save(reason)
            log.info("guard %s (%s)", "armed" if value else "disarmed", reason)
            return True

    def disarm(self, reason: str) -> bool:
        """Switch off if it was on; True only for the call that changed it."""
        return self.set_armed(False, reason)

    def toggle(self) -> bool:
        with self._lock:
            self._armed = not self._armed
            self._save("toggle")
            log.info("guard %s (toggle)", "armed" if self._armed else "disarmed")
            return self._armed

    @property
    def speaker_configured(self) -> bool:
        return bool(self.speaker_url and self.wav_path)

    def play_warning(self) -> str:
        if not self.speaker_configured:
            return "not_configured"
        with self._lock:
            if self._playing:
                return "busy"
            now = self._clock()
            if (
                self._last_played is not None
                and now - self._last_played < self.cooldown_seconds
            ):
                return "cooldown"
            self._playing = True
        status = None
        try:
            with open(self.wav_path, "rb") as f:
                data = f.read()
            auth = None
            if self.speaker_user or self.speaker_password:
                auth = (self.speaker_user, self.speaker_password)
            resp = self._post(
                f"{self.speaker_url}/speaker-play?volume={self.volume}",
                data=data,
                auth=auth,
                timeout=3,
            )
            status = resp.status_code
        except requests.exceptions.ReadTimeout:
            # The whole WAV was sent; only the answer was slow. It is playing.
            status = 202
        except Exception as e:
            log.warning("guard warning failed: %s", type(e).__name__)
        finally:
            with self._lock:
                self._playing = False
                if status == 202:
                    self._last_played = now
        if status == 202:
            return "played"
        if status == 409:
            return "busy"
        return "failed"
