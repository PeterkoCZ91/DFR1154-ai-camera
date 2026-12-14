# A12 System v2 Docker

This A12 companion is paired with the Tapo monitor repo at [tapo-monitoring](https://github.com/PeterkoCZ91/tapo-monitoring). That repo owns the Pi-side daemon, shared scorer, and public-release scan notes; this directory owns the ESP32 firmware-side A12 integration and Docker runtime.

Run from the `a12_system` directory:

```bash
cd a12_system
docker compose -p a12_system_v2 build
docker compose -p a12_system_v2 up -d
```

The compose stack uses `network_mode: host` so A12 can reach the ESP32 camera, MQTT broker, and Home Assistant on the LAN without Docker port mapping.

## Friendly Runtime Wrapper

For day-to-day local operation, prefer the small wrapper in `tools/a12`:

```bash
cd a12_system
./tools/a12 doctor
./tools/a12 build
./tools/a12 up
./tools/a12 logs 80
```

It checks Docker, config, model, camera `/health`, stream port 81, MQTT, Telegram config, container state, and obvious runtime artifacts before you debug lower-level Docker commands.

## Runtime Data

The compose file reads `A12_DATA_DIR` from `a12_system/.env` and mounts that host directory into the container as `/data`. Create the data directory and set the variable before first run:

```bash
mkdir -p /opt/a12-data
echo "A12_DATA_DIR=/opt/a12-data" > a12_system/.env
```

Copy the example config and edit it:

```bash
cp a12_system/config.env.example /opt/a12-data/config.env
```

The runtime directory stores secrets, logs, databases, screenshots, and model files outside the git repo:

- `config.env`
- `config.json`
- `known_faces_sface.pkl` and the two ONNX model files when face recognition is enabled
- `events.db`, `events.db-wal`, `events.db-shm`
- `a12.log`, `events.log`
- `stats.json`
- `screenshots/`
- `yolo11n.onnx`

The model is mounted into the container as `/data/yolo11n.onnx`; runtime config should use `YOLO_WEIGHTS=/data/yolo11n.onnx`.

Do not commit runtime secrets, logs, databases, screenshots, model weights, or face encodings.


## Guard Mode Speaker (optional)

`/st` in the Telegram chat turns guard mode on or off. While it is on, an unknown person plays
a WAV on a network speaker (the DFR1154 board, `POST /speaker-play`). Put the WAV inside the
data directory (it is mounted at `/data` in the container) and set in `config.env`:

```
GUARD_SPEAKER_URL=http://speaker.example
GUARD_SPEAKER_USER=...
GUARD_SPEAKER_PASSWORD=...
GUARD_WAV_PATH=/data/prvni_kontakt.wav
GUARD_VOLUME=80
GUARD_COOLDOWN_SECONDS=300
```

The WAV must be PCM, mono, 16 bit, 16 kHz (`ffmpeg -i in.mp3 -ar 16000 -ac 1 -c:a pcm_s16le out.wav`).
Without a speaker, guard mode still sends the Telegram message. Recreate the container after
editing `config.env` (restart does not reload `env_file`).

## Multiple Camera Instances

The recommended first step for a second ESP32/DFR1154 camera is to run the same A12 image twice with separate runtime directories. Do not copy the Python scripts.

Example layout:

```bash
mkdir -p /opt/a12-gate /opt/a12-yard
cp a12_system/config.env.example /opt/a12-gate/config.env
cp a12_system/config.env.example /opt/a12-yard/config.env
```

Set unique values in each `config.env`:

```bash
# /opt/a12-gate/config.env
CAMERA_ID=gate
CAMERA_NAME="Gate Camera"
CAMERA_LABEL="Gate"
ESP32_IP=192.0.2.101
MQTT_BASE_TOPIC=esp32_camera_gate
ESP32_MQTT_DEVICE=ESP32-Camera-Gate

# /opt/a12-yard/config.env
CAMERA_ID=yard
CAMERA_NAME="Yard Camera"
CAMERA_LABEL="Yard"
ESP32_IP=192.0.2.102
MQTT_BASE_TOPIC=esp32_camera_yard
ESP32_MQTT_DEVICE=ESP32-Camera-Yard
```

Run each instance with its own compose project name, container name, and `A12_DATA_DIR`:

```bash
cd a12_system
A12_DATA_DIR=/opt/a12-gate A12_CONTAINER=a12-gate docker compose -p a12_gate up -d
A12_DATA_DIR=/opt/a12-yard A12_CONTAINER=a12-yard docker compose -p a12_yard up -d
```

Each instance gets its own config, database, logs, screenshots, stats, MQTT base topic, Telegram camera label, and Home Assistant discovery unique IDs.

## Commands

```bash
cd a12_system
docker compose -p a12_system_v2 ps
docker compose -p a12_system_v2 logs -f a12
docker compose -p a12_system_v2 restart a12
# After editing config.env (or anything in env_file) use this instead of `restart`:
docker compose -p a12_system_v2 up -d --force-recreate a12
docker compose -p a12_system_v2 down
```

Container log shortcut:

```bash
docker logs -f a12-system-v2
```

Application log (adjust path to your `A12_DATA_DIR`):

```bash
tail -f /opt/a12-data/a12.log
```

Recent database events:

```bash
sqlite3 -header -column /opt/a12-data/events.db \
  "SELECT id, datetime, type, label, value, media_path FROM events ORDER BY id DESC LIMIT 30;"
```

## Resource Limits

The service is capped in `docker-compose.yml`:

- CPU: `1.0`
- RAM: `1g`
- swap: `1g`
- process limit: `64`
- native math/OpenCV threads: `1`

Typical idle usage is around 170–200 MB; peak during YOLO + MP4 encoding is around 250–300 MB. The 1 GB limit gives comfortable headroom. If detection becomes too slow, raise `cpus`, `mem_limit`, and `A12_CV_THREADS` together and recreate the container.

## Switching From Manual Run

If A12 is already running manually, stop it before starting Docker:

```bash
pgrep -af 'A12_System_v2|python3 -m A12|python -m A12|a12.py'
kill -TERM <pid>
docker compose -p a12_system_v2 up -d
```
