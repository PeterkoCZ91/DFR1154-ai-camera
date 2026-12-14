# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased] - 2026-12-03

### Added (A12 — guard mode, `/st`)
- **`/st` in the allowed Telegram chat turns guarding on or off** (aliases `/stezit`, `/strezit`). While on, a person who is not a recognised resident plays a WAV on the network speaker (`GUARD_*` keys in `config.env`, cooldown `GUARD_COOLDOWN_SECONDS`, default 300) and sends a Telegram message with a photo (at most one per minute). The state is kept in `guard_state.json` in the data directory, so it survives a restart; `/stav` shows it and A12 says so after a restart when it is still on. Guard turns itself off when the door is opened (any confirmed opening, including by phone or keypad), or when the phone entity in `face_unlock.presence_entity` changes from away to home. A remote `/od` for a courier therefore ends guarding until the next `/st`.
- **While guarding, face unlock is blocked and a recognised resident does not disarm.** A resident in front of the camera neither opens the door nor triggers the warning; A12 sends one Telegram notice (at most once a minute) so leaving the house keeps the guard armed. Guarding ends only through `/st`, the phone arriving or a confirmed lock opening.
- **Lock actions from the Nuki Hub log are recorded.** Each new successful lock (who, action, trigger) is written once to the log and to the events table as `lock_seen`, which shows whether a phone geofence lock really fired. A12 never changes Nuki settings.
- Firmware: `/health` also reports `reset_reason`, `max_alloc_heap`, `min_free_heap` and `chip_temp_c` (the keys the CamS3 firmware uses), logs when its JSON document overflows, and `/speaker-status` reports `stack_min_free`. The WAV parser no longer overflows on a chunk size near 4 GB.
- New guide [`docs/SPEAKER.md`](docs/SPEAKER.md): playing WAVs, beeps and generated speech through the camera's speaker over HTTP, independent of A12 and Telegram.
- The speaker is the DFR1154 board: `POST /speaker-play?volume=0-100` (WAV, PCM mono 16 bit 16 kHz), `POST /speaker-beep`, `GET /speaker-status`, all behind Basic auth. Firmware 3.12.57. Pins: BCLK 45, LRC 46, DIN 42.

### Changed (A12 — face checks at higher camera resolution)
- **YuNet finds the face on a downscaled copy, SFace embeds it from the full frame.** A higher-resolution stream (QXGA 2048x1536) should give the embedding more detail without making every detection slower. Detection runs on a copy whose longer side is at most `FACE_DETECT_MAX_SIDE` (`face_recognition.detect_max_side`, default 640); the landmarks are scaled back and the alignment is cut from the original. In the container a QXGA crop went from 332 ms to 26 ms.
- **A person still in the doorway keeps getting face checks after an empty burst.** After eight `no_face` checks the burst stopped and nothing ran for 30 s. A12 now probes every `FACE_NO_FACE_PROBE_SECONDS` (default 2, `0` disables) until the occurrence is handled.
- **The "door opened" Telegram photo is sent from its own thread.** On 2026-11-19 the upload took 18 s behind clip encoding and held the unlock worker long after the lock had answered.

### Fixed (A12 — memory, blocking calls and races)
- **The clip buffer keeps JPEG bytes instead of raw frames.** It held about 110 raw 640x480 frames, and queued notifications kept references to them past eviction, so a full queue could pin hundreds of MB. Frames are now decoded while the clip is written (124 MB to 11 MB RSS in a test).
- **The Groq face lookup no longer runs in the frame callback.** It made up to three sequential 10 s HTTPS calls there, enough to trip the stream watchdog. The lookup and the notification that waits for it run on one bounded worker, in order; a full queue sends the notification without a name.
- **The external YOLO window is extended atomically.** MQTT, HA and camera callbacks each did read-max-write on shared state, so a shorter window could overwrite a longer one.
- The motion frame counter is reset when motion stops, exceptions from the audio callback are logged, and `stats` uses logging instead of `print`.

### Added (A12 — housekeeping and tools)
- **The `events` table is pruned.** Media rows and the decision audit already were; `events` grew without limit. An hourly background sweep deletes in batches (lock per batch, WAL checkpoint afterwards): `EVENTS_RETENTION_DAYS` (default 90) for detections, unlocks, faces and media, `EVENTS_NOISE_RETENTION_DAYS` (default 14) for `health`, `sensor`, `ha_sensor` and `audio` rows.
- **Disk-usage alert for the A12 host** (`tools/disk_alert.sh` with a systemd service and 30-minute timer). Telegram message through the A12 bot at 80 % (warning) and 90 % (critical), an escalation at once, a repeat of the same level at most once a day, and a recovery message below 77 %.
- `tools/face_score_report.py` compares resident face scores before and after a moment (for example a resolution change) from the `Face check:` log lines.
- `tools/triage_screenshots.py` scans `screenshots/misses` and `screenshots/candidates` for hard-angle resident faces and copies a diverse selection aside with a contact sheet; read-only on the sources and the gallery.
- `config.env.example` lists the remaining environment keys.

### Added (A12 — sharpest frame for the face check, shadow only)
- **`FACE_UNLOCK_SHARPEST_FRAME_MODE` (`off` | `shadow` | `on`, default `off`).** In the PIR window about ten frames a second are decoded, but a face check runs every 0.5 s and always on the newest frame. With `shadow`, every frame in the window gets a cheap sharpness score (Laplacian variance of the face region at 96 px, penalised for dark and clipped pixels, ~0.5 ms), the sharpest frame since the last check is kept, and after each real check it is re-checked in a background thread with its own face models. One `Face shadow:` line compares the two. Unlock decisions, the check budget, notifications and the lock are unchanged; a busy shadow drops the job and never delays the real check. `on` is not implemented yet and runs as `shadow` with a warning. The shadow's models take about 100 MiB while loaded and are dropped after 5 idle minutes. `tools/face_shadow_report.py` summarises the lines. How the frame is scored and why: `a12_system/sharp_frame.py`.
- The stream reader parses the camera's `X-Timestamp` part header (capture time) and passes it with each frame.

### Changed (A12 — camera health polling)
- **The hourly `/health` check alerts once per degraded episode.** It used to send "ESP32 Health Warning" on every hourly poll for as long as the camera stayed `degraded`. Now Telegram gets one message on the way into `degraded`, another only when a new issue joins the set, and one "ESP32 health is back to ok" when it returns to `ok`. Every degraded poll is still logged. These messages skip the global Telegram cooldown, and a send that does not go out is retried on the next poll. The `power_health` warning is unchanged.
- **The ~10 s light/uptime poll reads `/health` instead of `/status` when `/health` reports `ambient_light_lux`.** `/status` is about 190 keys and the poll needs two (`ambient_light_lux`, `uptime_seconds`). Firmware without the key in `/health` (older builds, the DFR1154 firmware) keeps using `/status`, as does a camera that drops the key after a downgrade. Camera reboot detection (uptime under 180 s) works from either endpoint. The fast poll never sends health alerts.

### Added (A12 — fewer redundant alerts and quieter logs)
- **Person alerts are muted for a short window after a confirmed face opening (`OCCUPANT_SUPPRESS_AFTER_UNLOCK_SECONDS`, default 120, `0` disables).** Alert volume had grown from about 16 to about 146 a day, most of it residents coming through the door. The clip and snapshot are still saved and the decision is audited as `suppressed_after_unlock`. A stranger verdict inside the window still alerts, and a manual or Home Assistant opening does not start the mute. Trade-off: a second person without a visible face can go unreported for up to the window length.
- **A daily process-memory sample** (cgroup `anon`, falling back to `VmRSS`) is stored as a `health`/`memory` event and shown in the 08:00 summary. One Telegram warning per day when it exceeds `MEMORY_WARN_MIB` (default 800, `0` disables the warning).
- **The face-check burst stops after a run of `no_face` results (`FACE_NO_FACE_STOP_AFTER`, default 8, `0` disables)** — only when no face was seen in the episode or the opening was already handled. A face that was seen but not yet decided keeps the checks going, so unlock and stranger detection are unchanged.

### Changed (A12 — log noise)
- Telegram polling outages log the first failure in full and one recovery line with the failure count and duration, instead of three tracebacks per outage.
- The dark-frame warning is logged once per episode, then at most every 15 minutes with the strike count and elapsed time, plus one line when the image is back to normal. The strike counters and recovery logic are unchanged.

### Added (A12 — the door in the daily summary)
- **The 08:00 summary reports the door's last 24 hours:** openings, openings that were not confirmed, openings from outside A12, and the lock's median and slowest answer time. A slowing lock or Nuki Hub shows up as a rising median before openings start to fail. The line is left out on a day nothing touched the door.
- The `unlock` event's value now holds the lock's answer time in seconds instead of a flat `1.0`. Older rows are recognised by that `1.0` and counted without a time.

### Changed (A12 — slow Nuki retries no longer reported as a miss)
- **An opening may take up to 25 s to confirm (`FACE_UNLOCK_CONFIRM_SECONDS`, was a fixed 10 s).** On 2026-10-30 at 09:17 a recognised face sent the unlatch, but each of Nuki Hub's Bluetooth attempts timed out after about 5 s (the lock answers an unlatch in about 4 s; the hub's command timeout was 3 s). Telegram reported a miss after 10 s. With a longer hub timeout, a second attempt can succeed after 10 s, and A12 would then report a miss even though the door opened.
- **Nuki Hub giving up ends the wait at once.** A12 also subscribes to Nuki Hub's `retry` topic. `retry failed` fails the opening immediately (`open_failed:hub_gave_up`), so a real miss is not reported any later than before.

### Added (A12 — door opened from outside A12)
- **Telegram tells you when the door was opened by something other than A12.** Home Assistant buttons and automations unlock through Nuki Hub, so their lock-log entries carry the same name as A12's own openings. A12 now remembers the moment of every `lock.open` it sends and announces a successful opening that follows none of them ("Door opened from Home Assistant"), recorded as an `unlock_external` event. Entries older than 2 minutes (a retained log read after a restart) and openings by phones are not announced; each log index is announced once.

### Changed (A12 — faster face opening)
- **No lock-log request while someone approaches the door.** Nuki Hub talks to the lock over one Bluetooth link and reads the log for seconds, so an unlatch sent meanwhile waits behind it. The first face check of an approach is usually a far or turned face, so the request left 0-3 s before the unlatch; the lock then needed 3-9 s instead of about 1.3 s. Nuki Hub publishes the log by itself whenever the lock reports a change (a phone opening at 15:46 on 2026-10-29 reached A12 with no request), so the 300 s block after a phone opening still works. `FACE_UNLOCK_QUERY_LOCK_ON_APPROACH=true` brings the request back (at most every 20 s, paused for 30 s once a resident is recognised).
- The log now says how long the lock itself took (`lock answered after X s`); `whole opening took` also counts the Telegram photo.
- **A12's own opening announced as "Door opened from Home Assistant".** The lock's log carries the lock's own clock, which drifts (+9 s one day, -25 s after Nuki Hub set it the next), while A12 matched its commands to log entries within 5 s. A12 now also reads Nuki Hub's state JSON (`nukihub/lock/json`), takes the lock's `currentTime` from it (median of the last 5 readings) and corrects every log entry by that offset. The same correction keeps the lock's verdict on A12's command (`busy`, `motorBlocked`) and phone openings matched to the right moment.
- `FACE_UNLOCK_EXTERNAL_OPEN_HOLD_SECONDS=0` skips the request and wait right before opening (1.5 s or more). The check then uses only the log that has already arrived. A phone opening in the same second leads to a second, harmless unlatch. The default stays 5.

### Added (A12 — door opening without Home Assistant, Nuki Hub watch)
- **The door opens even while Home Assistant is down.** When the call to HA fails outright (restart, update, expired token), A12 publishes `unlatch` to Nuki Hub's action topic itself and confirms the opening from Nuki Hub's `commandResult`. A lock that HA reports lost, busy or blocked is not retried around HA.
- **Openings are confirmed from Nuki Hub's own verdict.** A `success` in `commandResult` after the call confirms between HA reads (checked every 0.25 s), slightly before HA shows `opening`; a failed attempt is waited out while Nuki Hub retries, and the lock's log still overrules it.
- **Telegram says when Nuki Hub or the lock is gone.** Nuki Hub publishes its uptime every minute and marks the lock `offline` once it cannot read it. Silence or `offline` for `NUKI_HUB_WATCH_SECONDS` (default 300) sends one message, and one more when it is back; until then the door opens neither by face nor by `/od`.

### Added (A12 — ArcFace in the shadow)
- **A second face recogniser that only writes into the log.** ArcFace MobileFaceNet told the two residents apart much better than SFace in an offline test (highest cross score 0.34 against 0.54) at about the same cost (12 ms per face on cv2.dnn, no new dependency). With `FACE_SHADOW_ARCFACE_MODEL` and `FACE_SHADOW_ARCFACE_GALLERY` set, it scores the same YuNet face as the real check and appends `arc=name:score` to every `Face check:` line; it never opens, alerts or changes a verdict. `tools/build_arcface_gallery.py` builds the gallery from the enrolment photos. The model is non-commercial and not shipped.

### Docs
- README rewritten and checked against the code: the API table and file tree match the registered endpoints and files, the MQTT topics are split into firmware and A12 tables, defaults and ranges come from the source, and the security section says plainly that NVS credentials are not encrypted, default HTTP credentials are `admin`/`admin`, there is no OTA rollback, and the default build is a lite build (no RTSP, SD recording or time-lapse). `FIRST_FLASH.md` no longer promises an OTA rollback.
- README person-detection timing corrected: `infer=` / `PERF: infer_ms` is the whole `detectFromJpeg()` call (JPEG decode, resize, normalisation, `run_classifier()`, tracker), not the classifier alone. A 25 h soak on v3.12.54 at 1024x768 gave a median of 114 ms (min 110, p90 121, max 128, 11,199 runs), about 170 ms at UXGA; the old ~314 ms (v3.12.41) and "300-500 ms" figures are replaced. 314 ms was measured the same way, with the tjpgd decode.

### Repository
- `.gitignore` now also covers env-file variants (the `*.example` files stay tracked), keys and tokens, PlatformIO metadata, SQLite sidecars, A12 runtime state files, captured frames/clips, and exports. `firmware/lib/ESP32-RTSPServer/.piopm` is no longer tracked.

---

## [3.12.55] - 2026-12-03

Firmware changes since 3.12.54. The A12 companion is not versioned with the firmware; its changes stay under [Unreleased] above.

