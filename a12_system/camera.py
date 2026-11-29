"""ESP32 MJPEG stream handler with Keep-Alive and frame processing."""

import logging
from urllib.parse import urlsplit
import queue
import re
import threading
import time

import cv2
import numpy as np
import requests

from .mdns_resolver import resolve_host, url_with_host

# How far back from a JPEG's SOI marker we look for the multipart part headers.
# The camera emits Content-Type, Content-Length and a couple of X- headers, so a
# few hundred bytes is plenty; the bound keeps a malformed stream from making us
# rescan the whole buffer on every chunk.
_PART_HEADER_LOOKBEHIND = 512


def _part_content_length(buffer: bytes, soi: int) -> int | None:
    """Content-Length declared for the JPEG part starting at `soi`, or None.

    MJPEG parts carry the exact payload size. Using it — instead of scanning for
    the next EOI marker — is what makes a truncated frame detectable: without it a
    cut-short frame is silently glued to the following one and decodes into a
    corrupt image that no error path catches.
    """
    start = max(0, soi - _PART_HEADER_LOOKBEHIND)
    headers = buffer[start:soi]
    key = headers.lower().rfind(b"content-length:")
    if key == -1:
        return None
    line_end = headers.find(b"\r\n", key)
    if line_end == -1:
        return None
    try:
        declared = int(headers[key + len(b"content-length:") : line_end].strip())
    except ValueError:
        return None
    # Sanity bound: a UXGA JPEG is a few hundred kB. Anything wilder means we
    # misread a header and should fall back to marker scanning.
    if declared <= 0 or declared > 2_000_000:
        return None
    return declared


def _part_timestamp_ms(buffer: bytes, soi: int) -> int | None:
    """The part's X-Timestamp (camera capture time, ms since its boot), or None.

    Only looked for between the part's Content-Type/Content-Length and the
    JPEG itself, so a header of the previous part is never picked up.
    """
    start = max(0, soi - _PART_HEADER_LOOKBEHIND)
    headers = buffer[start:soi]
    lowered = headers.lower()
    part_start = max(lowered.rfind(b"content-type:"), lowered.rfind(b"content-length:"))
    key = lowered.rfind(b"x-timestamp:")
    if key == -1 or key < part_start:
        return None
    line_end = headers.find(b"\r\n", key)
    if line_end == -1:
        return None
    try:
        value = int(headers[key + len(b"x-timestamp:") : line_end].strip())
    except ValueError:
        return None
    return value if 0 <= value < (1 << 32) else None


def stall_event_detail(freeze_summary: str | None, health: dict | None) -> str:
    """Compact one-line stall diagnosis for the events DB.

    Merges A12's freeze-window telemetry with the camera's own stream_health
    counters so a stall row stays useful after the docker log has rotated away.
    """
    parts = []
    if freeze_summary:
        parts.append(freeze_summary)
    stream = (health or {}).get("stream_health") or {}
    parts += [
        f"{key}={stream[key]}"
        for key in ("send_fail_count", "no_frame_count", "last_drop_reason", "last_errno")
        if key in stream
    ]
    if health and "wifi_rssi" in health:
        parts.append(f"wifi_rssi={health['wifi_rssi']}")
    return " ".join(parts) or "no diagnostics"


