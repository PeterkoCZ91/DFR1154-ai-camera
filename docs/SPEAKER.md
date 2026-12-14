# Playing sound through the camera's speaker

The DFR1154 has an on-board MAX98357 I2S amplifier. When the firmware is built
with `INCLUDE_SPEAKER` (the default in `config.h`), the camera plays a WAV file
or a beep over plain HTTP. **Nothing else is needed**: no A12, no Telegram, no
Home Assistant. Anything that can send an HTTP POST can use it: a shell script,
cron, Home Assistant, Node-RED, a doorbell button.

This is one-way playback only. The camera has no speaker output buffer for
streaming and does not record or store the clip.

## Endpoints

All three need HTTP Basic auth (the camera's web login; the default is
`admin` / `admin`, **change it**).

| Endpoint | Method | What it does |
|---|---|---|
| `/speaker-play?volume=0-100` | POST | The request body is a WAV file. Volume defaults to 80. |
| `/speaker-beep?freq=100-6000&ms=20-3000&volume=0-100` | POST | A sine beep with a 10 ms fade in and out. |
| `/speaker-status` | GET | `ready`, `playing`, `played`, `rejected`, `last_error`, `stack_min_free`. |

Replies of `/speaker-play`: `202` accepted (playback runs in the background),
`400` not a usable WAV, `409` a clip is already playing, `413` too long,
`503` out of memory or speaker disabled. The call returns at once; poll
`/speaker-status` and wait for `playing: false` if you want to chain clips.

## WAV format

The firmware accepts exactly: **PCM, mono, 16 bit, 16 000 Hz**, at most
**15 seconds** (`SPEAKER_MAX_SECONDS`). Anything else is rejected with `400`
(`rejected` in `/speaker-status` counts it). Convert any audio file with ffmpeg:

```bash
ffmpeg -i input.mp3 -ar 16000 -ac 1 -c:a pcm_s16le output.wav
```

Trim it to 15 s if needed by adding `-t 15`. A clip of that length is about
480 kB and is held in RAM while it plays, so do not send clips back to back
without waiting for `playing: false`.

## Examples

Play a clip at volume 70 and a short beep:

```bash
curl -u admin:admin -X POST --data-binary @door.wav \
  "http://<camera-ip>/speaker-play?volume=70"

curl -u admin:admin -X POST "http://<camera-ip>/speaker-beep?freq=880&ms=300&volume=60"

curl -u admin:admin http://<camera-ip>/speaker-status
```

Wait until it is done, then play the next one:

```bash
until curl -s -u admin:admin http://<camera-ip>/speaker-status | grep -q '"playing":false'; do sleep 0.5; done
```

Python:

```python
import requests

with open("door.wav", "rb") as f:
    r = requests.post("http://<camera-ip>/speaker-play", params={"volume": 70},
                      data=f, auth=("admin", "admin"), timeout=10)
print(r.status_code)   # 202
```

Home Assistant (a `shell_command`, because the body is binary):

```yaml
shell_command:
  camera_door_announce: >-
    curl -s -u admin:admin -X POST --data-binary @/config/sounds/door.wav
    "http://<camera-ip>/speaker-play?volume=70"
```

## Speaking a text (text-to-speech)

The camera does not synthesise speech. Make the WAV on another machine, once or
on demand, and send it. Two offline options (examples, pick any engine you
like; the voice and language are yours to choose):

```bash
# espeak-ng: tiny, robotic, many languages
espeak-ng -v en -w /tmp/say.wav "Please use the side entrance"
ffmpeg -y -i /tmp/say.wav -ar 16000 -ac 1 -c:a pcm_s16le say16k.wav

# Piper: much more natural, needs a downloaded voice model
echo "Please use the side entrance" | piper --model en_US-lessac-medium.onnx --output_file say.wav
ffmpeg -y -i say.wav -ar 16000 -ac 1 -c:a pcm_s16le say16k.wav

curl -u admin:admin -X POST --data-binary @say16k.wav "http://<camera-ip>/speaker-play?volume=80"
```

For a fixed set of messages (a greeting, "you are being recorded", a doorbell
chime) render the WAVs once and keep them next to the script that plays them.
A cloud TTS service works the same way: download the audio, convert it with
ffmpeg, POST it.

## Volume and the speaker

`volume` is 0 to 100 and scales the samples before the amplifier, so a quiet
recording stays quiet. If the speaker is silent while `/speaker-status` reports
success, the I2S pins are wrong for your board: the DFR1154 uses BCLK 45,
LRC 46, DIN 42 (see [`DFROBOT_HARDWARE_GUIDE.md`](DFROBOT_HARDWARE_GUIDE.md)).
Swapped BCLK and LRC give silence with a clean status.

## Security

`/speaker-play` and `/speaker-beep` have no CSRF token. A web page opened in a
browser that is logged in to the camera could make it play a sound. Keep the
camera on a trusted network, change the default password and do not expose the
camera to the internet.

## Using it from A12

A12's guard mode (`/st` in the allowed Telegram chat) is one consumer of these
endpoints: it plays a WAV when an unknown person is in front of the camera.
It is optional and needs your own Telegram bot; see
[`A12_COMPANION.md`](A12_COMPANION.md#guard-mode-st). The endpoints above work
without it.