### Changed (firmware — DC-only JPEG decoder for motion and person detection)
- **Motion detection decodes the 1/8-scale luma image with a DC-only decoder (`firmware/jpeg_dc_luma.cpp`, ported unchanged from the CamS3 firmware) instead of `jpg2rgb565`.** It reads only the DC coefficient of each 8x8 luma block and skips AC values by bit length with lookup tables, so it keeps no global state and needs no decode lock. Measured on a DFR1154 at 1024x768 with the camera streaming: 32-35 ms against 94-96 ms for tjpgd (about 2.8x faster); 0 fallbacks over the first 1750 frames. A 25-hour bench soak (2026-12-02/03, motion and person detection on, someone at the desk in view) decoded 775,867 frames with 31 fallbacks to tjpgd (0.004 %), all of them corrupt frames spread over the day; no reset, no crash, free heap flat at about 87 KB. Frames the decoder cannot handle (progressive, unusual markers, corrupt data) fall back to tjpgd. Build with `-DMOTION_DC_DECODE=0` to switch it off. Mean brightness reads about 3 levels higher than before (the decoder uses the JPEG's own Y; the RGB565 path loses low bits), so a motion threshold tuned on the old values can shift slightly.
- **Why frames fall back is recorded.** The decoder is the CamS3 version with rejection diagnostics; every fallback to tjpgd bumps a per-reason counter (size mismatch, unsupported, corrupt, too big) and keeps the last frame's size, rejecting source line, last marker and sampling. With any fallback the 30 s log adds a `MOTION-DECODE-FALLBACK:` line (the CamS3 firmware saw 37 in the field, mostly by day). Output is unchanged.
- **Bench measurement:** `-DMOTION_DC_SHADOW_EVERY=64` also decodes every 64th frame with tjpgd and logs both timings and the brightness difference (`[Motion] decode sample ...`); off by default because tjpgd is not reentrant and the person-detection task may use it at the same time. A `MOTION-DECODE:` summary line is logged every 30 s.
- **Person detection uses the same decoder** (own workspace, tjpgd fallback, `-DPERSON_DC_DECODE=0` switches it off). 1024x768, 22 samples: 28-30 ms against 74-78 ms; the FOMO input is the JPEG's own luma, detections unchanged in a live test (confidence 91-93 %). `-DPERSON_DC_TIMING_SAMPLE=1` and `-DPERSON_FORCE_ENABLED=1` are bench-only.
- `-DMOTION_FORCE_ENABLED=1` (bench builds only, default 0) runs the motion decode even when `motion_detection_enabled` is off, to measure timings on a unit that has it disabled.
- **Whether tjpgd rescues a rejected frame is counted.** The `MOTION-DECODE-FALLBACK:` line ends with `| tjpgd_ok=N tjpgd_fail=N` (a failed fallback drops the frame), and the `MOTION-DECODE:` line ends with `pd_fb=N pd_fb_ok=N pd_fb_fail=N` for the person detector's own fallbacks, which were not counted at all before. Existing fields are unchanged; decoding is unchanged.

### Fixed (firmware)
- **`millis()` wrap after 49.7 days stopped motion detection for good.** The motion, recording and stream readers compared frame timestamps with `<=`/`>`, so after the wrap every new frame looked older than the last one processed; motion events, auto-recording and the motion-triggered AI check then never ran again. They now test for a different timestamp.
- **Telegram sends from two tasks could corrupt the shared TLS client.** The boot message, the MQTT snapshot and the Telegram task all used one client; it is now behind a mutex. The MQTT snapshot and `/photo` queue a copy of the frame instead of holding a ring-buffer slot through the upload.
- **Ring-buffer readers raced the writer.** The recording task (not started in the default `LITE_MODE_NO_RUNTIME_TASKS` build) used a load-then-add that could leave a slot's reference count at -1 and, after a few such races, starve every slot; it now uses `acquireFrameReader()`.
- **A sensor that returned no frames was never restarted.** The capture heartbeat kept refreshing on failed grabs; after about 30 s of consecutive failures it now goes stale and the watchdog restarts the camera.
- **A failed SD flush overran the 4 KB log buffer** (`sd_logger.cpp`); the line is dropped instead.
- **`POST /record` with a body lacking `action` rebooted the camera** (`strcmp(NULL, ...)`).
- **A stored zone with a huge rectangle froze the motion task**; the rectangle is clipped to the grid before the loop.
- **`config.json` is written to a temporary file and renamed**, so a power cut during saving cannot leave a truncated file that boots as defaults (person detection off).
- RTSP TCP sends (also compiled out of the default lite build) wait at most 200 ms for a stalled client instead of blocking the capture task indefinitely.
- **A frame size saved in settings but not yet applied was invisible.** `POST /settings` stores `frame_size` and asks for a reboot, but the sensor keeps the old size until then, and `/status` showed only the live size (a bench camera ran a day at XGA with UXGA configured). `/status`, `GET /settings` and `/health` now also report `frame_size_configured` and `frame_size_pending` (`/health` gains `frame_size` too); a pending change is not an `issues` entry. The settings page shows "takes effect after reboot" with the saved size under the frame-size selector.

### Also in this release
- The firmware entries under [Unreleased] - 2026-10-01: `sensor` and `lens_fov_deg` in `/status`, `/settings` and `/health`; sensor-specific register tuning (AEC zone weights only on OV3660/OV5640); `/setup`, `/wifi-scan`, `/wifi-save` and the captive redirect refused outside AP mode; `consecutive_detections` reset after a failed `run_classifier`; `loadROIMask` fills a short stored mask.

---

## [Unreleased] - 2026-10-21

### Changed (A12 — the door opens only after a look at the lens)
- **A profile no longer opens the door.** Walking out of or past the door the camera sees the face from the side, and such checks could still confirm the resident. A face check now counts only when the face is frontal: eye distance at least `FACE_UNLOCK_FRONTAL_MIN_EYE_RATIO` (0.35) of the face width and the nose within `FACE_UNLOCK_FRONTAL_MAX_NOSE_OFFSET` (0.30) eye distances of the eye midpoint. Any other face check resets the confirmations.
- **The resident must keep looking for `FACE_UNLOCK_MIN_LOOK_SECONDS` (1.0 s)** before the door opens; frontal checks up to `FACE_UNLOCK_LOOK_GAP_SECONDS` (1.5 s) apart count as one look, and a blink or a frame without a face neither ends nor lengthens it.
- Every `Face check:` log line shows the pose (`eyes`/`nose`) and the look time so far (`look=<so far>/<needed>s`); unlock and dry-run messages say how long the resident looked.

### Changed (A12 — safer unlock configuration)
- **Telegram `/enroll` is removed.** A face taken from a chat photo does not match what the door camera sees, and one such sample could open the door. Enrol with `a12 enroll` from camera frames.
- **Boolean settings are parsed strictly.** A typo such as `FACE_UNLOCK_DRY_RUN=ture` used to read as false and switch live unlocking on; it now keeps the built-in default and prints a warning.
- **The Groq vision path may no longer open the door** unless `FACE_UNLOCK_GROQ_MAY_UNLOCK` (`face_unlock.groq_may_unlock`) is true (default false). It skipped the confirmation window, liveness and quality gates.
- **A sensor that goes `unavailable` no longer stays "on".** The Home Assistant monitor kept the last "on" for ever, which held the PIR window open and let face checks run with nobody there; stale states now stop counting after 30 s without an answer from HA.
- **`ha_unlock` does not send `lock.open` to a lock Home Assistant cannot see** (`unavailable`, `unknown`, `jammed`): its later return to "unlocked" would have read as a confirmed opening.
- **A failed thread start or photo snapshot no longer leaves the door "busy" until restart.**
- **The Telegram bot token is redacted from log lines and tracebacks** (`telebot` puts the request URL into its exceptions).
- **Python motion detection survives a resolution change** instead of raising on every later frame.
- **MQTT config values are type-checked** (NaN, Infinity, strings in numeric slots and non-booleans are rejected); `/mute` is capped at 24 h; a failed Telegram send no longer uses up the cooldown, over-long captions are cut to Telegram's limits and rejected media falls back to text; `stats.json` is written atomically; the Home Assistant IR switch templates no longer invert on/off.
- **`a12 enroll` works in the container again** (the package is `A12_System_v2` there). It writes the gallery atomically, keeps the previous one as `.bak`, refuses to write when people are too close or an enrolled person would vanish (`--force` overrides), checks `config.json` before touching the gallery, and `--capture` writes nothing under `--dry-run`.

### Fixed (A12 — face unlock rarely got two confirmations at the door)
- **The YOLO window closed 25 s after the PIR edge** while the person was still at the door. It is now held open while the Home Assistant sensor reports motion, up to `EXTERNAL_TRIGGER_YOLO_HOLD_SECONDS` (120 s) after the last edge.
- **One weak YOLO frame restarted the confirmation count.** The lock now keeps its own person track (`FACE_UNLOCK_TRACK_MIN_CONFIDENCE` 0.40, gaps up to `FACE_UNLOCK_TRACK_GAP_SECONDS` 4 s), and faces are checked on that track even when the alert path rejects the frame.
- **The per-episode check budget ran out after ~20 s.** It refills every `FACE_BUDGET_REFILL_SECONDS` (30 s) while the sensor is active.
- **Debug crops stopped at the 5000-file limit**, which would have frozen the photo attached to unlock messages. They now rotate, oldest first.

### Fixed (A12 — Telegram)
- **Manual `/od` / `/za` attached a stale face crop** from whoever was last seen. Manual actions now send no photo; automatic unlocks attach a crop only if it is at most 30 s old.
- Messages name who requested the action; a second door command while one is running gets "door busy" instead of racing; `/foto` says how old a frame is when the stream has stalled; critical messages fall back to text when the photo upload fails.

### Added (A12 — diagnostics)
- One `Face check:` log line per check (outcome, lead face, score, threshold, face count, track, quality, landmarks, decision reason).
- **Shadow unlock rule** `FACE_UNLOCK_SHADOW_MIN_SCORE`: logs and records an `unlock_shadow` event when a lower threshold would have opened and the real one did not. It never opens the door.

### Added (A12 — door opened by a phone)
- Face unlock reads the lock's activity log that Nuki Hub publishes over MQTT (`NUKI_LOG_TOPIC`, default `nukihub/lock/log`). After an opening by anyone other than A12 itself (`FACE_UNLOCK_OWN_LOCK_NAMES`, default `NukiHub`), e.g. a phone over Bluetooth, a recognised face does not open the door again for `FACE_UNLOCK_SKIP_AFTER_EXTERNAL_OPEN_SECONDS` (default 300; 0 = off). Unlatching an unlocked lock often never shows as a state change in HA, so the log is the only reliable trace. Requires the lock PIN in Nuki Hub and "Publish authorization log" enabled.
- The log is read from `log`, `shortLog` and `rollingLog`: Nuki Hub sends the latter two right after it reads the lock, the full log only later. On every face check (at most every 20 s) A12 asks Nuki Hub to re-read the lock (`query/lockstate`), and before a face actually opens it asks again and waits up to `FACE_UNLOCK_EXTERNAL_OPEN_HOLD_SECONDS` (default 5) for the fresh log, so a phone opening at the same moment is seen.
- A Telegram opening (`/od`, button) blocks face opening for the same window: the person who asked is walking in.

### Fixed (A12 — locking)
- `/za` reported "locking NOT confirmed" for a lock that did lock: the motor plus Nuki Hub's report took 12 s and the wait was 10 s. It is now 30 s.

### Docs
- `docs/A12_COMPANION.md`: how a face unlock happens (with measured timings), honest limits of the movement check, Nuki Hub setup for skipping a door a phone already opened, and corrected enrolment / sanitise commands (the old `--name` / `--images` flags never existed). The README no longer says door unlock is not enabled.

## [Unreleased] - 2026-10-18

### Fixed (A12 — face unlock decided by fresh checks, fail-closed)
- **The confirmation window, quality policy and landmark liveness were never wired in.** `pipeline.face_window` stayed `None`, so the door opened on the episode verdict alone and `FACE_UNLOCK_CONFIRMATIONS` / `FACE_UNLOCK_WINDOW_SECONDS` / `FACE_UNLOCK_MIN_FACE_SIZE` did nothing. The lock now acts only on face checks that actually ran on a frame (an episode verdict repeated on every frame no longer counts as new evidence), within one person track, with a single face, the listed name, `FACE_UNLOCK_MIN_SCORE` on each check and the quality policy. Missing landmarks, quality, track or invalid settings mean no unlock.
- **Liveness is plane + parallax, over the whole confirming sequence.** A homography from the eyes and mouth corners predicts the nose; a flat photo tilted in perspective no longer passes as "3D" the way it did with the affine residual. Landmark coordinates are moved from crop to full-frame pixels first.
- **Limits, measured on this camera's crops:** YuNet's five landmarks jitter by 13–17 % of the eye distance, as much as a real head turn. Against synthetic photo/screen sequences the check blocks most still photos but a moved or tilted photo still unlocks most of the time, and a phone video defeats any geometric check. It is a hurdle, not anti-spoofing.
- **Optional second factor `FACE_UNLOCK_PRESENCE_ENTITY`** (with `FACE_UNLOCK_PRESENCE_STATES`, default `home`): face unlock also requires that Home Assistant entity — e.g. the resident's phone tracker — to be in one of those states. Fail-closed, cached for 8 s. Off by default.

### Fixed (A12 — Telegram, lock reporting, mute)
- **`/mute` dropped every message**, including door opening, failed unlock and sabotage alerts. `send_telegram(..., critical=True)` now bypasses mute; door, sabotage and ESP32-stuck messages use it.
- **`ha_lock` reported `locking` as locked.** It now waits for `locked`; `jammed`, `unknown` and `unavailable` fail at once. `ha_unlock` confirms an unlatch from an already-unlocked lock by its state timestamp instead of reporting a false failure.
- **Bot buttons claimed "✅ Odemčeno" before anything happened;** they now say the request is in progress, and the confirmed result arrives as its own message. An unlock button on a notification older than 30 minutes no longer opens the door.
- **`/enroll`** appends only to its own gallery file (it used to write every loaded gallery into the first one), saves atomically without numpy objects, validates the name and no longer fails on Markdown characters. `/status` is sent as plain text.
- **`sanitize_gallery.py` wrote numpy-2 pickles** that the numpy-1.26 container could not read, which started the system with no enrolled faces. It now writes plain floats atomically.

### Added (A12 — Bidirectional Telegram Bot Service & Lock Control)
- **Interactive `TelegramBotService` (`telegram_bot.py`).** Replaces problematic on-ESP32 getUpdates TLS polling with server-side background thread (`infinity_polling`), eliminating ESP32 heap fragmentation.
- **Bot commands & short aliases:** `/help`, `/photo` / `/foto` (fresh camera frame capture), `/unlock` / `/odemknout` / `/od` (Nuki latch unlatch via HA `lock.open`), `/lock` / `/zamknout` / `/za` (Nuki door locking via HA `lock.lock`), `/status` / `/stav` (FPS, gallery count, Nuki status), `/mute [min]` & `/unmute` (temporary alert silencing), and `/enroll <name>` (add new face from photo directly in chat).
- **Door locking support (`ha_lock` in `door_unlock.py`):** Integrates Home Assistant `lock.lock` service call with state reading before and verification polling after the call.
- **Automatic command menu registration (`set_my_commands`):** Populates the Telegram UI command popup picker on startup via Telegram Bot API, providing quick selection of `/od`, `/za`, `/foto`, `/stav`, `/mute`, `/unmute`, and `/help`.
- **Inline buttons:** callback handlers for `[ 🔓 Odemknout ]`, `[ 🔒 Zamknout ]` and `[ 🔕 Ztišit 15m ]` (`notifier.make_visitor_keyboard()`); visitor alerts do not attach them yet.
- **Chat authorization:** Restricts command execution to configured `TELEGRAM_CHAT_ID`, dropping and logging unauthorized access attempts.

### Added (A12 — SFace Gallery Sanitization Tool)
- **`a12_system/tools/sanitize_gallery.py`:** Prunes cross-polluted embeddings (max cross-similarity >= 0.35), removes internal cluster outliers, and deduplicates video burst frames via greedy exemplar selection. Cleaned gallery reduced worst-case cross similarity from 0.398 down to 0.321 (safely below SFace's 0.363 match threshold).

### Fixed (A12 — Distant Face Filtering & Approach Lockout Elimination)
- **Distant face filtering (`min_face_size = 40px`):** Added `DEFAULT_MIN_FACE_SIZE = 40` and `FACE_MIN_FACE_SIZE` override in `SFaceBackend` and `Detector`. Small distant faces (<40×40 px) return `NO_FACE` and do not increment `usable_checks`, preventing distant approach detections from exhausting the check budget.
- **Expanded check budget:** Increased default `FACE_MAX_CHECKS_PER_EPISODE` from 5 to 20 (allowing 10s of active checking at 0.5s intervals) and `FACE_MAX_ATTEMPTS_PER_EPISODE` from 15 to 30.

### Fixed (A12 — Fast Cadence Face Checks & Distance Poisoning Elimination)
- **Fast intermediate face checks:** Decoupled YuNet face verification from the heavy 2.0s YOLO interval. During an active PIR window, intermediate frames check faces at 0.5s intervals inside the known person crop, slashing unlock latency from 4–6s down to 0.5–1.0s.
- **Score poisoning eliminated in `FaceEpisode`:** Replaced cumulative `min(all_scores)` with a sliding confirmation window (`scores[-required_confirmations:]`). Distant, low-confidence initial detections (e.g. 0.40) no longer permanently block unlock when the resident arrives in front of the camera (e.g. 0.85).
- **CLAHE lightness channel fallback:** In `detect_and_embed`, if raw YuNet detects no face, a single-pass CLAHE contrast enhancement runs on the L channel, recovering 21% of previously lost shadowed/backlit crops.
- **Fisheye lens quality calibration:** Disabled harmful Laplacian blur filtering (`min_sharpness = 0.0`) which dropped 86% of faces behind the 160° fisheye acrylic dome, relying on physical face pixel size (>= 60 px) and YuNet detection confidence (>= 0.70).

## [Unreleased] - 2026-10-01

### Added (firmware — report which camera module is on the flex)

- **`/status`, `/settings` (GET) and `/health` report `sensor`** (`OV3660`, `OV5640`, `OV2640`, read from the chip at init); `/status` also carries `sensor_pid`. The board takes other 24-pin DVP modules on the same flex — an OV5640 module with a 65° lens runs unmodified — and until now nothing said which one was fitted.
- **`lens_fov_deg`** (horizontal field of view in degrees, `0` = unknown) can be set with `POST /settings` (0–220) and is reported next to `sensor`. A lens is passive glass the sensor cannot detect, so the owner enters it after swapping modules.

### Fixed (firmware — sensor-specific register tuning)

- **The raw register tuning was written to whatever sensor was fitted.** The AEC zone weights (`0x5688`–`0x568F`) are now written only on OV3660 and OV5640, which share that register map, and the OV3660 ISP block (`0x5000`, `0x5001`, `0x5025`) only on OV3660 — on an OV5640 those bits select other blocks, and the OV2640 has a different, banked register map. The boot log names the sensor and says what was skipped.

### Added (A12 — the dry-run unlock message shows the face)

- **"DRY RUN: would unlock for …" now attaches the newest saved face crop**, so a wrong would-be unlock can be judged from Telegram alone. It needs `FACE_DEBUG_CROP_DIR`; without it the message stays text-only as before.

### Fixed (review pass — defaults, provisioning endpoints, MQTT topic, two small firmware bugs)

- **`stream_freeze_timeout` / `stream_read_timeout` shipped as 3.0 / 2.0 s, the pair `camera.py` documents as a measured mistake** (49 teardowns in an hour, 25.8 % blind). They are 20.0 / 18.0 again. The existing test built `Camera` from a two-key literal and so passed under either default; a new one goes through `load_config()`.
- **`/setup`, `/wifi-scan`, `/wifi-save` and the captive redirect answered in station mode.** `/wifi-save` had no authentication, so any host on the LAN could overwrite the stored WiFi credentials and force a reboot. All four now return 403 unless the radio is in AP mode, independently of `LAB_MODE`.
- **A12 subscribed to `esp32cam/ESP32-Camera/...` while a fresh board publishes under `esp32cam/ESP32-Camera-<mac>/...`,** so ESP32 motion and the `person_uncertain` hand-off never arrived and nothing logged it. `/health` now reports `device_name`; A12 uses it when `ESP32_MQTT_DEVICE` is unset and warns when it has to fall back.
- **A failed `run_classifier` left `consecutive_detections` untouched,** so two detections with a failure between them counted as consecutive. It is reset, as a decode failure already did.
- **`loadROIMask` left the tail of the caller's malloc'd buffer uninitialised for a short stored mask.** The tail is now filled with "enabled".
- `tools/esp_monitor.py` fetched `/capture`, which the firmware does not have; it uses `/frame`.
- README: motion detection parameters (80x60 grid, 50 % upper bound, 3 confirm frames, EMA 0.95 / 0.98, reset at delta > 40) and the flip defaults now match the code.

### Fixed (A12 — one low-detail message a night, not three per PIR light cycle)

- **A motion-triggered hall light turned every evening into a message stream.** The image goes uniform grey each time the light switches off and regains detail each time it switches on. Each cycle closed and reopened the low-detail episode, and every episode could say three things: that it was rewriting AEC/AGC, that the rewrites had not helped, and that frames were healthy again. Over one week that was 126 messages, all between 18:00 and 06:00, from 36 episodes. The rewrites did not help in any of them, because there was no light to expose.
- The rewrites still run, but silently: one that works needs no operator. The give-up message is now the only low-detail message, sent at most once per `FLAT_FRAME_GIVEUP_NOTIFY_INTERVAL` (default 43200 s, about once a night). "Frames are healthy again" is sent only after an episode in which A12 actually rebooted the camera. Detail returning after exposure rewrites alone just means the light came on, and the person alert already reports that.
- Unchanged: the frozen-sensor reboot and power-cycle messages, and the one that reports a rewrite never reached the camera.

### Fixed (A12 — runtime config changes that published a confirmation and did nothing)

- **Eight MQTT-settable keys reached nobody until the next restart.** `update_from_mqtt` returns True and `__main__` publishes `camera/config/status/last_update`, so an operator lowering a threshold from Home Assistant saw the confirmation land — while `notify_threshold`, `local_record_threshold`, `require_sensor`, `detection_cooldown`, `pir_cooldown` and `periodic_yolo_interval` were read once into instance attributes in `DetectionPipeline.__init__` and never read again. They are properties over `runtime_config` now, read at the point of use; `RuntimeConfig.get()` is a locked dict walk, which is nothing against a YOLO inference. The `max(0, ...)` floor on the PIR cooldown moved with it — a negative value would make every comparison against it true and disable the gate.
- **`telegram_cooldown` and `yolo_confidence` could not have worked at all.** `Camera`, `Detector` and `Notifier` are handed `get_all()`'s deep copy at startup and hold it for the life of the process, so a runtime write was invisible to them by construction. They now receive `RuntimeConfig.live()` — the dict `set()` mutates in place — via `Application._consumer_config()`. `get_all()` keeps returning a copy, and a test pins that, because a caller mutating its own snapshot must not corrupt the real config.
- Nothing here had a test: `grep update_from_mqtt a12_system/test_*.py` returned nothing. It has ten now, and the wiring is covered separately — swapping that one call back to `get_all()` left every other test green, which is a process where no runtime key reaches any consumer.

### Fixed (A12 — the motion accuracy figure divided two different populations)

- **`record_motion_event` counted every YOLO invocation as a motion outcome.** It is called once per check, and most checks are not motion events at all — the periodic sweep and the PIR window both reach it with nothing moving — yet it always incremented a true or a false positive. The denominator counted only the runs where ESP32 or OpenCV motion actually fired. With the shipped `MOTION_THRESHOLD=0` and firmware motion off, that denominator is permanently zero, so the summary reported `accuracy: 0.0%` next to a false-positive count accumulated from checks that had no motion to be wrong about; in a mixed configuration the ratio could exceed 100%. A check with no motion is now not recorded as a motion event at all.
- The ratio is taken over the outcomes rather than the event count, so it stays defined if the two ever drift, and an invariant test pins that they do not. Swapping the denominator back is an equivalent mutant — after the fix the two are always equal — and is left as one rather than chased.
- The block is not persisted by `save()` and no consumer reads it, so nothing downstream changes. It was fixed rather than deleted because motion can be switched back on, and a silently wrong number is worse than no number.

### Fixed (A12 — the daily summary was marked sent before anyone checked)

- `_send_daily_summary()` discarded the result of `send_telegram` and `_check_daily_summary` then persisted the date to disk. `Notifier.send_telegram` returns False inside its 429 rate-limit window, so a single 429 at 08:00 lost that day's summary permanently while the state file asserted delivery. The send now reports whether it landed, and a day is only recorded once it did — a failure leaves the day open and the next tick retries.

### Fixed (A12 — a reboot that never happened is no longer charged)

- **`camera.reboot()`'s result was discarded, and the budget had already been charged.** Both ladders call `record_reboot()` before the request is made, and the ladder only ever fires at a camera that is already misbehaving — so a POST that does not land is the likely case, not the exception. Seen live on 2026-09-15 11:45:14: `Camera reboot request error: ... timed out`, and the ladder advanced to 2/3 anyway. After the budget drains, A12 sends "a soft restart cannot clear it — the camera needs a physical power cycle" about a camera it never rebooted. `refund_unwedge()` had existed for exactly this on the exposure path since the ladder was written; the reboot path had no equivalent.
- `shared_state["reboot_camera"]` now carries which ladder charged it (`"flat"` or `"freeze"`) instead of a bare `True`, because the two keep separate budgets and a refund has to know whose attempt it is giving back. The cooldown is deliberately *not* refunded: an unreachable camera should not be retried every heartbeat.
- The request handling moved out of the main loop into `Application._execute_reboot_request()` so it could be tested at all — the same reason `configure_frame_health_watchdog()` was extracted. Reverting the fix now fails two tests; before the extraction it failed none, because that line had no coverage whatsoever.

### Fixed (A12 — a rewrite that never reached the camera was credited as one that did)

- **The frozen ladder's gate was not refunded when the exposure write failed.** `_frozen_unwedges_seen` was incremented when the rewrite was *requested*. If the write never lands — port 80 starves while 81 keeps streaming, a documented state of this camera — the persisted budget is refunded and an alert says so, but that counter was not, so the gate believed the exposure had been rewritten and went on to reboot. That is the false positive the ordering fix closed the same evening, reached through a different door. Found by a code sweep, not by the tests.
- The first test written for it was green against the bug. With no cooldown the rewrite is re-requested on every heartbeat and keeps resetting the frozen run, so the gate is never reached and nothing can show; the reproduction needs a real cooldown, during which the run builds while the stale credit sits there. Mutation-checked in both directions this time.

### Changed (A12 — one face row per visit, and a third answer that was missing)

- **The `face` row is written once, when the episode closes, not once per check.** A single visit wrote five rows — `unavailable`, then the same name four times — so the daily summary read "4 known faces" for one person. The verdict has belonged to the episode since 2026-09-12; the row now does too. Closing happens when the next occurrence starts and, for a visit nobody follows, from the heartbeat once the quiet gap has passed — so the row carries the time the visit ended rather than whenever somebody next walks past.
- **"Matched a resident, but not often enough to say so" is now `undecided`, not `unavailable`.** Those are different facts and only one of them means "the check could not run". A resident verdict deliberately needs repeated sightings, because a false accept there hides a real stranger — so the short-of-the-bar case is common and it was reporting itself as an absence of evidence. It carries no name, and a resolved stranger still outranks it. Rows written before this carry the old value and `face_label_outcome` still maps them.
- Both wiring points are mutation-checked. Deleting either close — the one on a new occurrence or the one in the heartbeat — left all 324 other tests green on the first attempt, which would have shipped a pipeline that never wrote the row at all.

### Fixed (A12 — identical frames are not proof of a stopped readout)

- **The discriminator shipped on 2026-09-14 had its two remedies the wrong way round.** It treated a frame that repeated the previous one byte for byte as proof the sensor had stopped reading out, and jumped straight to a reboot. A uniformly clipped frame encodes to identical JPEG bytes with the sensor reading out perfectly well — measured on the production camera the next day, serving `min=max=40, std=0.00`, byte-identical, while one exposure write turned it into `std=14.5, min=0, max=188`. The false positive cost three reboots and a request to the operator to pull the plug, for a camera that was working.
- The cheap remedy now goes first. An exposure rewrite costs two HTTP writes and no downtime; a reboot costs ~25 s of blindness. The frozen run is reset every time the exposure is rewritten, so the repeats that order a reboot are only those measured *after* the exposure actually changed — which is what "still identical after the rewrite" has to mean to be evidence.
- Both halves are mutation-checked: removing the gate, or removing the counter reset, fails ten tests each.

### Fixed (runtime — the camera was held in the NIGHT profile all day)

- **Root cause of the "flat grey image" episodes, found 2026-09-15.** `updateCameraProfile()` picks DAY/DUSK/NIGHT from the LTR-308, and this enclosure seals that sensor: it reads 0.2-0.8 lux in full daylight, so the profile is pinned to NIGHT, where **AGC is off**. In a dark hallway that is a near-black frame; in a lit one the output clips to a constant. The firmware documents this exact trap in a comment at `main.cpp:220` and offers the way out — drive the profile from the clock instead of the sensor. Applied with `POST /ir-control {"time_based":true,"night_start_hour":0,"night_end_hour":0}`, which pins DUSK (AGC on) permanently; `auto_mode` stays false so the IR LED, sealed in the same box, stays off. Persisted to `/ir_config.json` on LittleFS and verified across a reboot. Before: `mean=40.00, std=0.00`. After: `mean=163, std=28.8`, a clear picture of the stairwell.
- This reframes the "AEC wedge" of 2026-09-11: rewriting the aec/agc registers relieved it because it overrode the profile, and the firmware took the profile back on its next evaluation. That was relief, not a fix. The permanent fix is hardware — a second opening over the LTR-308, Tier 0 in TODO.

### Fixed (A12 — the frozen-sensor ladder spent its budget without rebooting anything)

- **`reboot_camera` is only drained after `process_stream()` returns, and a hung sensor never ends the stream.** Uniform grey frames are perfectly valid MJPEG and decode fine, so the connection stays up, the flag sits there, and `record_reboot()` had already counted an attempt that never happened. Measured on production the same day: `{"reboots": 2}` in the state file against `total_restarts` unchanged. The escalation now also sets `force_stream_reconnect`, the mechanism `__main__` already had and nothing used, so the stream is torn down and the reboot is executed on the same pass. A forced reconnect returns `forced_reconnect`, which `_record_stream_break` ignores, so it cannot double-escalate the transport ladder.
- The sibling ladder was never affected: `note_stream_freeze()` runs only after a teardown has already happened, which is why it was correct to set the flag alone. The frozen-frame ladder is the one that runs on a live connection.
- Found only because the crash fixed in 3.12.51 used to end the stream constantly, which drained the flag by accident. Fixing one fault exposed the other.

### Removed (A12 — the dlib path, and the traps it left behind)

- **The dlib branch is gone from `identify_person`.** `face_recognition` is not in the image and never was, so the fallback could never run; it only made the function harder to read and invited somebody to switch it on. With it go the `tolerance` and `known_faces_paths` config keys, which nothing read any more.
- **Deleting it would have removed exception safety, so that moved first.** The dlib path carried the only `try/except` around the check; the SFace path had none, and `identify_person` runs inside the detection loop. An unexpected backend fault now reads as `ERROR` instead of propagating. Proven by a test that failed before the change.
- **`tools/enroll_faces.py` is deleted** — it wrote a `known_faces.pkl` that nothing can read any more, which is worse than useless: somebody would enrol into it and wonder why recognition never fired. `a12 enroll` now runs `enroll_sface.py` inside the container, where OpenCV and the ONNX models already are.
- **The whitelist capability had to survive that deletion.** Only the dlib tool wrote `face_recognition.whitelisted_names`, and a resident who is recognised but not whitelisted is alerted about anyway — so `enroll_sface.py` now updates it, replacing rather than merging (a name with no encodings can never match) and refusing to overwrite a `config.json` that will not parse.
- `tools/README.md` documented the deleted tool in detail and the live one not at all; it now documents `enroll_sface.py`, including what it refuses and why.

### Fixed (A12 — the face-crop cap did not bound anything)

- **`debug_crop_limit` counted per process, not per directory.** `_face_debug_written` started at zero in every `DetectionPipeline`, so each A12 restart granted a fresh quota of 200 — and a camera crash loop restarts A12 repeatedly, which is exactly when the directory would run away. It is now seeded from what is already on disk. The 46 crops that had accumulated were deleted; the feature itself has been off since 2026-09-14.

## [3.12.54] - 2026-09-15

### Fixed (Firmware — the planned heap restart could loop forever)

- **The ladder's memory was erased by the restart it caused.** `low50Since` is a per-boot `static`, so a board whose steady-state free heap sits between 30 and 50 KB restarted roughly every 60-90 s indefinitely, and nothing in the firmware noticed: each boot started the 60 s timer from scratch. The alert path seventy lines above already had a 30-minute boot grace and a 6-hour interval for exactly this reason, and `getRestartsInWindow()` already existed — it just fed the health JSON and gated nothing.
- Two guards now. A 10-minute boot grace keeps a restart from immediately following the last one, and a budget of two per hour stops the loop: a planned restart is a bet that a fresh boot clears a leak, and after a couple of attempts that bet has demonstrably been lost. Past the budget the board stays up and says so once an hour, as an `EVT_LOW_MEMORY` event with `planned_suppressed:NNk` — a camera merely low on heap is worth more than one that reboots on a cycle. The restart counter is the boot-timestamp ring in LittleFS, which survives the restart the per-boot static could not.
- **Verification is partial and worth stating.** The release build runs clean on both boards, but the guard's trigger path was not exercised: forcing it needs the heap to sit inside a narrow band for a minute, which a healthy board never does. A probe build with a widened band was flashed to the bench board and the board came up in AP mode with no WiFi, so the run produced nothing; the guard is reviewed, not measured. There is no native test environment for the firmware, which is the underlying reason.

## [3.12.53] - 2026-09-15

### Added (Firmware — the reboot log finally says why)

- **Every restart records its reason before it happens.** All nine `ESP.restart()` call sites now go through `restartWithReason()`, which writes an `EVT_RESTART` event with a short cause and only then restarts. The reset-reason code the next boot reports separates `SW(3)` from `PANIC(4)` and nothing more — it can never say which of the firmware's own restart paths ran. On 2026-09-15 a production restart could not be explained beyond a guess for exactly that reason, on the same day two long-lived faults were traced by adding the observability that was missing rather than by reasoning harder.
- The causes recorded are `camera_health_fail` (three consecutive failed `checkCameraHealth()` calls), `heap_critical:NNk` and `heap_low_planned:NNk`, `telegram_cmd`, `ota_failed`, `ota_applied`, `reboot_cmd`, `framesize_change` and `wifi_provisioned`. A heap bailout and a camera bailout have always looked identical in the log; now they do not.
- `logEvent()` already appends to LittleFS synchronously, so the reason survives the restart that follows it; the helper adds a short settle delay before pulling the rug out. The event file stores the type as a string, so the new enum value cannot misread any record written before it.
- `/reboot` used to log `reboot_cmd` under `EVT_UNKNOWN`, which is what made the A12-commanded reboots readable at all. That is now a first-class `restart` event alongside the other eight.

## [3.12.52] - 2026-09-15

### Added (Firmware — the broker link is finally visible from outside)

- **`/status` now reports the MQTT link**: `mqtt_enabled`, `mqtt_connected`, `mqtt_state` (the last PubSubClient rc — 0 connected, 5 not authorised, -4 timeout), `mqtt_connects`, `mqtt_failures` and `mqtt_link_uptime_s`. This closes the gap recorded against 3.12.51: the restarts were visible and their cause was not, and on a camera with no serial console there was no way to tell a link that holds from one that re-establishes every few minutes. `mqtt_connects > 1` says the link has dropped at least once since boot; `mqtt_link_uptime_s` resets on every reconnect, so a number that keeps returning to zero is the signature that used to be invisible.
- The state is mirrored into plain variables inside `mqttLoop()`, where `mqtt_mutex` is already held, and the getters only read those. `/status` runs on the HTTP task and `PubSubClient` is not thread-safe, so the handler must not touch the client itself — a status read may be one loop iteration stale, which at this resolution means nothing. Costs 584 bytes of flash and 24 of RAM, and the response grew from 1339 to 1431 bytes against a 3712-byte buffer.
- Verified by forcing reconnects (connecting to the broker with the camera's own client ID, which makes it drop the camera): `mqtt_link_uptime_s` climbed 1 → 31 s while stable and reset to single digits on each reconnect, with `mqtt_connects` tracking the count the serial console independently showed.

## [3.12.51] - 2026-09-15

### Fixed (Firmware — every successful MQTT connect crashed the camera)

- **`mqttReconnect()` re-took a mutex it was already holding.** `mqttLoop()` takes `mqtt_mutex` and then calls `mqttReconnect()`; on a successful connect that called `mqttPublishStates()`, which takes the same non-recursive mutex from the same task. The task blocked against itself, the 200 ms timeout expired, and FreeRTOS's timeout path asserted that the mutex holder is not the running task — which it was:

  ```
  assert failed: vTaskPriorityDisinheritAfterTimeout tasks.c:5424 (pxTCB != pxCurrentTCB[xPortGetCoreID()])
  loop -> mqttLoop -> mqttReconnect -> mqttPublishStates -> mqttLock -> xQueueSemaphoreTake
  ```

  Split into `mqttPublishStatesLocked()` for callers that already hold the lock — the contract `publishHADiscovery()` next to it already had — and kept the locking wrapper for the two call sites that run outside it. It was the only nested path; the other six `mqttLock()` sites are all top-level.
- **This was the `PANIC(4)` that had been counted for months without a cause.** The reboot log stores a reason code and the partition table has no coredump partition, so the crash was only ever visible as the number 4. The camera on the bench had a USB cable attached the whole time and nothing was reading it; the console is the native USB-CDC (`ARDUINO_USB_CDC_ON_BOOT=1`), so the backtrace above was one `cat` away.
- **The bug hid behind a second one.** The bench board had no MQTT credentials at all (`mqtt_user` empty, not merely wrong), so `connect()` never succeeded, the crash path was never entered, and the board ran 19 h 43 min clean while the production camera — with valid credentials — restarted 16 times in 24 h. Writing the credentials to it crashed it one second later. A board that cannot log in is protected from this; a board that can is not. **That is the second hardware diagnosis this one board has falsified:** 3.12.50 retracted "failing antenna" for the same reason, that its broken credentials kept it out of a code path.
- Why the crashes came in bursts rather than steadily: `mqttReconnect()` returns immediately while the link is up, so a camera that stays connected never re-enters the path. Each burst is one dropped MQTT connection — reconnect, crash, reboot, reconnect — until the link holds again. Fifteen hours of clean uptime followed by eight restarts in an hour is one broker or Wi-Fi wobble, not a degrading board.
- Verified as an A/B on one board, one position, one broker: before, `MQTT: HA auto-discovery published` was followed by the assert within a second, every time; after, the same sequence is followed by nothing.

### Known gaps

- `/status` exposes no MQTT state, so on a camera without a serial console there is still no way to see that the broker link is flapping. The restarts are visible; their cause is not.

## [3.12.50] - 2026-09-14

### Fixed (Firmware — a blocking MQTT connect took the whole camera offline)

- **`mqttInit()` now sets `setSocketTimeout(2)`.** `PubSubClient::connect()` blocks, and its default socket timeout is 15 seconds. `mqttLoop()` calls it from the Arduino main loop while holding `mqttLock()`, and `mqttReconnect()` retries every 10 s — so a camera that cannot reach or authenticate with the broker spends roughly a quarter of its life unreachable, and not only on MQTT: ICMP, the HTTP server and the detection stream all stop answering for the duration of each attempt. On the serial console every outage begins within a second of `MQTT: Failed, rc=-4` and lasts as long as the connect did. The two failure codes behave completely differently and that is what made this look environmental: `rc=5` (not authorised) returns immediately and costs nothing, while only `rc=-4` (timeout) blocks. Measured on one board, one position, 190 s of ping each time — 25.4 % loss with blackouts of 11, 11, 11 and 12 s before the change; 0.0 % and none after, with the same rejected credentials still driving the retry loop.
- **This retracts a hardware diagnosis.** Two days earlier the same board was declared to have a failing antenna, on the strength of a second board measuring clean in the same place — that board simply had working credentials and never entered the retry loop. The first one was moved to a different room, re-measured, and very nearly replaced. Before blaming hardware for periodic dropouts on these boards, disable MQTT and measure again.
- **`device_name` now defaults to `ESP32-Camera-<efuse-mac>` instead of a shared constant.** Two boards flashed from the same source claimed one mDNS name; the loser was renamed `-2` and `ESP32-Camera.local` then resolved to whichever device answered first. On 2026-09-12 that was a network printer, and the A12 companion streamed from it. Existing installs are unaffected — `device_name` lives in `/config.json` on LittleFS, which an OTA preserves, so the default only applies to a board with no config.
- Considered and deliberately **not** changed: the early return in `updateIRAutoMode()`. Read closely, `if (!irConfig.auto_mode) return;` is coherent rather than broken — `auto_mode` is the master switch for automatic control and `time_based` only selects the clock instead of the lux sensor. If the time window is ever wanted, the fix is configuration, not code.

### Documented

- How to read the camera's reboot log without inverting cause and effect: `reason=PANIC(4)` is the firmware crashing, while `reason=SW(3)` preceded by `reboot_cmd` is the companion's watchdog rebooting a camera whose stream just died. A crashing camera produces both, alternating. Count the panics, not the restarts.
- A checklist for putting a bench board into the production role. Pointing the companion at a board does not make it a production camera: firmware motion detection, person detection, Telegram and MQTT all belong off in the PIR-first architecture where the camera is only a frame source, and the IR LED belongs off because the LTR-308 is sealed behind the same plastic as the lens. Each of these was missed in one swap and each caused a separate incident — 45 restarts in a day, stall spikes of 105-141 an hour, and an IR LED running inside a closed box. With the LED on, that sealed sensor read 4.2 lux; with it off, 0.2. The LED was lighting its own sensor and still could not clear the 13 lux threshold.
- Enabling MQTT over `/settings` does nothing until a reboot: `mqttLoop()` returns early unless `mqtt_initialized` is set, and that only happens in `mqttInit()` at boot. The setting persists and `/settings` echoes it back, which is what makes it convincing — 190 s of silence on the broker, then the topic appears within seconds of a restart.

## [Unreleased] - 2026-09-14

### Fixed (A12 — darkness and a stopped sensor no longer look the same)

- **A dark hallway was being treated as a wedged exposure loop.** `classify_frame_health()` decided on `std` alone, so a genuinely dark scene — the hallway with the light off reads `brightness 5, std 0.1` — produced the same verdict as a sensor that had stopped reading out, and the recovery ladder spent its exposure-rewrite budget on a camera that was working correctly. Three strikes now pass without escalation where they used to open an episode.
- **The discriminator is frame-to-frame identity, not a brightness threshold.** Silicon always has read noise, so a live sensor never returns the same frame twice; a hung one repeats it byte for byte. Measured that evening on this camera at the 160x120 the heartbeat already computes — hung sensor: max|d| 0.00; the closest live case (dark hallway, AGC off): max|d| 1.00. The separation is categorical, so the test is equality rather than a fitted threshold, and `np.array_equal` compares shape as well, so a resolution change mid-episode reads as "not identical" instead of raising.
- **A proven hang now takes precedence over the exposure ladder** and goes straight to a bounded reboot ladder of its own (3 strikes ~= 90 s at the ~30 s heartbeat, 3 reboots, 120 s cooldown), because rewriting AEC/AGC registers cannot restart a readout that has stopped. The exposure ladder's give-up message no longer speculates about a blocked lens when the sensor is demonstrably still producing new frames.
- **Give-up latches are now per ladder.** They were sharing one `gaveup` key, so the exposure ladder giving up early in an episode would have swallowed the frozen-sensor ladder's power-cycle alert hours later — the one message that asks for someone to physically unplug the camera. Found by reading the live state file after deployment; the tests could not catch it because each starts from a fresh state.
- `test_stream_freeze_reboot.py` had been modelling darkness as 120 byte-identical frames, which is the definition of the failure it was supposed to exclude. It now feeds frames uniform to within one level but never twice the same, which is what a live sensor in the dark actually produces.

## [Unreleased] - 2026-09-13

### Changed (A12 — face recognition rebuilt around what the camera can actually see)

- **"No face was resolvable" and "a face was resolvable and matched nobody" are now different answers.** Only the second says anything about the person at the door, and the first is the common case: of 300 stored person frames only 22 % contain a detectable face at all, and only 6.7 % carry one large enough to embed. The detector already distinguished them internally, but carried the result as bare strings that four separate places re-hardcoded — and a fifth did not check at all, so the notification caption appended the sentinel verbatim and Telegram read *"Person detected (Video) (No face)"*. A `FaceOutcome` enum now carries the distinction, with one mapping for the labels already written to the events database. The daily summary reports strangers and unreadable frames separately, which is what says whether alerting on "unknown" was ever justified.
- **The check runs only inside the PIR window, and only on the YOLO person box.** A face measures a median 99 px when somebody presents themselves to the camera and a median 35 px in ordinary passage, so outside that window the check costs full price and answers almost nothing. The person box was already being computed and discarded; cropping to it with margin for the head is free. This bounds an always-on cost to a few frames per occurrence, which is what the original disable was about.
- **One verdict per occurrence instead of one per frame.** The rule is deliberately asymmetric, because recognition is used as a suppressor and never as a stranger detector: a resident verdict needs repeated sightings agreeing on one name, since a false accept there hides a real stranger, while a single unmatched face is enough to report one. Frames that resolved nothing never outvote anything.
- **The backend is OpenCV's own YuNet detector and SFace recogniser.** `dlib`, `face_recognition`, `onnxruntime` and `insightface` are all absent from the image — the lazy import could never have succeeded there — and dlib publishes no wheel, which is why it was never installed. Both OpenCV APIs run on `cv2.dnn`, the same engine the YOLO path already uses and under the same single-thread pinning, so enabling them costs two model files in the data directory and no new dependency. One check measures 64.5 ms against dlib's 251.9 ms.
- **Galleries are tagged with the backend that built them, and a mismatch is refused.** dlib and SFace embeddings are both 128-dimensional but live in different spaces, so no shape check can tell them apart, and comparing across them would produce confident nonsense. Since recognition only ever suppresses an alert, that failure mode means muting a real stranger.
- Measured while enrolling: adding 31 samples captured at the door lifted recall from 5/9 to 9/9 above 0.5 — and lifted an *unenrolled* person from 0.196 to 0.620, past the enrolled person's worst 0.531. More data made the matcher more sensitive and less discriminating. Suppression wants recall and authorisation wants precision, so they want different galleries.

### Fixed (A12 — the stall detection window, reverted)

- **Narrowing the window to 2 s / 3 s was wrong and is back at 18 s / 20 s.** The ordering invariant it shipped alongside is correct and stays: the socket read timeout must be strictly shorter than the freeze heuristic, or a transport break gets recorded as an image-quality event. But the floor is the camera's own per-frame send timeout of 15 s — below that, every hiccup the firmware would have recovered from by itself becomes a teardown, and a teardown costs a median 14 s to reconnect. In the hour after the change the companion tore the stream down 49 times against about one an hour before it.

## [Unreleased] - 2026-09-12

### Fixed (A12 — a wedged exposure loop left the camera blind for 12 hours)

- **A sustained low-detail episode now rewrites the camera's AEC/AGC registers instead of doing nothing.** On 2026-09-11 at 21:00 the clock-driven profile switch to `NIGHT` (AGC forced off) landed in real darkness and wedged the OV3660 auto-exposure loop. The camera then streamed a uniform grey field (`brightness=64.1, std=0.3`) for the next 12 hours. Nothing recovered it: the stream-freeze watchdog never tripped, because a wedged exposure loop keeps delivering perfectly decodable JPEGs at full rate, and the 06:00 `NIGHT`→`DUSK` switch moved brightness `5.0` → `64.1` without restoring a single pixel of detail — re-applying a profile is not enough. The only alert sent was an hourly Telegram saying low light was possible. A12 now escalates to a bounded AEC/AGC rewrite (`POST /settings`: auto off, settle, auto back on), which restored a sharp image immediately when done by hand. It costs two HTTP writes and no downtime, and is a no-op on a genuinely dark but healthy scene, which is what makes it safe on evidence as ambiguous as uniform pixels — unlike the reboot ladder removed in `099fa12`, which the same wedge had survived five times. Bounded by `FLAT_FRAME_MAX_UNWEDGE_ATTEMPTS` (default 3) with the budget persisted across A12 restarts, and re-armed only by a sustained run of textured frames.
- **The low-detail alert no longer blames the lighting.** It used to read *"low light is possible. Automatic reboot skipped"*, which sends the operator looking for a lighting problem — but `brightness=64` uniform grey is not darkness (real darkness on this camera reads ~5). It now states that the exposure registers are being rewritten, and the give-up message names the remaining candidates (genuinely dark or featureless scene, or a blocked lens) instead of implying a reboot was declined.
- Diagnostic note: to tell darkness from a wedge, disable AEC/AGC and sweep the exposure by hand (`{"aec":0,"agc":0,"agc_gain":0,"aec_value":300}`). Detail appearing on that write alone means the exposure loop was wedged, not the sensor, the optics or the light level.

## [Unreleased] - 2026-09-11

### Fixed (Firmware — day/night profile blind to a sealed ambient-light sensor)

- **`updateCameraProfile()` can now switch DAY/DUSK/NIGHT by clock instead of by lux.** An enclosure with a single cutout for the lens seals the LTR-308 behind opaque plastic; it then reads near-zero lux permanently regardless of real room lighting, which locks the profile in `NIGHT` (AGC forced off, heavy denoise) even in broad daylight and produces a flat, washed-out image. This was mistaken for a hung/wedged sensor for most of a debugging session — a soft `/reboot`, a full physical power-cycle, and forcing the IR LED off were all tried first and none of them changed the image, because none of them address a sensor that has no light path at all. Forcing the profile to `DUSK` (full-auto AEC/AGC) immediately produced a sharp image, which is what actually pointed at the ambient-light reading rather than the sensor. `updateCameraProfile()` now reuses the IR LED's existing `time_based` / `night_start_hour` / `night_end_hour` schedule (`POST /ir-control`, no new config surface) as a clock-driven alternative to lux — DUSK during the day window, NIGHT during the night window — for exactly this case. Lux-based switching (three profiles, including `DAY`) remains the default when `time_based` is off.
- Lesson for next time this comes up: check `GET /status` → `camera_profile` and the LTR-308's `ambient_light_lux` before chasing sensor/hardware-fault theories. A near-zero lux reading in a lit room, on a board that streams a sharp image once the profile is forced away from `NIGHT`, points at the sensor's light path (or the enclosure), not the camera.

## [Unreleased] - 2026-07-11

### Added (Firmware — LAN reboot endpoint, v3.12.49)

- **`POST /reboot` — auth-guarded soft restart.** Lets A12 recover a wedged OV3660 over the LAN. A hung sensor that streams uniform gray frames (std ≈ 0) survives stream reconnects and exposure resets, but a soft `ESP.restart()` clears it without a physical power-cycle (verified 2026-07-11). The handler flushes a JSON response, logs `reboot_cmd` to the event log, waits 500 ms, and restarts. Basic-auth guarded so only the configured client can trigger it.
- **Control-server `max_open_sockets` raised 3 → 7.** The GUI, websocket log, and A12 status polling share the port-80 server; three sockets exhausts it under ordinary use while the independent video stream on port 81 keeps running, making the GUI appear dead. `max_uri_handlers` 70 → 74 for the new endpoint plus headroom.

### Fixed (Firmware — power-health accuracy, v3.12.49)

- **Commanded soft restarts no longer trip the power detector.** `getRestartsInWindow()` can now exclude `ESP_RST_SW` boots, and `power_health`'s rate check uses that mode — 3+ intentional reboots in an hour (OTA, `POST /reboot` from A12's recovery ladder) are not a failing supply and must not flip `power_health` to "suspect" (StatusMonitor alerts on it). `restarts_1h`/`restarts_24h` in `/health` still count every boot.

### Added (A12 — flat-frame recovery ladder, v3.12.49)

- **Escalating auto-recovery for hung-gray streams.** The 2026-07-08 episode showed a hung stream keeps delivering decodable but uniform JPEGs, so the 20 s freeze timeout never trips and exposure resets (SCCB writes) don't recover it. The pipeline now escalates, each step rate-limited by a cooldown (default 120 s): after N uniform frames (default 5) it **forces a stream reconnect** (clears the A12-side stale-connection failure mode); after `flat_frame_reboot_after` reconnects (default 3) it **reboots the camera over the LAN** via the new `POST /reboot`; after `flat_frame_max_reboots` reboots (default 5) it **gives up and alerts once** — the camera likely needs a physical power-cycle. Uniform *black* frames escalate too (judged by flatness, not the "dark" fault label). Configurable via `FLAT_FRAME_RECONNECT_STRIKES`, `FLAT_FRAME_RECONNECT_COOLDOWN`, `FLAT_FRAME_REBOOT_AFTER`, `FLAT_FRAME_MAX_REBOOTS`, `FLAT_FRAME_HEALTHY_REQUIRED`, `FLAT_FRAME_NOTIFY_INTERVAL` env vars.
- **Persistent episode state (`flat_episode.py`).** Without persistence each process restart re-sends every alert and re-arms the reboot budget — the 2026-07-10 overnight episode produced 287 Telegram messages. A tiny JSON state file (survives container restarts) rate-limits per-key episode notifications (default 1 h), persists the reboot budget and the give-up latch, and keeps an in-memory mirror so rate-limiting survives a full `/data` disk. The episode ends only after a sustained run of textured frames (default 10 heartbeats — dark night frames count, a wedged sensor emits uniform ones), which re-arms the ladder and the onset alert for the next genuine hang; a scene flapping around the std threshold can neither regain its reboot budget nor re-fire the "recovered" message per transition.
- **Forensic evidence capture.** On a forced reconnect the last raw JPEG the stream delivered is dumped to the screenshot folder (`flat_debug_raw_*.jpg`, newest 20 kept) — a second stream client starves, so this is the only way to see the actual bytes A12 received during an episode.

### Fixed (A12 — stream reconnect hygiene, v3.12.49)

- **Fresh HTTP session per stream connect.** The 2026-07-10 hung-gray episode survived every in-process reconnect that reused the pooled `requests.Session`; only a fresh process recovered. `get_stream()` now rebuilds the session first, removing stale pooled-connection state as a reconnect variable.
- **Self-inflicted reboots don't spam Telegram.** A commanded camera reboot takes the ESP32 offline for ~15-25 s; the reconnect loop now treats that window as expected instead of firing the "not responding (STUCK)!" / "back online!" / recovery-snapshot trio for an outage A12 itself requested.
- **Startup announcement is never suppressed.** Every A12 (re)start is announced (a crash-loop must stay visible on the primary monitoring channel); an ongoing flat episode is noted in the message instead of muting it.
- 21 new tests: `test_flat_episode.py`, `test_flat_reconnect.py`, `test_stream_reconnect.py`.

### Fixed (A12 — night false-positive reduction)

- **PIR YOLO gate (`pir_recording.require_yolo_for_telegram`).** New boolean flag (default `false`). When `true`, a PIR sensor trigger always saves a local MP4 clip but withholds the Telegram notification until YOLO confirms a person within the existing `external_yolo_until` window. Eliminates false "Motion detected" Telegram spam caused by an external PIR-activated street light turning on and triggering a brief brightness change in the camera frame. Configurable via `PIR_RECORDING_REQUIRE_YOLO_FOR_TELEGRAM=true` env var.

- **Brightness watchdog (`brightness_watchdog_threshold`, `brightness_watchdog_strikes`).** Detects AEC freeze on OV3660 (UXGA mode) where the sensor locks near-zero exposure and produces permanently dark frames. After N consecutive heartbeat periods (default 2 × 30 s) below the brightness threshold (default 20), the watchdog resets AEC/AGC to sane starting values and sends a Telegram notification. Wired via `camera_reset_fn` callback in `Application`.

### Fixed (Firmware + A12 — detection-stream stability)

- **Detection-stream capped at ~10 FPS + `SO_SNDTIMEO` raised 500 ms → 15000 ms (rate-limited streams only).** The stream dropped ~30×/hour (`Stream error: Response ended prematurely` in A12 logs, each followed by a full reconnect + settings re-apply + audio reconnect). Server-side instrumentation (`wsLog` in the handler break paths, readable via `/log`) proved drops were socket send failures. Root cause: the handler pushed up to 30 FPS of UXGA JPEG while the A12 consumer decodes at most 10 FPS (`stream_active_decode_fps`; 2 FPS idle), chronically backing up the ESP32 TCP send buffer. The rate cap keeps the wire rate near the useful consumer rate, and the longer send timeout lets the connection ride out short A12 stalls while staying below A12's 20 s frozen-stream reconnect. The GUI stream keeps the tight 500 ms timeout so dead browser tabs are reaped quickly.

- **A12 stream reader split into drain + decode threads.** The HTTP reader now only drains MJPEG bytes into a bounded raw-JPEG queue; `cv2.imdecode` and FPS throttling run in a separate decode thread. When A12 is busy encoding clips or sending notifications, the socket is still drained and stale frames are dropped locally instead of blocking the ESP32 sender.

### Added (Firmware — restart-rate detection, v3.12.48)

- **Boot-timestamp ring buffer for true restart-rate.** The cumulative power counters could only report lifetime totals ("103 POWERON ever"), which never clears and can't distinguish a healthy device from one currently rebooting in a loop. The firmware now persists the wall-clock time + reset reason of the last 16 boots to LittleFS (`/boot_history.bin`, magic+version guarded, survives power loss unlike RTC memory). `/health` exposes `restarts_1h`, `restarts_24h`, and `restart_time_synced`. `power_health` "current" now trips primarily on a burst (≥3 restarts within an hour) — the real signature of a failing supply — and self-clears. Timestamps are recorded lazily from `loop()` once NTP has synced (no valid time exists at boot); until then it falls back to the recent-boot heuristic.

### Fixed (Firmware — health/mDNS consistency, v3.12.48)

- **mDNS no longer advertises RTSP (554) under `LITE_MODE_NO_RUNTIME_TASKS`.** The RTSP server is skipped at boot in lite mode, but the mDNS record was still published unconditionally, so clients discovered a dead service and hung on connect. The `MDNS.addService("rtsp", ...)` call is now guarded by the same `#ifndef LITE_MODE_NO_RUNTIME_TASKS` as the server start. Audio (82) advertising is unchanged — that server runs whenever `INCLUDE_AUDIO` is set.
- **`power_health` "current" now recognises POWERON, not just BROWNOUT.** On this board a degraded supply manifests as a cold-boot POWERON (VBUS lost), not a brownout — the field unit shows 103 POWERON vs 1 brownout — so the previous BROWNOUT-only check never fired for the real failure mode. The current-suspect flag now trips on a recent (<10 min uptime) POWERON *or* BROWNOUT and self-clears once the device proves stable. Lifetime `power_health_lifetime` is unchanged. (True rate-based detection still needs persisted boot timestamps — tracked as TODO.)
- **`/health` JSON document over-provisioned (1280 → 2048 bytes).** After the stream-diagnostics and power-counter fields were added, the `StaticJsonDocument` was close to capacity; ArduinoJson truncates silently on overflow, which would hand A12 invalid JSON. The handler runs on the 20 KB control-server task, so the larger stack document is safe.
- **Stale `INCLUDE_TELEGRAM` comment corrected in `config.h`.** The comment claimed Telegram was disabled in A12 mode due to heap drift, but it is enabled via the `-DINCLUDE_TELEGRAM` build flag and the heap drift was fixed in v3.12.34. The comment now documents the actual single source of truth.

### Fixed (Firmware — tamper detection)

- **`TAMPER_MIN_LUX` raised 2.0 → 8.0.** Location has 3–5 lux ambient at night. The previous threshold of 2.0 barely filtered anything, causing AEC overcompensation after a neighbouring PIR street light flash (3–5 lux) to produce false "⚠️ Tamper alert: camera_covered" alerts. At 8.0 the gate only trips when genuine ambient light is present and the lens is simultaneously dark.

---

## [3.12.44] - 2026-05-27

### Added (A12 — Groq vision face recognition + Nuki unlock)

- **Groq vision face recognition (`groq_vision.py`).** Drop-in replacement for local dlib face recognition. Uses LLaMA 4 Scout (free Groq API) to compare a live camera frame against JPEG reference photos stored in `known_faces/<name>/`. No model training required — add a person by dropping 2–3 photos in a folder.
  - `confidence ≥ 0.90` → known person: Telegram suppressed, Nuki unlock triggered automatically
  - `confidence 0.65–0.89` → uncertain: Telegram sent with name hint for manual confirmation
  - `confidence < 0.65` → unknown person: full Telegram alert
  - API calls rate-limited to 1 per 30 s to stay within Groq free tier (1000 req/min)

- **Nuki Smart Lock auto-unlock via Home Assistant.** When a known person is confirmed at high confidence, A12 calls `lock.unlock` on the configured HA entity (`NUKI_LOCK_ENTITY_ID`). Every unlock is logged locally with a photo in the event database.

- **Known-person motion suppression.** After a known person is identified, PIR-triggered motion Telegram notifications are suppressed for 60 s — no duplicate alerts when the same person triggers the PIR sensor multiple times in one pass.

### Fixed (A12 — detection stability)

- **PIR false-positive reduction.** Raised PIR-triggered YOLO thresholds: `YOLO_PIR_NOTIFY_CONFIDENCE_THRESHOLD` 0.45 → 0.60, `YOLO_PIR_PERSON_CONFIRMATIONS` 1 → 2. Lighting changes (clouds, passing cars) no longer trigger person alerts.
- **Memory spike fix.** `CLIP_POST_SECONDS` 15 → 30, `ADAPTIVE_CLIP_MAX_POST_SECONDS` 60 → 30, `AUDIO_BUFFER_SECONDS` 22 → 10. Prevents OOM on scenes with frequent PIR triggers (e.g., staircase-mounted sensors).
- **Stream read timeout** raised 15 s → 30 s to handle temporary WiFi latency without reconnect.
- **Sabotage detection timeout** raised 30 s → 60 s to reduce false tamper alerts during stream recovery.

### Fixed (Firmware)

- Removed stray `esp_task_wdt_reset()` calls from HTTP handlers and OTA handler. httpd tasks are not subscribed to the WDT; calling reset from them had no effect and cluttered the code.
- Reverted tamper detection lux-gating (v3.12.43 attempt) — caused a crash loop on first boot after OTA flash when the lux sensor read 0.0 before the first measurement cycle completed.

---

## [3.12.43] - 2026-05-23

### Fixed (Firmware — settings GUI)

- **`person_telegram_photo` toggle in web UI.** The "Person detection (AI)" settings section now shows a dedicated toggle for sending Telegram photos on AI detections (CONFIDENT/UNCERTAIN). Previously only configurable via `POST /settings` JSON API.
- **`person_recheck_interval` in web UI.** Idle scan interval (person check when no motion) now editable in settings (1–120 s, default 12 s).

---

## [3.12.42] - 2026-05-23

### Changed (Firmware — detection sensitivity, idle scan)

- **`PD_MIN_DETECTIONS` 2 → 1.** A single FOMO centroid is now sufficient for `raw_detected=true`. The temporal filter (`PD_TEMPORAL_FRAMES=2`) and ByteTrack (`TRACKER_MIN_HITS=2`) provide the false-positive rejection that the centroid count was approximating — requiring 2 centroids was silently dropping valid single-centroid person detections.
- **`IDLE_SCAN_MS` 30000 → 5000.** Person detection task now runs an idle scan every 5 s (was 30 s). Enables the temporal filter to get its second consecutive frame while the person is still in view.

### Fixed (Firmware)

- **`person_telegram_photo` independent of `motion_telegram_photo`.** Added dedicated `person_telegram_photo` bool config field (default `true`). Previously, disabling `motion_telegram_photo` (e.g. when running A12 as the notification engine) silently suppressed CONFIDENT and UNCERTAIN person detection photos as well. CONFIDENT and UNCERTAIN fallback paths now check `config.person_telegram_photo`; the AI motion fallback continues to check `config.motion_telegram_photo`. Exposed in `/status` and configurable via `POST /settings`.
- **`/status` JSON capacity** (`StaticJsonDocument` 1536 → 2048 bytes).

### Fixed (A12)

- **MQTT duplicate subscription** (`mqtt_client.py`). Client was re-subscribing to `esp32cam/.../motion` and `esp32cam/.../person_uncertain` on every MQTT reconnect. Added `clean_session=True` so the broker always starts a fresh session and subscriptions are set exactly once per connect.
- **Forced YOLO log label** (`pipeline.py`). Log now reads `shared_state["external_yolo_source"]` (`esp32_motion`, `esp32_uncertain`, or `ha_sensor`) instead of the hardcoded `"HA/Zigbee sensor"` string.

---

## [3.12.41] - 2026-05-23

### Changed (Firmware — TFLite Micro + ESP-NN, inference 3500ms → 314ms)

- **Model re-exported from Edge Impulse as TFLite Micro** (non-EON, `EI_CLASSIFIER_COMPILED=0`). Previous EON export (`_compiled.cpp`) was incompatible with ESP-NN runtime — all three EON+ESP-NN variants caused `CORRUPT HEAP` or `TG1WDT_SYS_RST`. TFLite Micro export uses the standard TFLite Micro interpreter which supports ESP-NN natively on ESP32-S3.
- **ESP-NN enabled** (`EI_CLASSIFIER_TFLITE_ENABLE_ESP_NN=1`). SIMD acceleration active.
- **Inference time: ~3500ms → ~314ms** (11× speedup). Measured on first idle scan after boot. Heap after inference: 79 KB (healthy, stable).
- **Static DRAM: 20.6%** (67 644 B) — TFLite Micro interpreter is slightly more compact than EON generated code.
- **Model version: 1.0.9** (`Person_detection_FOMO_inferencing`, deploy version 9). Library in `firmware/lib/ei-person-detection-fomo/`.
- **Version bump** — `3.12.41 (TFLite Micro + ESP-NN)`.

---

## [3.12.40] - 2026-05-23

### Changed (Firmware — DRAM optimization, ESP-NN investigation closed)

- **`ws_log` ring buffer moved from static DRAM to PSRAM.** Was `100 × 200` chars = 20 KB static DRAM. Now allocated via `heap_caps_malloc(MALLOC_CAP_SPIRAM)` at init, capacity reduced to `60 × 160`. If PSRAM unavailable, log history silently disabled (HTTP `/log` still works, just no history).
- **`sd_logger` 4 KB write buffer moved from static DRAM to PSRAM.** Was a static `char sdl_buf[4096]` in BSS. Now `heap_caps_malloc` at `sdLogInit()`. SD log sessions disabled if PSRAM alloc fails.
- **`CORE_DEBUG_LEVEL` lowered 3 → 1.** ESP-IDF debug verbosity reduced now that boot stability issues are resolved. Saves serial bandwidth and minor CPU overhead.
- **Static DRAM reduced: 29.0% → 21.6% (95 028 → 70 940 bytes).** Net saving ~24 KB, giving more headroom for runtime heap.
- **ESP-NN investigation closed.** All three approaches tested and failed on DFR1154 with the current Edge Impulse EON export:
  - `EI_CLASSIFIER_ALLOCATION_STATIC + ESP_NN=1`: DRAM 56.8%, boots, but first PD trigger causes `CORRUPT HEAP` in `tflite_learn_*_reset()` at `ei_free()`.
  - `ESP_NN=1` without static arena (PSRAM arena): DRAM 21.7%, same `CORRUPT HEAP` on first PD trigger.
  - `ESP_NN=1` + enlarged arena (140 KB): heap corruption gone, but `TG1WDT_SYS_RST` on first idle scan — ESP-NN + PSRAM dynamic arena interaction causes WDT.
  - **Root cause:** EI EON compiler generates code incompatible with ESP-NN runtime on this hardware. Not a DRAM budget problem — a model export problem.
  - **Path forward:** re-export the model from Edge Impulse as plain **TFLite Micro** (non-EON) format, which uses the standard TFLite Micro interpreter known to work with ESP-NN on ESP32-S3.
- **Version bump** — `3.12.40 (DRAM opt, ESP-NN investigated)`.

---

## [3.12.39] - 2026-05-23

### Added (Firmware + A12 — UNCERTAIN→MQTT routing)

- **UNCERTAIN detections now routed via MQTT to A12 for YOLO verification.** When `PersonDecision::UNCERTAIN` fires and MQTT broker is reachable, ESP32 publishes `esp32cam/{device}/person_uncertain` (`{"detected":true,"confidence":0.XX}`). A12 receives it, opens a YOLO window (`external_yolo_source = "esp32_uncertain"`), and runs server-side inference — Telegram alert sent only if YOLO confirms. No Telegram spam from borderline ESP32 detections.
- **Graceful degradation (standalone mode).** If MQTT not connected, UNCERTAIN falls back to direct Telegram (v3.12.38 behavior). No silent drops.
- **`mqttPersonUncertainConnected()` + `mqttPublishPersonUncertain(float)`** added to `mqtt_handler.cpp/h`.
- **A12 `mqtt_client.py`:** subscribes to `person_uncertain` topic, parses JSON payload, fires `esp32_person_uncertain` callback.
- **A12 `__main__.py`:** `esp32_person_uncertain` handler opens YOLO window, sets `external_yolo_source = "esp32_uncertain"`, calls `force_yolo_event.set()`.
- **Version bump** — `3.12.39 (UNCERTAIN→MQTT+A12)`.

---

## [3.12.38] - 2026-05-23

### Added (Firmware — UNCERTAIN→Telegram fallback, AI fallback 5s)

- **`UNCERTAIN` detections send Telegram directly** when MQTT/A12 not available (standalone mode). Caption includes confidence % and Subject ID. Uses same track dedup (`objectTracker.getNextUnnotified()`) and `person_detection_cooldown` as `CONFIDENT` to prevent alert flooding.
- **`MOTION_AI_FALLBACK_MS` reduced 12 000 → 5 000 ms.** One FOMO inference cycle takes ~2.2 s; 5 s gives one full cycle + overhead before the fallback motion photo fires. Reduces latency for scenes where AI finds no person.
- **`g_lastPersonPhotoTime` updated on UNCERTAIN Telegram send** — suppresses redundant AI fallback photo for the same event.
- **Version bump** — `3.12.38 (UNCERTAIN→Telegram)`.

---

## [3.12.36] - 2026-05-23

### Changed / Added (Firmware — three-state PD, PERF log, split cooldown)

- **Three-state `PersonDecision` enum** (`NONE` / `UNCERTAIN` / `CONFIDENT`). Confidence ≥ 75% → `CONFIDENT` → Telegram (unchanged). Confidence ≥ runtime threshold (default 60%) but < 75% → `UNCERTAIN` → serial log only, A12 routing pending (task #5). Below threshold → `NONE`. Current decision visible via `/status` as `person_last_decision`.
- **PERF counters added to 30s log.** Every 30s serial log now includes: `PERF: infer_ms=%u motion=%u pd_pos=%u pd_neg=%u tg_sent=%u fallback=%u`. Counters: `motion_trigger_count` (motions that woke PD task), `ai_fallback_count` (fallback photos sent without AI confirm), `pd_positive_count` / `pd_negative_count` (inference outcomes), `last_inference_ms`.
- **ESP-NN investigation (attempted, reverted):** `EI_CLASSIFIER_ALLOCATION_STATIC` + ESP-NN=1 tested — causes crash on boot (DRAM budget: 210/327 KB = 64%, leaves only ~118 KB heap, insufficient for WiFi + FreeRTOS + TLS simultaneously). Tensor arena (117 KB) remains in PSRAM. ESP-NN stays disabled until DRAM budget is reduced or a PSRAM+ESP-NN path is found.
- **Version bump** — `3.12.36 (three-state PD, PERF log, split cooldown)`.

---

## [3.12.35] - 2026-05-23

### Changed (Firmware — split person cooldown + recheck)

- **`person_recheck_interval` config field added** (default 12 s, range 5–120 s). Previously `personDetectionTask` used `person_detection_cooldown` (60 s) for both inter-photo cooldown and presence re-check wait. Now they are independent: `person_detection_cooldown` controls Telegram rate, `person_recheck_interval` controls how quickly a stationary person's presence state is re-evaluated and cleared after they leave.
- **Version bump** — `3.12.35 (split person cooldown + recheck)`.

---

## [3.12.34] - 2026-05-23

### Fixed (Firmware — heap TLS reuse + thresholds)

- **Shared `s_telegram_client` (static WiFiClientSecure) for all Telegram sends.** `sendTelegramNotificationSync` previously used `HTTPClient::begin(url)` which internally creates a new `WiFiClientSecure` per call, causing the same mbedTLS context alloc/free fragmentation that was fixed in `telegramMultipartUpload` in v3.12.33. Both paths now share one static instance (`s_telegram_client`) — allocated once, never freed. All sends are serialized through `telegramTask` so there is no concurrent access risk.
- **`max_alloc` guard in `sendTelegramPhotoSync` raised from 18 KB → 32 KB.** mbedTLS needs a ~32 KB contiguous heap block for SSL input/output record buffers. 18 KB was too low to catch fragmentation before TLS fails mid-handshake.
- **Low-heap warning threshold in `checkMemoryHealth` lowered from 65 KB → 55 KB.** Operating baseline after static TLS client is ~64 KB; 65 KB was triggering false warnings on every 30s check.
- **WiFi reconnect heap guard lowered from 70 KB → 55 KB** (line in `loop()`). At 70 KB the guard always deferred reconnect attempts since baseline heap is ~64 KB — WiFi could never recover from a dropout.
- **Heap log enriched:** 30s periodic log now includes `max_alloc`, `frag%` (max_alloc/free_heap), and `drift` (bytes lost since boot baseline). Makes trend analysis possible from serial log alone.
- **Task stack high-water marks** logged hourly alongside WiFi signal check.
- **Planned restart tier added to `checkMemoryHealth`:** if heap stays below 50 KB for >60s (but above the 30 KB emergency floor), performs a clean `esp_restart()`. Catches slow leaks well before the hard crash threshold.
- **Version bump** — `3.12.34 (heap TLS reuse + thresholds)`.

---

## [3.12.33] - 2026-05-23

### Fixed (Firmware — TLS heap fragmentation)

- **`WiFiClientSecure` instance in `telegramMultipartUpload` changed to `static`.** Each TLS connection previously allocated ~35 KB of SSL context and record buffers, then freed them, leaving the heap fragmented. After 12 sends `max_alloc` dropped from 36 KB → 20 KB. The static instance is created once; `client.stop()` before each use resets session state without re-allocating the underlying TLS context.
- **Heap guard in `sendTelegramPhotoSync` changed to dual check:** `free_heap < 55 000 || max_alloc < 18 000`. The old `free_heap < 65 000` fired even when TLS could still connect (observed: TLS succeeded with 65 KB free), and also failed to detect a fragmented heap with plenty of total free bytes but no contiguous block for mbedTLS.
- **Version bump** — `3.12.33 (TLS heap defrag)`.

---

## [3.12.32] - 2026-05-23

### Fixed (Firmware — Telegram boot hang + TLS CPU starvation)

- **`telegramQueue` and `telegramTask` are now created before `MDNS.begin()` and `ArduinoOTA.begin()`.** On ESP32-S3 + Arduino 3.0.0 both calls can hang indefinitely on some boot cycles; the queue was silently never created and all photos fell through to the sync fallback path forever.
- **`telegramTask` priority raised from 1 → 3** (equal to `personDetectionTask`). At priority 1 the TLS handshake (RSA/ECC operations) was starved of Core 0 time by higher-priority tasks, causing `client.connect()` to hang without a timeout and holding ~32 KB of TLS buffers until the heap crashed.
- **Heap guard in `sendTelegramPhotoSync` raised from 50 KB → 65 KB.** mbedTLS allocates ~32 KB for input/output SSL record buffers; the old 50 KB threshold left too little margin, causing TLS to fail mid-handshake and corrupt heap state.
- **`telegramTask` heartbeat log** (every 10 s): `📱 telegramTask alive: uptime= queue= backoff_rem= heap=` — confirms the task is alive and shows queue depth / backoff state without needing USB serial re-attach.
- **`telegramTask` stack increased 24 576 → 32 768 bytes** to give TLS + JSON operations safe headroom.
- **Version bump** — `3.12.32 (telegram boot hang + TLS fix)`.

---

## [3.12.31] - 2026-05-22

### Fixed (Firmware - Telegram queue fallback)

- **Added a synchronous fallback when the Telegram async queue is unavailable.** A confirmed person alert now attempts direct photo upload instead of being dropped before enqueue.
- **Added explicit enqueue failure reasons.** `sendTelegramPhoto()` now logs `photo_no_credentials`, `photo_invalid_jpeg`, `photo_psram_alloc`, `photo_queue_full`, or `photo_sync` instead of only returning false.
- **Added queue/task readiness to `/status`.** `telegram_queue_ready` and `telegram_task_ready` show whether the async Telegram path exists after boot.
- **Version bump** - `3.12.31 (telegram queue fallback)`.

---

## [3.12.30] - 2026-05-22

### Fixed (Firmware - person photo enqueue)

- **Person alerts now queue the same JPEG frame that AI just confirmed.** This removes the race where a `person` event could be logged, but the later attempt to acquire a fresh ring-buffer frame failed and no Telegram photo was queued.
- **Added last person inference telemetry to `/status`.** `person_last_detected`, `person_last_confidence`, and `person_last_detections` show whether the latest AI scan actually passed the detector and with what score.
- **Photo enqueue failures are now visible.** Failed person-photo queue attempts log `telegram_failed: photo_enqueue`, and `sendTelegramPhoto()` increments Telegram failure telemetry for missing credentials, invalid JPEG, missing queue, or PSRAM allocation failure.
- **Version bump** - `3.12.30 (person photo enqueue fix)`.

---

## [3.12.29] - 2026-05-22

### Fixed (Firmware — Telegram delivery confirmation)

- **Person tracks are now marked notified only after Telegram confirms the photo upload with HTTP 200.** If a photo is queued but the async upload later fails, the same track remains unnotified and can retry after the person cooldown instead of being silently suppressed.
- **Added `telegram_sent` events.** Successful photo/text/document sends now appear in `/events`, including photo size and person track id when applicable.
- **Added Telegram queue telemetry to `/status`.** `telegram_queue_depth`, `telegram_uploading`, `telegram_sent`, `telegram_fail`, and `telegram_drops` expose whether photos are stuck in queue, currently uploading, confirmed sent, failed, or dropped.
- **Version bump** — `3.12.29 (telegram delivery telemetry)`.

---

## [3.12.28] - 2026-05-22

### Fixed (Firmware — person detection trigger)

- **Person detection no longer depends only on motion.** `personDetectionTask` now performs an idle AI scan every 30 seconds when no presence is active, so slow or stationary arrivals can still be detected even when the motion grid stays below threshold.
- **Keeps existing motion-triggered fast path.** Motion still wakes the AI task immediately; the idle scan is only a fallback for missed motion triggers.
- **Version bump** — `3.12.28 (idle person scan)`.

---

## [3.12.27] - 2026-05-22

### Fixed (Firmware — Telegram photo delivery)

- **Person detection was firing, but photos could still disappear after one TLS write failure.** `telegramTask` now retries a failed photo upload once before freeing the PSRAM JPEG copy. This keeps the retry bounded, avoiding the old unbounded retry/leak pattern.
- **Photo queue handoff now returns success/failure.** Person tracks are marked notified only after the photo is accepted into the Telegram queue; if queueing fails, the next presence re-check can try again.
- **JPEG quality default/migration changed to 12 for standalone Telegram.** UXGA frames at quality 8 were often ~90-110 KB and hit `write_failed` on the weak HTTPS path; quality 12 keeps the photo smaller while preserving enough detail for detection review.
- **Version bump** — `3.12.27 (telegram photo retry)`.

---

## [3.12.26] - 2026-05-22

### Fixed (Firmware — standalone Telegram)

- **DNS override after the WiFi connection comes up** — `WiFi.begin()` is now followed by setting the primary DNS to `8.8.8.8` and the secondary to `8.8.4.4`. The router's DNS failed intermittently when resolving `api.telegram.org` right after association (error -54, DNS timeout), which turned every photo upload into `telegram_failed: connection refused`. `HTTPClient` (text notifications) was less exposed to it thanks to different timing at boot.
  ```cpp
  // connectWiFi() — after WL_CONNECTED
  WiFi.config(WiFi.localIP(), WiFi.gatewayIP(), WiFi.subnetMask(),
              IPAddress(8, 8, 8, 8), IPAddress(8, 8, 4, 4));
  ```
- **Retry loop removed from `sendTelegramPhotoSync`** — the previous three-attempt implementation called the whole of `telegramMultipartUpload`, TLS handshake included, on every try, which leaked ~470 B per session from the mbedTLS entropy/RNG context. Over ~3 h of busy detection the heap fell from 110 KB to 26 KB, at which point the `heap < 50000` check skipped every photo. Back to a single attempt; the DNS fix is what makes the first one reliable.
- **Upload chunk size lowered 2048 → 512 B** — smaller TLS records are gentler on heap fragmentation while person-detection inference runs alongside, since that allocates temporary buffers on the heap.
- **Event log extended to the silent failure paths** in `telegramMultipartUpload`:
  - `write_failed` — `client.write()` returned 0 (TCP drop mid-upload)
  - `response_timeout` — the server did not answer within timeoutMs
  - `api_XXX` — the Telegram API returned a non-200 code
  - `429_backoff:Xs` — rate limiting (previously logged only to Serial)

### Build profile (standalone, INCLUDE_TELEGRAM)

- RAM: ~29 % (94 884 B / 327 KB), Flash: ~25 % (1 599 605 B / 6.29 MB)
- `free_heap` at boot: ~105 KB, stable (no drift after 30+ min)

---

## [3.12.18] - 2026-05-22

### Changed (Firmware)

- **Motion detection thresholds tightened** — `MOTION_PIXEL_THRESHOLD` raised 20 → 28, `MOTION_UPPER_PCT` lowered 70 → 50 %, `MOTION_CONFIRM_FRAMES` raised 2 → 3, `MOTION_EMA_ALPHA_DAY` raised 0.92 → 0.95, training period 15 → 20 frames. Eliminates false triggers caused by gradual lighting shifts (sunrise/sunset, indoor lights switching).
- **Brightness-jump reset threshold** lowered 80 → 40. Faster background reset on abrupt light changes (e.g. switching a room light on/off).
- **HTTP OTA** (`/update`) — POST endpoint accepts raw firmware binary; GET serves an upload form. `[env:ota]` in `platformio.ini` uses `curl --data-binary` for `pio run -e ota -t upload`. Replaces broken ArduinoOTA (UDP/3232).
- **MQTT reconnect** — `mqttReconnect()` re-calls `setServer()` on every attempt so credentials configured after boot (via `/credentials`) take effect without a reboot.

### Changed (A12)

- **ESP32 MQTT motion as PIR trigger** — `esp32cam/<device>/motion ON` now opens a 15 s YOLO window (`external_yolo_until`), fires `force_yolo_event`, and sets `sensor_confirmed = True` in person-event scoring. Result: YOLO score jumps from 55 (camera-only) to 115+ (sensor + PIR bonus), crossing the 70-point notify threshold. Previously the camera's own motion signal was not counted as sensor confirmation and no Telegram was sent.
- **Motion MQTT log level** — `motion: OFF` messages downgraded INFO → DEBUG. Eliminates 2 log lines/second spam in production.

---

## [A12 v2 — 2026-05-20] - 2026-05-20

Changes to the A12 companion system (`a12_system/`).

### Added

- **Reconnect exponential backoff** — stream reconnect delay now scales from 5 s up to 60 s max (5 → 10 → 20 → 40 → 60 s) instead of a fixed 5 s interval. Eliminates hundreds of identical log lines during long camera outages.
- **Recovery snapshot** — when the ESP32 stream comes back after a `STUCK` state, A12 captures the first frame and sends it to Telegram alongside the "back online" message. Lets you visually confirm the camera view without opening logs.
- **Container resource monitor** — `StatusMonitor` checks cgroup v2 memory every 60 s. Sends a Telegram alert when working-set RAM exceeds 85 % of the container limit; clears below 70 %. Also publishes `camera/status/mem_mb` and `camera/status/mem_pct` to MQTT.
- **Face recognition gate in daily summary** — the "Obličeje: X known / Y unknown" line in the daily Telegram digest is now suppressed when `face_recognition.enabled=false`. Previously it showed stale cumulative counts from earlier sessions even after face recognition was disabled.

### Changed

- **Docker `mem_limit`** — reduced from `1500m` to `1g`. Idle consumption ~170 MB; measured peak (full clip buffer + YOLO + ffmpeg) ~270 MB; 1 GB gives comfortable headroom.
- **DOCKER.md** — replaced hardcoded local paths with generic `/opt/a12-data` example and added data-directory setup steps.

---

## [3.12.16] - 2026-05-18

### Added

- **SD debug logger** (`sd_logger.cpp`, `sd_logger.h`) — session-based logging to microSD. 4 KB in-RAM buffer, flush every 60 s, auto-stop after 4 h, automatic cleanup (files older than 30 days / total size > 50 MB). Zero overhead when disabled. API: `POST /sd-log {"action":"start|stop|flush","timeout_h":N}`, `GET /sd-log`. Dashboard **SD Log** toggle wires directly to this API.
- **Dashboard SD Log toggle** — fifth firmware toggle on the dashboard; mirrors the sd-log start/stop API. No page reload required.

### Changed

- **Dashboard info cards expanded to 10** — IP, Uptime, RAM (color-coded), PSRAM (+ usage % sublabel), WiFi RSSI (color-coded), FPS, Chip temperature (°C), Lux, Camera profile, Firmware version.
- **`/status` response extended** — now returns `is_recording`, `camera_profile`, `chip_temp_c`, `wifi_channel`, `stream_fps`, `psram_usage_pct`.
- **Dashboard tool count: 13** — added PSRAM Stats, Stream Stats, Audio Status, Audio Stream entries to the tools panel.
- **Version bump** — `3.12.16 (SD logger, dashboard+status fixes)`.

### Build profile (A12 mode)

- RAM: 35.3 % (115 756 B / 327 KB), Flash: 22.5 % (1 418 041 B / 6.29 MB)
- `free_heap` at boot: **82–87 KB**, `max_alloc_heap`: ~74 KB
- Config: `INCLUDE_TELEGRAM=off`, `INCLUDE_AUDIO=on`, `LITE_MODE=on`

---

## [A12 v2 — 2026-05] - 2026-05-18

Changes to the A12 companion system (`a12_system/`) accumulated since initial Docker release.

### Added

- **Event scoring** — every detection event gets a numeric score (PIR contribution + YOLO confidence × confirmations). Two configurable gates: `notify_threshold` (default 70) triggers Telegram, `local_record_threshold` (default 45) saves a local clip. Events below both thresholds are silently discarded. Eliminates most false-positive notifications without increasing confirmation counts.
- **PIR recording without YOLO** — `_handle_pir_recording` saves a clip + snapshot on every new PIR trigger even when YOLO finds nothing (useful for fast-moving subjects that exit frame before the 2-frame confirmation window).
- **Adaptive clip length** — post-event window extends while PIR or YOLO remains active; hard cap at `max_post_seconds` (60 s). No manual tuning needed for long walk-through events.
- **Pre-event buffer always active** — frame buffer fills continuously at idle FPS so a full 5 s of pre-frames is available on the first PIR trigger. Previously the buffer was empty on the first event of the session and produced clips with no pre-footage.
- **Animals → Telegram** — bird / cat / dog detections now follow the same notification pipeline as persons: MP4/GIF/JPEG clip + Telegram message with confidence and timestamp. Previously animal detections were logged only.
- **HA/MQTT expanded control surface** — `runtime_config.update_from_mqtt` now accepts 10 additional keys over MQTT: `periodic_yolo_interval`, `notify_threshold`, `local_record_threshold`, `telegram_media_mode`, `telegram_enabled`, `face_recognition`, `require_sensor`, `pir_cooldown`, `telegram_cooldown`, `detection_cooldown`. Home Assistant discovery exposes pipeline state, event score, stream FPS, and an animal binary sensor.
- **Daily Telegram summary** — sent every day at 08:00: 24 h detection delta, face recognition stats (if enabled), system uptime.
- **Face recognition best-match** — `face_distance()` compares against all known encodings and returns the closest match. Previously the first encoding that passed the threshold was accepted, producing wrong IDs when multiple people share similar encodings.
- **`requirements-face.txt`** — separate pip requirements file for the optional face recognition stack (`dlib`, `face_recognition`). Main `requirements.txt` stays lean; face stack is installed only when `FACE_RECOGNITION_ENABLED=true`.

### Changed

- **Telegram media mode dispatch** — configurable per-event: `mp4` / `preview_mp4` (short re-encoded preview) / `snapshot` / `text` / `none`. `preview_mp4` re-encodes a short sampled clip before sending to stay within Telegram file size limits.
- **Pre+post frame merge** — `frame_buffer` stores `(timestamp, frame)` tuples; notification worker splices the correct pre+post window at send time instead of snapshotting the deque at queue time. Eliminates off-by-one timing between recorded and sent footage.
- **MP4 → GIF → JPEG fallback chain** — notification worker tries MP4 first, GIF on encode failure, JPEG snapshot as last resort. Prevents silent send failures for low-resource hosts.
- **Profile hysteresis** — camera profile (DAY / DUSK / NIGHT) switches only after 90 s of stable lux. Eliminates NIGHT ↔ DUSK oscillation around the threshold in mixed lighting.
- **Media retention** — clips older than `MEDIA_RETENTION_DAYS` (default 2) are deleted daily by the notification worker. Previously no automatic cleanup was performed.
- **`PERIODIC_YOLO_INTERVAL` default 10 s → 300 s** (5 min) — idle YOLO checks in camera-only mode reduced to lower CPU usage on PC; configurable live via MQTT.
- **Docker resource limits** — `cpus: 1.0`, `mem_limit: 1g`, `memswap: 1.5g`, `pids: 64`. Idle consumption ~200 MiB; peak (YOLO + ffmpeg + full clip buffer) ~635 MB.
- **Video quality** — local MP4 at 960 × 720 (CRF 28), Telegram preview at 640 × 480. Balances storage and bandwidth.

### Notes

- Face recognition is **disabled by default** (`FACE_RECOGNITION_ENABLED=false`). 81 face encodings for one user exist in `known_faces.pkl` (not committed). Re-enable: set `FACE_RECOGNITION_ENABLED=true` in `config.env` and rebuild the Docker image.
- After every code change: `docker compose build && docker compose up -d` — source is baked into the image, not bind-mounted.

---

## [3.12.15] - 2026-05-05

### Changed

- **`INCLUDE_TELEGRAM` disabled in A12 mode** (`config.h`) — when running with the A12 companion, Telegram is handled entirely by A12 (which adds face recognition context and AV clips). Disabling it on the firmware side removes `WiFiClientSecure` / SSL overhead, freeing **~45 KB max_alloc_heap** (47 KB → 90 KB). Standalone deployment re-enables it by commenting back `INCLUDE_TELEGRAM`.
- **Audio decoupled from `LITE_MODE_NO_RUNTIME_TASKS`** (`main.cpp`, `camera_server.cpp`) — audio I2S init and `audio_httpd:82` now follow `#ifdef INCLUDE_AUDIO` independently. Previously audio was bundled with RTSP under the LITE_MODE guard; A12 requires audio for AV clip recording but not RTSP.
- **`LITE_MODE_NO_RUNTIME_TASKS` retained** — RTSP server (~16 KB), recording task (~6 KB), and timelapse task (~4 KB) remain disabled. RTSP is not used by the A12 stream pipeline (`/frame` + `/detection-stream` via HTTP). LITE_MODE off was tested overnight and failed: `min_free_heap` dropped to 13 508 bytes, triggering a crash loop.
- **Telegram stub added to `camera_capture.cpp`** — `#ifndef INCLUDE_TELEGRAM` inline stubs for `sendTelegramPhoto`, `sendTelegramNotification`, `sendTelegramDocument` fix linker errors when `INCLUDE_TELEGRAM` is undefined.
- **Version bump** — `3.12.15 (audio decoupled from LITE_MODE)`.

### Build profile

- RAM: 34.0 % (111 KB / 327 KB), Flash: **22.4 %** (1.41 MB / 6.29 MB, −225 KB from removing SSL)
- max_alloc_heap at boot: **90 KB** (no Telegram) vs 47 KB (with Telegram)

---

## [3.12.14] - 2026-05-04

### Changed

- **WDT 180 s → 60 s + `trigger_panic = true`** (`main.cpp`) — main loop resets WDT every 30 s, giving a 30 s safety margin. Previously 180 s / `trigger_panic = false` was a warning-only watchdog that never actually recovered a hang; now it forces a clean restart.
- **SD consecutive-failure bailout** (`camera_server.cpp`) — after 3 consecutive `SD.open()` failures `sd_disabled_this_session = true` skips all further recording attempts until reboot, preventing infinite-retry log spam. Sends Telegram notification on disable. Write failures mid-recording also notify.
- **HTTP server recv/send timeout 5 s → 2 s** (`camera_server.cpp`) — `http_config.recv_wait_timeout` and `send_wait_timeout` reduced for the port-80 API server. Stalled connections are released 2.5× faster; stream servers (81, 82) retain default timeouts.

### Build profile

- RAM: 34.3 % (112 KB / 327 KB), Flash: 25.3 % (1.59 MB / 6.29 MB)

---

## [3.12.8] - 2026-05-04

### Fixed

- **Telegram alert spam on restart cycles** (`main.cpp`) — `static uint32_t lastLowMemAlert` resets to 0 on every boot, so a device with recurring restarts sent one low-memory alert per boot every hour. Alert is now skipped for the first 5 minutes after boot (`pastGrace` guard) and only fires if free heap has actually recovered since the last alert.

---

## [3.12.7] - 2026-05-03

### Fixed

- **SCCB I2C bus conflict** (`main.cpp`) — `Wire.begin(SDA, SCL)` was called in `initIRControl()` *after* `esp_camera_init()` had already installed its own SCCB driver on ESP-IDF I2C port 0. Re-initialising Wire reinstalled the driver, leaving the bus in Wire's state. All subsequent `set_vflip / set_hmirror / set_brightness / set_contrast` SCCB writes failed silently while `s->status.*` was already updated — so `/status` reported the new value even though the hardware ignored it. Fix: `Wire.begin()` is now called in `setup()` **before** the `initCamera()` retry loop; the camera config uses `pin_sccb_sda = -1` and `sccb_i2c_port = 0` so `esp_camera_init()` calls `SCCB_Use_Port(0)` instead of `SCCB_Init()`, sharing Wire's already-installed driver. Runtime sensor changes now apply correctly.

### Added

- **Telegram credentials via web UI** (`camera_server.cpp`, `main.cpp`) — bot token and chat ID can be saved from the Settings → Telegram notifications section without recompiling. Values are stored in NVS and survive OTA updates.
- **CZ/EN language toggle** (`camera_server.cpp`) — dashboard (`/`) and settings (`/settings-page`) now include a language toggle button (top-right corner). Preference is stored in browser `localStorage`; default is Czech. All UI strings are fully translated in both languages.

### Build profile (unchanged)

- RAM 32.3 % (105 KB / 320 KB), Flash 25.0 % (1.57 MB / 6.29 MB)
- Free heap at boot ~99 KB, PSRAM ~4 MB free
- arduino-esp32 **3.0.0 still pinned**

---

## [3.12.6] - 2026-04-26

### Fixed — Concurrency audit

- **MQTT mutex** (`mqtt_handler.cpp`) — `PubSubClient` is not thread-safe; previously `mqttPublishMotion/Person/Status/Audio/StateOnline` could be called from `motionTask` (Core 0) and `loop()` (Core 1) concurrently, racing on the underlying `WiFiClient`. Added `mqtt_mutex` with 200 ms timeout and skip-on-contention so callers never block the camera path.
- **Recording mutex** (`camera_server.cpp`) — `recordingTask` and HTTP `/record-stop` both touched `aviWriter`, `recordFile`, and the audio I2S handle without coordination. All AVI writes, the auto-stop branch (45 MB / 120 s), and the public `stopSDRecording()` now run inside `recordingMutex`. Stop path simplified to a single 2 s critical section.
- **Audio I2S serialization** (`audio_handler.cpp/.h`) — three readers (HTTP `/stream.wav`, `recordingTask`, `getAudioLevel()`) hit the same `i2s_chan_handle_t` with no lock. Added `i2s_rx_mutex` and `audioReadLocked()` wrapper; `recordingTask` switched from raw `i2s_channel_read` to the wrapper.
- **Audio stream buffer leak** (`audio_handler.cpp`) — `audioStreamHandler` returned without `free()` on WAV-header send failure. Added matching `free(local_stream_buf)`.
- **`getAudioLevel()` race** (`audio_handler.cpp`) — global `audio_buffer[4096]` shared between concurrent `/audio-status` callers replaced with stack-local `int16_t buf[1024]`; ~2 KB stack, sufficient for RMS.
- **Person detection ring-buffer hold** (`camera_capture.cpp`) — slow FOMO inference (~3.5 s) used to keep the source slot's `ref_count > 0` for the entire window, starving `captureTask` and stalling motion. Frame is now copied into a dedicated PSRAM `pdFrameCopy` buffer and the slot released *before* inference runs.
- **Atomic pending sensor action** (`camera_capture.cpp`) — `applyPendingSensorSettings()` swapped the read+clear sequence for `__atomic_exchange_n` so concurrent settings POSTs cannot lose an action between the load and the store.
- **Per-track Telegram dedup** (`camera_capture.cpp`) — replaced the time-only person cooldown with `objectTracker.getNextUnnotified()` + `markNotified()`. The cooldown remains as a flood guard, but the same person no longer re-alerts every minute while in view.
- **Time-lapse SD path** (`timelapse.cpp/.h`) — `/sdcard/YYYYMMDD/` prefix replaced with `/YYYYMMDD/` (Arduino `SD.h` mounts at root). Removed redundant `SD.begin()` inside the loop; cheap `SD.cardSize() == 0` health check used instead.

### Changed

- **Firmware version single source of truth** (`platformio.ini`, `main.cpp`) — `FIRMWARE_VERSION` now defined as a build flag in `platformio.ini`. `main.cpp` falls back to `"unknown"` if the flag is missing. Stops the version string from drifting between source and tag.
- **Person detection caption** (`camera_capture.cpp`) — Telegram caption rewritten to spell out the ByteTrack subject ID:

  ```
  Person detected
  Confidence: 92%
  Subject ID: #12 (new tracked person — not re-alerted while in view)
  ```

  Previously read `Person detected! (track #12, confidence: 92%)` which was easy to misread as an alert count.

### Cleanup

- **Stale duplicate headers removed** — root-level `include/config.h`, `include/board_config.h`, `include/audio_handler.h` deleted; the firmware tree's own copies under `firmware/` are the only definitions now. Prevents schema drift between the two locations.

### Build profile (unchanged)

- RAM 32.3 % (105 KB / 320 KB), Flash 25.0 % (1.57 MB / 6.29 MB)
- Free heap at boot ~99 KB, PSRAM ~5 MB free
- arduino-esp32 **3.0.0 still pinned**

---

## [3.12.5] - 2026-04-18

### Added — English UI (continued)

- **Settings page fully translated** — `SETTINGS_HTML_GZ` blob in `camera_server.cpp` rebuilt with English labels (Basic / Image / Auto controls / Telegram notifications / Person detection / SD recording / MQTT). `<html lang="cs">` → `lang="en">`. Blob shrunk 5023 → 4963 bytes.
- **Captive-portal WiFi setup translated** — `CAPTIVE_PORTAL_HTML` form placeholders and status messages all English.

## [3.12.4] - 2026-04-18

### Changed — User-facing strings

- **Dashboard (INDEX_HTML_GZ) translated to English** — title, section headings, toggle text, and JS status strings. Re-gzipped 2943 → 2919 bytes.
- **Telegram bot rewritten in English** — commands renamed (`/foto` → `/photo`, `/detekce` → `/detect`, `/osoba` → `/person`, `/hlidej` → `/watch`, `/ticho` → `/silent`, `/hodiny` → `/hours`, `/prah` → `/threshold`, `/nahraj` → `/record`). All response captions, help text, and boot / low-heap / WiFi-signal alerts translated.
- **Motion and person-detection captions** — `Detekovany pohyb!` → `Motion detected!`, `Osoba detekovana!` → `Person detected!`, AVI document caption translated.

## [3.12.3] - 2026-04-18

### Fixed — Ring buffer and tracker

- **Ring-buffer publish ordering** (`camera_capture.cpp`) — release `ref_count` before publishing `current_frame_index` (both atomic SEQ_CST). Readers can never observe a new index that still has the writer sentinel.
- **`acquireFrameReader()` bounded spin** (`camera_capture.h`) — 16-attempt retry with `taskYIELD()` replaces the unbounded CAS loop; prevents CPU burn on reader contention and yields to lower-priority tasks between retries.
- **Tracker `notified` flag reset on delete** (`tracker.cpp`) — slots now explicitly clear `notified=false` when a track is deleted, so recycled slots can't inherit the previous occupant's state via any code path.
- **FOMO temporal counter reset on decode failure** (`person_detection.cpp`) — `consecutive_detections = 0` on `prepareInput()` failure; a recovered frame can no longer pass the temporal filter on a single hit and fire a false positive inherited from pre-corruption detections.

### Security

- **`LAB_MODE` default off** (`config.h`) — overridable at build time with `-DLAB_MODE=1` for bench testing.
- **`RASPBERRY_PI_IP` compile define** (`camera_server.cpp`) — replaced hardcoded LAN IP with `UDP_LOG_IP` default `127.0.0.1`, override via build flag.
- **Telegram queue capacity 5 → 16** (`main.cpp`) — accommodates burst motion events without silent drops; drop counter telemetry added.
- **TLS trade-off documented** — comment above `client.setInsecure()` spells out the MITM risk and CA-bundle alternative.

### Cleanup

- **Motion grid bounds clamp** (`motion_detection.cpp`) — `bw` / `bh` clamped to `MOTION_GRID_W` / `MOTION_GRID_H`.
- **`ir_handler.cpp`** — fixed `\\n` copy-paste typos in `Serial.printf`.
- **`CAPTURE_SENSOR_POLL_FRAMES` define** replaces magic `% 150` literal.
- **Time-lapse SD-full guard** — skip capture when SD ≥ 98 % full, rate-limited warning.
- **Main loop** — removed redundant `updateIRAutoMode()` / `updateCameraProfile()` calls; `captureTask` already runs these every ~5 s, `loop()` was starved anyway.

---

## [3.11.0] - 2026-04-10

### Added — Detection Improvements

- **Temporal filter for person detection** (`person_detection.cpp`) — requires 2+ consecutive detected frames before confirming a person, eliminating ~90% of FOMO false positives. Adds `consecutive_detections` counter and `PD_TEMPORAL_FRAMES` constant.
- **ByteTrack-style object tracker** (`tracker.h/cpp`, NEW) — lightweight Kalman tracker with constant-velocity prediction and greedy nearest-neighbor matching. Maintains persistent track IDs across frames so the same person doesn't trigger duplicate notifications. ~1 KB SRAM, ~2-5 ms per frame.
- **Histogram normalization clamp** (`person_detection.cpp`) — `normalizeContrast()` skips frames with intensity range < 20, preventing IR sensor noise from being amplified into false detections at true night.
- **Night motion mode rework** (`motion_detection.cpp`) — replaces blanket suppression below 10 lux with stricter requirements: 2.5× pixel threshold, 2.5× trigger percentage, and 2+ neighbor clustering. Now detects actual night motion while filtering sensor noise.
- **Sudden brightness change reset** (`motion_detection.cpp`) — when average brightness jumps by more than 80/255 between consecutive frames (e.g. lights on/off, sunset, headlights), the EMA background model is instantly reset to prevent false motion during the transition.
- **LTR-308 sample rate 5× faster** (`ir_handler.cpp`) — measurement rate changed from 500 ms to 100 ms (register `0x21` instead of `0x03`). Faster reaction to sunset, headlights, and room light changes. Lux conversion factor recalculated for new integration time (`0.0333` instead of `0.00833`), mask updated to 17-bit (was 20-bit).
- **OV3660 advanced ISP register tuning** (`main.cpp:initCamera`) — init-time SCCB writes for features not exposed in `sensor_t` API:
  - `0x5000 = 0xA7` — confirm BPC/WPC/GMA/LENC enabled
  - `0x5001 = 0xA3` — enable SDE (Special Digital Effects)
  - `0x5025 = 0x03` — auto BPC/WPC adaptation
  - `0x5580 = 0x40` — enable 2D noise reduction
  - `0x5583 = 0x10`, `0x5584 = 0x10` — Y/UV denoise thresholds
- **Motion detection 4× detail upgrade** (`motion_detection.h/cpp`):
  - `SCALE_FACTOR` changed from 8 to 4 (UXGA: 200×150 → 400×300 working resolution)
  - `MOTION_GRID_W/H` increased from 64×48 to 128×96 (max block grid)
  - PSRAM allocation increased to ~576 KB total (gray_alloc + rgb565_alloc)
  - SRAM increase: ~18 KB for larger static block_motion/block_mask arrays
  - 4× more detail for detecting smaller / more distant objects

### Added — Architecture & Operations

- **Compile-time feature toggles** (`config.h`) — 6 new `#define INCLUDE_*` flags: `INCLUDE_TELEGRAM`, `INCLUDE_MQTT`, `INCLUDE_AUDIO`, `INCLUDE_PERSON_DETECT`, `INCLUDE_SD_RECORDING`, `INCLUDE_TIMELAPSE`. Disable any feature at compile time to save flash + RAM. Stub functions provided for disabled Telegram so the rest of the code compiles unchanged.
- **Live log system** (`ws_log.h/cpp`, NEW):
  - Ring buffer of last 100 log lines (200 chars each, ~20 KB)
  - `wsLog()` thread-safe printf-style API (also writes to Serial)
  - `/log` endpoint — plain text response of full buffer
  - `/log-viewer` endpoint — HTML page with 2 s polling, color theme, download button
- **Time-lapse mode** (`timelapse.h/cpp`, NEW):
  - Periodic JPEG snapshots from ring buffer to SD card
  - Configurable interval (5-3600 s) via `timelapse_interval_sec`
  - Per-day folder organization: `/sdcard/YYYYMMDD/tl_HHMMSS.jpg`
  - Runs as low-priority FreeRTOS task on Core 0
- **Per-day SD folders** (`getPerDayDir()` in `timelapse.cpp`) — automatic `/sdcard/YYYYMMDD/` directory creation, used by both AVI recording and time-lapse
- **Web dashboard overhaul** (`camera_server.cpp` INDEX_HTML_GZ):
  - 8 info cards: IP, Uptime, RAM (color-coded), PSRAM, WiFi RSSI (color-coded), Lux, Profile, FW
  - 4 detection toggles: motion photo, person AI, recording, IR LED
  - 8 tool buttons: Snapshot, Settings, Live Log, SD files, Status JSON, Health, Motion debug, Telemetry
  - Real-time status updates every 3 s with offline detection
  - Dark theme matching `/log-viewer`
  - HTML size: 11.6 KB raw → 2.9 KB gzipped (PROGMEM)
- **`FRAME_BUFFER_SLOT_SIZE` constant** (`camera_capture.h`) — replaces 7 hardcoded `256 * 1024` literals across multiple files

### Added — A12 Python System v2 (`a12_system/`)

- **Complete rewrite** of A12_System (Python surveillance) into 15 modules, 2629 lines (from 9 modules / 2900 lines in v1)
- **Module split:**
  - `utils.py` → `config.py` + `runtime_config.py` + `logging_setup.py`
  - `notifications.py` → `notifier.py` + `mqtt_client.py`
  - `a12.py` → `__main__.py` + `pipeline.py` + `status_monitor.py`
- **paho-mqtt v2 migration** — `Client(CallbackAPIVersion.VERSION2)`, new callback signatures
- **Thread safety fixes** — motion counter protected by `threading.Lock`, `RLock` in `stats.py` (was deadlock-prone)
- **Persistent SQLite connection** (`database.py`) — replaces open/close per operation, adds 3 indexes
- **Removed YOLOv4 Darknet code** (`detection.py`) — only ONNX YOLOv5/v8/v11 supported
- **`config.env.example`** template + `test_config.py` smoke tests (6 tests passing)
- **`telegramMultipartUpload()` consolidation** — replaces 3 duplicate Telegram send functions

### Refactored — Firmware

- **Consolidated Telegram functions** (`main.cpp`) — `sendTelegramPhotoSync()` + `sendTelegramDocumentSync()` merged into one generic `telegramMultipartUpload()` helper. ~95 lines removed.
- **Refactored `startCameraServer()`** (`camera_server.cpp`) — added `registerGetEndpoint()`, `registerPostEndpoint()`, `registerCrudEndpoint()` helper functions. Endpoint registration block reduced from ~120 lines to ~40 lines.
- **Removed dead code** — commented-out RTSP task code, unused YOLOv4 Darknet path

### Documentation

- **`MIGRATION_ESP_DL.md`** (NEW) — detailed step-by-step plan for migrating from Edge Impulse FOMO to Espressif's ESP-DL YOLOv11n pedestrian detection (Tier 2 future work, ~2-3 day effort, includes rollback plan)
- **README.md complete rewrite** — production-grade documentation following the project's standard format (In 3 Points, tables over bullets, ASCII diagrams, troubleshooting collapsibles, comparison table, FAQ, real-world deployment metrics)
- **Cleaned up old documentation** — removed `AI_SESSION_LOG.md`, `CLEANUP_LOG.md`, `TASK_A_stream_refactor.md`, `TASK_B_rtsp_optimization.md`, and other stale Czech-language docs

### Stats

- **Build:** SUCCESS — RAM 32.3% (105 KB / 320 KB), Flash 25.2% (1.59 MB / 6.29 MB)
- **PSRAM runtime:** ~1.7 MB / 8 MB (ring buffer 768 KB + motion 576 KB + FOMO 384 KB)
- **Inference time:** Motion ~10 ms, FOMO ~150 ms, Tracker ~3 ms

---

## [3.10.5] - 2026-03-15

### Fixed

- **Person detection re-check photo spam** — duplicate notifications for the same person across consecutive frames (mitigated in v3.11 by ByteTrack tracker + temporal filter)

---

## [3.10.4] - 2026-02-25

### Added

- **Serial telemetry logger** (`tools/serial_telemetry.py`) — captures ESP32 serial output into a SQLite database with 37 regex parsing patterns and 9 normalized tables. Runs in background as systemd autostart.
- **Heap line includes RSSI + uptime** (`main.cpp`) — for telemetry correlation

---

## [3.10.3] - 2026-02-22

### Changed

- **LTR-308 lux reading** moved to `captureTask` (after `fb_return()`) to fix SCCB bus contention with camera driver
- **DAY profile threshold** changed to 100 lux

---

## [3.10.2] - 2026-02-20

### Fixed

- **LTR-308 lux stuck at boot value** — added `readAmbientLightSCCBSafe()` called from `captureTask` every 150 frames (was reading from separate task and getting `0xFF`)
- **Config migration** for new framesize defaults
- **Framesize auto-reboot** when changing via HTTP

---

## [3.10.1] - 2026-02-18

### Added

- **AI presence re-check + cooldown fix** — periodic FOMO inference even without motion to catch stationary people

---

## [3.10.0] - 2026-02-15

### Added

- **MQTT motion + brightness sensors** for Home Assistant
- **Config validation** with constrain() bounds
- **Motion detection tuning** (block-based at VGA, 5% threshold, 2-frame confirm)

### Changed

- **HTML dropdown framesize values fixed** — were swapped in v3.9.x (UXGA labeled as XGA, etc.)

---

## [3.9.x] - 2026-01

### Camera tuning

- DUSK profile added (3-level auto-profile: DAY/DUSK/NIGHT)
- OV3660 brightness tuned: avg 81/255 at 7.6 lux indoor (was 59 baseline)
- Zone-weighted AEC metering
- AGC gain ceiling 128× at night
- ESP-NN disabled (was causing heap corruption)

---

## [3.8.x] - 2025-12

### Added

- **AVI recording** (RIFF/AVI 1.0 with MJPEG video + PCM16 audio interleaved)
- **Granular notifications** — separate `motion_telegram_photo`, `motion_telegram_video`, `sd_auto_record` flags
- **Ring buffer copy-and-release pattern** for motion + recording tasks (prevents starvation)

---

## [3.7.0] - 2025-12

### Added

- **Edge Impulse FOMO person detection** (64×64 grayscale, int8, 140 KB tensor arena)
- **Person detection task** (Core 0, prio 3)
- **Cascade flow:** motion → AI → photo (replaces direct motion → photo)
- **ROI mask** — per-block on/off via `/roi-mask` GET/POST

---

## [3.6.0] - 2025-12

### Added

- **NVS credential storage** — WiFi, MQTT, Telegram, OTA, AP passwords moved from source code to encrypted NVS via `/credentials` endpoint
- **HTTP basic auth** on mutable endpoints (bypassed when `LAB_MODE true`)

---

## [3.5.0 — 3.0.0] - 2025-11

### Added

- **Lock-free ring buffer** with CAS protocol (3 × 256 KB PSRAM slots)
- **RTSP server** on port 554 (MJPEG 1)
- **OTA updates** with auto-rollback
- **Sabotage detection** watchdog
- **Day/Night auto-profiles** based on LTR-308 lux
- **AP mode fallback** with captive portal
- **Multi-server HTTP architecture** (port 80 API + port 81 streams + port 82 audio)
- **PDM audio streaming** via I2S MEMS mic

---

## [2.x] - 2025-10

### Foundation

- Camera driver (esp32-camera + OV3660)
- MJPEG streaming
- Basic block-based motion detection
- WiFi connection management
- HTTP server skeleton