class Camera:
    # Last raw JPEG delivered by the stream — forensic evidence for flat-frame
    # episodes (a second stream client starves, so this is the only way to see
    # the actual bytes A12 received).
    last_raw_jpg: bytes | None = None
    # X-Timestamp of the frame being processed (camera ms since boot), if sent.
    last_frame_capture_ms: int | None = None
    # Freeze-window telemetry of the most recent "Stream frozen" break, for the
    # caller to persist alongside the camera health snapshot.
    last_freeze_summary: str | None = None

    def __init__(self, config: dict, stream_port: int | None = None, audio_port: int | None = None):
        self.config = config
        self.camera_id = str(config.get("camera_id", "esp32_cam")).strip() or "esp32_cam"
        self.camera_name = str(config.get("camera_name", self.camera_id)).strip() or self.camera_id
        self.log_prefix = f"[{self.camera_id}:{self.camera_name}]"
        self.stream_port = int(stream_port or config.get("stream_port", 81))
        self.audio_port = int(audio_port or config.get("audio_port", 82))

        self.configure_stall_detection(config)

        # Which language the operator picked in the camera's web UI. The camera
        # is the single store of it — /config.json on LittleFS — and reports it
        # on /health, which this class polls anyway. Czech until a camera says
        # otherwise, matching the firmware default.
        self.ui_language = "cz"

        self.session = requests.Session()
        user = config.get("camera_http_user", "admin")
        pwd = config.get("camera_http_pass", "admin")
        if user:
            self.session.auth = (user, pwd)

        base_url = config["camera_url"].rstrip("/")
        if "://" not in base_url:
            base_url = f"http://{base_url}"

        parsed = urlsplit(base_url)
        self._protocol = parsed.scheme or "http"
        self._configured_host = parsed.hostname or base_url.split("://", 1)[-1].split(":", 1)[0]
        self._base_url = base_url
        self._resolved_host: str | None = None
        self._refresh_urls(force=True)

    def configure_stall_detection(self, config: dict) -> None:
        """Read the two timeouts that decide how fast a stalled stream is noticed.

        These are a PAIR and their order matters: the socket read timeout must
        be strictly shorter than the freeze heuristic, or silence can only ever
        be caught by the heuristic and a genuine transport break is recorded as
        an image-quality event. Until 2026-09-12 the read timeout was 30 s
        against a 20 s heuristic — exactly inverted.

        The floor is set by what a teardown COSTS, not by the idle frame gap.
        The camera caps concurrent detection clients and holds the stale slot
        after we drop, so a reconnect takes a median 14 s to deliver frames
        again. Tightening this pair to 2 s/3 s on 2026-09-12 17:43 therefore
        made things much worse, not better: 49 teardowns in the following hour
        and 25.8 % of it blind, against ~0.6 % before. Reverted the same
        evening. A gap shorter than a reconnect heals by itself; reconnecting
        through it turns a 3 s hiccup into a 14 s outage.

        Split out of __init__ so tests reach the real wiring instead of
        re-declaring the attribute list by hand.
        """
        self.freeze_timeout = float(config.get("stream_freeze_timeout", 20.0))
        self.stream_read_timeout = float(config.get("stream_read_timeout", 18.0))
        self.stream_connect_timeout = float(config.get("stream_connect_timeout", 5.0))

    def _refresh_urls(self, *, force: bool = False) -> None:
        host = resolve_host(self._configured_host, force=force)
        if host != self._resolved_host:
            self._resolved_host = host
            if host != self._configured_host:
                logging.info(f"{self.log_prefix} Camera host {self._configured_host} resolved to {host}")

        base_url = url_with_host(self._base_url, host)
        self.stream_base_url = f"{self._protocol}://{host}:{self.stream_port}"
        self.audio_base_url = f"{self._protocol}://{host}:{self.audio_port}"

        self.stream_url = f"{self.stream_base_url}/detection-stream"
        self.audio_stream_url = f"{self.audio_base_url}/audio.wav"

        self.status_url = f"{base_url}/health"
        self.reboot_url = f"{base_url}/reboot"
        self.settings_url = f"{base_url}/settings"
        self.ir_control_url = f"{base_url}/ir-control"
        self.ir_status_url = f"{base_url}/ir-status"

    def reset_session(self) -> None:
        """Discard the pooled HTTP session and start a clean one.

        The 2026-07-10 hung-gray episode survived every in-process reconnect that
        reused this session's connection pool; only a fresh process (fresh session)
        recovered. Rebuilding the session removes any stale pooled-connection state
        as a reconnect variable.
        """
        old = self.session
        self.session = requests.Session()
        self.session.auth = old.auth
        try:
            old.close()
        except Exception as e:
            logging.debug(f"{self.log_prefix} Old session close failed: {e}")

    def reboot(self) -> bool:
        """Ask the camera to soft-reboot over the LAN (POST /reboot).

        A soft ESP.restart clears the OV3660 hung-sensor (uniform gray) state
        without a physical power-cycle (verified 2026-07-11). The camera drops
        offline for ~15-25s; the stream reconnect loop reconnects to the fresh boot.
        """
        try:
            self._refresh_urls()
            resp = self.session.post(self.reboot_url, timeout=5)
            ok = resp.status_code == 200
            logging.warning(
                f"{self.log_prefix} Camera reboot requested via {self.reboot_url} "
                f"(HTTP {resp.status_code})"
            )
            return ok
        except Exception as e:
            # A reboot that closes the connection mid-response can surface as an
            # exception even though the device is rebooting — treat as best-effort.
            logging.warning(f"{self.log_prefix} Camera reboot request error: {e}")
            return False

    def get_stream(self) -> requests.Response | None:
        """Connect to MJPEG stream with back-off retries."""
        self.reset_session()
        self._refresh_urls(force=True)
        logging.info(f"{self.log_prefix} Connecting to {self.stream_url}...")
        retries = 0
        max_retries = 3
        base_delay = 2

        while retries < max_retries:
            try:
                self._refresh_urls(force=retries > 0)
                response = self.session.get(
                    self.stream_url,
                    stream=True,
                    timeout=(self.stream_connect_timeout, self.stream_read_timeout),
                )
                if response.status_code != 200:
                    logging.error(f"{self.log_prefix} Bad stream status: {response.status_code}")
                    response.close()
                    time.sleep(base_delay)
                    retries += 1
                    continue
                logging.info(f"{self.log_prefix} Stream connected")
                return response
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                logging.warning(f"{self.log_prefix} Connection failed: {e}")
                time.sleep(base_delay)
                retries += 1
            except Exception as e:
                logging.error(f"{self.log_prefix} Unexpected stream error: {e}")
                return None
        return None

    def get_rssi(self) -> int | None:
        """Fetch RSSI (fast, non-blocking)."""
        try:
            self._refresh_urls()
            response = self.session.get(self.status_url, timeout=2)
            if response.status_code == 200:
                return response.json().get("wifi_rssi")
        except Exception:
            pass
        return None

    def get_health(self) -> dict | None:
        """Fetch health status, and note the UI language it reports."""
        try:
            self._refresh_urls()
            response = self.session.get(self.status_url, timeout=3)
            if response.status_code == 200:
                health = response.json()
                self._note_ui_language(health.get("ui_language"))
                return health
        except Exception as e:
            logging.debug(f"{self.log_prefix} Health check failed: {e}")
        return None

    def _note_ui_language(self, reported) -> None:
        """Adopt a language the camera reports, and only a language it reports.

        Anything else leaves the current value alone: firmware older than
        3.12.55 does not send the field at all, and an unreachable camera or a
        garbled one is no reason to switch every alert to a language nobody
        chose.
        """
        if reported in ("cz", "en") and reported != self.ui_language:
            logging.info(f"{self.log_prefix} UI language is now {reported}")
            self.ui_language = reported

    def set_camera_settings(self, settings: dict, retries: int = 3) -> bool:
        """Configure camera settings via POST."""
        for attempt in range(retries):
            try:
                self._refresh_urls(force=attempt > 0)
                logging.info(f"{self.log_prefix} Applying settings (attempt {attempt + 1})...")
                response = self.session.post(self.settings_url, json=settings, timeout=5)
                if response.status_code == 200:
                    logging.info(f"{self.log_prefix} Settings applied")
                    return True
            except Exception as e:
                logging.warning(f"{self.log_prefix} Settings failed: {e}")
                time.sleep(1)
        return False

    def set_ir_mode(self, auto_mode: bool = True, manual_state: bool = False) -> bool:
        """Control IR LED."""
        payload = {"auto_mode": auto_mode, "manual_state": manual_state}
        try:
            self._refresh_urls()
            response = self.session.post(self.ir_control_url, json=payload, timeout=3)
            return response.status_code == 200
        except Exception as e:
            logging.error(f"{self.log_prefix} IR set error: {e}")
        return False

    def get_ir_status(self) -> dict | None:
        """Get IR status."""
        try:
            self._refresh_urls()
            response = self.session.get(self.ir_status_url, timeout=2)
            if response.status_code == 200:
                return response.json()
        except Exception:
            pass
        return None

    def log_health_snapshot(self, context: str) -> dict | None:
        """One-line camera-side view right after a stream stall.

        The camera's stream_health counters (send_fail_count, last_drop_reason,
        last_errno) say whether the camera itself dropped this client — evidence
        that a "Stream frozen" was cut on the far end, not lost inside A12.
        """
        health = self.get_health()
        if not health:
            logging.warning(f"{self.log_prefix} Camera health after {context} unavailable")
            return None
        stream = health.get("stream_health") or {}
        parts = [
            f"{key}={health[key]}"
            for key in ("wifi_rssi", "free_heap", "uptime_seconds")
            if key in health
        ]
        parts += [
            f"{key}={stream[key]}"
            for key in (
                "active_detection_clients",
                "send_fail_count",
                "no_frame_count",
                "last_drop_reason",
                "last_errno",
            )
            if key in stream
        ]
        logging.warning(
            f"{self.log_prefix} Camera health after {context}: " + " ".join(parts)
        )
        return health

    def process_stream(
        self, response: requests.Response, callback, target_fps_getter=None,
        reconnect_requested=None, freeze_timeout: float | None = None,
    ) -> str:
        """Read frames from MJPEG stream and call callback for each frame.

        Returns why the stream loop ended: "frozen" (no decoded frame for
        freeze_timeout), "forced_reconnect" (requested by caller),
        "stream_ended" (drain/decode thread died — camera closed or errored)
        or "interrupted".

        ``freeze_timeout`` defaults to the configured ``stream_freeze_timeout``;
        callers (and tests) may override it per call.
        """
        if freeze_timeout is None:
            freeze_timeout = self.freeze_timeout
        raw_queue: queue.Queue[tuple[bytes, int | None]] = queue.Queue(maxsize=3)
        frame_queue: queue.Queue = queue.Queue(maxsize=1)
        stop_event = threading.Event()

        # Cross-thread stall telemetry. Each key has a single writer (drain or
        # decode); the main loop only reads, so plain dict updates are enough.
        telemetry = {
            "bytes_total": 0,
            "raw_total": 0,
            "last_raw_at": 0.0,
            "truncated_total": 0,
            "decode_errors_total": 0,
        }

        def put_drop_oldest(target_queue: queue.Queue, item) -> None:
            try:
                target_queue.put_nowait(item)
                return
            except queue.Full:
                pass
            try:
                target_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                target_queue.put_nowait(item)
            except queue.Full:
                pass

        def drain_thread():
            buffer = b""
            frame_count = 0
            truncated_frames = 0

            logging.info(f"{self.log_prefix} Stream drain thread started")
            try:
                for chunk in response.iter_content(chunk_size=8192):
                    if stop_event.is_set():
                        break
                    if not chunk:
                        continue
                    buffer += chunk
                    telemetry["bytes_total"] += len(chunk)
                    if len(buffer) > 2_000_000:
                        logging.warning(f"{self.log_prefix} MJPEG buffer overflow; dropping stale bytes")
                        buffer = buffer[-_PART_HEADER_LOOKBEHIND:]

                    while True:
                        a = buffer.find(b"\xff\xd8")
                        if a == -1:
                            # Headers and SOI can both span network chunks.
                            # Keep the full bounded header window until SOI arrives.
                            if len(buffer) > _PART_HEADER_LOOKBEHIND:
                                buffer = buffer[-_PART_HEADER_LOOKBEHIND:]
                            break

                        # Prefer the part's Content-Length over hunting for EOI.
                        # Scanning for FFD9 alone silently concatenates a truncated
                        # frame with the next one (the camera's socket send timeout
                        # does cut frames short), and OpenCV happily decodes the
                        # mangled result — which then feeds the flat/dark watchdog
                        # and can trigger a spurious camera reboot.
                        declared = _part_content_length(buffer, a)
                        # A new multipart header before the expected payload end
                        # means the previous send was cut short. Resynchronise at
                        # that header, preserving the next part's Content-Length.
                        boundary_match = re.search(
                            rb"\r\n--[^\r\n]{1,200}\r\n(?:Content-Type|Content-Length):",
                            buffer[a + 2:], re.IGNORECASE,
                        )
                        next_part = (
                            a + 2 + boundary_match.start() if boundary_match else -1
                        )
                        eoi = buffer.find(b"\xff\xd9", a + 2)
                        if next_part != -1 and (
                            (declared is not None and next_part < a + declared)
                            or (declared is None and (eoi == -1 or next_part < eoi))
                        ):
                            truncated_frames += 1
                            telemetry["truncated_total"] = truncated_frames
                            buffer = buffer[next_part + 2:]
                            continue
                        if declared is not None:
                            if len(buffer) - a < declared:
                                # Do not discard the headers while waiting: doing
                                # so loses Content-Length on the next iteration.
                                break
                            capture_ms = _part_timestamp_ms(buffer, a)
                            jpg = buffer[a : a + declared]
                            buffer = buffer[a + declared :]
                            if not (jpg.startswith(b"\xff\xd8") and jpg.endswith(b"\xff\xd9")):
                                truncated_frames += 1
                                telemetry["truncated_total"] = truncated_frames
                                continue          # drop it, do not hand on a partial JPEG
                            frame_count += 1
                            telemetry["raw_total"] = frame_count
                            telemetry["last_raw_at"] = time.time()
                            put_drop_oldest(raw_queue, (jpg, capture_ms))
                            continue

                        # No usable Content-Length: fall back to marker scanning.
                        b = buffer.find(b"\xff\xd9", a + 2)
                        next_soi = buffer.find(b"\xff\xd8", a + 2)
                        if next_soi != -1 and (b == -1 or next_soi < b):
                            truncated_frames += 1
                            telemetry["truncated_total"] = truncated_frames
                            buffer = buffer[max(a + 2, next_soi - _PART_HEADER_LOOKBEHIND):]
                            continue
                        if b == -1:
                            if a > 0:
                                buffer = buffer[a:]
                            break
                        capture_ms = _part_timestamp_ms(buffer, a)
                        jpg = buffer[a : b + 2]
                        buffer = buffer[b + 2 :]
                        frame_count += 1
                        telemetry["raw_total"] = frame_count
                        telemetry["last_raw_at"] = time.time()
                        put_drop_oldest(raw_queue, (jpg, capture_ms))
            except Exception as e:
                # Closing the response from the main loop makes iter_content()
                # raise (urllib3's "'NoneType' object has no attribute 'read'").
                # That's our own teardown, not a stream problem — only an
                # exception BEFORE stop was requested is a real drop.
                if stop_event.is_set():
                    logging.info(f"{self.log_prefix} Stream drain closed during teardown ({e})")
                else:
                    logging.error(f"{self.log_prefix} Stream drain error: {e}")
            finally:
                stop_event.set()
                response.close()
                logging.info(
                    f"{self.log_prefix} Stream drain thread stopped "
                    f"(raw_frames={frame_count}, truncated={truncated_frames})"
                )

        def decode_thread():
            last_decode_time = 0.0
            decode_errors = 0
            last_decode_error_log = 0.0
            decoded_frames = 0

            def note_decode_error(reason: str) -> None:
                nonlocal decode_errors, last_decode_error_log
                decode_errors += 1
                telemetry["decode_errors_total"] = decode_errors
                now = time.time()
                if now - last_decode_error_log >= 60:
                    logging.warning(
                        f"{self.log_prefix} MJPEG decode errors: {decode_errors} "
                        f"(last={reason})"
                    )
                    last_decode_error_log = now

            logging.info(f"{self.log_prefix} Decode thread started")
            while not stop_event.is_set():
                try:
                    jpg, capture_ms = raw_queue.get(timeout=1.0)
                except queue.Empty:
                    continue

                try:
                    target_fps = 0
                    if target_fps_getter:
                        target_fps = max(0, int(target_fps_getter()))
                    if target_fps > 0:
                        now = time.time()
                        if now - last_decode_time < 1.0 / target_fps:
                            continue
                        last_decode_time = now

                    frame = cv2.imdecode(
                        np.frombuffer(jpg, dtype=np.uint8), cv2.IMREAD_COLOR
                    )
                    if frame is None:
                        note_decode_error("imdecode returned None")
                    else:
                        decoded_frames += 1
                        self.last_raw_jpg = jpg
                        put_drop_oldest(frame_queue, (frame, capture_ms))
                except Exception as e:
                    note_decode_error(str(e))
            logging.info(
                f"{self.log_prefix} Decode thread stopped "
                f"(decoded_frames={decoded_frames}, decode_errors={decode_errors})"
            )

        drain = threading.Thread(target=drain_thread, daemon=True)
        decoder = threading.Thread(target=decode_thread, daemon=True)
        drain.start()
        decoder.start()

        last_frame_time = time.monotonic()
        # Telemetry baselines at the last delivered frame — the freeze log
        # reports deltas over the stall window, which is what localizes it:
        # bytes=0 → camera went silent; bytes>0 raw=0 → unparseable stream;
        # raw>0 → frames arrive but decode/pacing starves the callback.
        window_base = dict(telemetry)
        reason = "stream_ended"
        self.last_freeze_summary = None

        def log_freeze() -> None:
            now = time.time()
            bytes_w = telemetry["bytes_total"] - window_base["bytes_total"]
            raw_w = telemetry["raw_total"] - window_base["raw_total"]
            truncated_w = telemetry["truncated_total"] - window_base["truncated_total"]
            decode_err_w = telemetry["decode_errors_total"] - window_base["decode_errors_total"]
            last_raw_at = telemetry["last_raw_at"]
            last_raw_age = f"{now - last_raw_at:.1f}s ago" if last_raw_at else "never"
            if bytes_w == 0:
                likely = "no_bytes_from_camera"
            elif raw_w == 0:
                likely = "unparseable_stream"
            else:
                likely = "decode_or_pacing_stall"
            self.last_freeze_summary = (
                f"likely={likely} bytes={bytes_w} raw={raw_w} "
                f"truncated={truncated_w} decode_errors={decode_err_w} "
                f"last_raw_frame={last_raw_age}"
            )
            logging.warning(
                f"{self.log_prefix} Stream frozen "
                f"(no decoded frame for {time.monotonic() - last_frame_time:.1f}s): "
                f"window bytes={bytes_w} raw={raw_w} truncated={truncated_w} "
                f"decode_errors={decode_err_w} last_raw_frame={last_raw_age} "
                f"likely={likely}. Reconnecting..."
            )

        try:
            while not stop_event.is_set():
                if reconnect_requested is not None and reconnect_requested():
                    logging.warning(
                        f"{self.log_prefix} Forced stream reconnect "
                        f"(flat-frame watchdog). Rebuilding connection."
                    )
                    reason = "forced_reconnect"
                    break
                try:
                    # Always consume a ready frame before declaring a stall.
                    # Processing can take longer than the stream timeout while
                    # the drain and decoder continue receiving healthy frames.
                    remaining = freeze_timeout - (time.monotonic() - last_frame_time)
                    frame, capture_ms = frame_queue.get(timeout=max(0.001, min(1.0, remaining)))
                except queue.Empty:
                    if not drain.is_alive() or not decoder.is_alive():
                        break
                    if time.monotonic() - last_frame_time > freeze_timeout:
                        log_freeze()
                        reason = "frozen"
                        break
                    continue
                # Read by the pipeline in this same thread, during the callback.
                self.last_frame_capture_ms = capture_ms
                callback(frame)
                # The watchdog measures waiting for a frame, excluding work
                # performed by our own callback (inference, disk, notifications).
                last_frame_time = time.monotonic()
                window_base = dict(telemetry)
        except KeyboardInterrupt:
            reason = "interrupted"
        finally:
            stop_event.set()
            # Close the response BEFORE joining. The drain thread is parked inside
            # response.iter_content() and only notices stop_event after the next
            # chunk arrives — up to the 30 s read timeout. Until it returns, the
            # socket stays open and the camera still counts us as a connected
            # detection client, so the immediate reconnect below is rejected
            # (the camera caps that route) and we blame the camera for a stall we
            # are causing ourselves. Session.close() does not help here: it only
            # closes pooled connections, not the one currently checked out.
            try:
                response.close()
            except Exception as e:
                logging.debug(f"{self.log_prefix} Stream response close failed: {e}")
            drain.join(timeout=2)
            decoder.join(timeout=2)
        return reason
