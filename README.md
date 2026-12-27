# Y2 Library Sync

[![GitHub release](https://img.shields.io/github/v/release/funkmaster-dan/y2-reborn-sync?label=release&color=2e67d3)](https://github.com/funkmaster-dan/y2-reborn-sync/releases)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab?logo=python&logoColor=white)](https://www.python.org/)
[![Docker ready](https://img.shields.io/badge/docker-ready-2496ed?logo=docker&logoColor=white)](Dockerfile)

**Mirror your music library onto a Y2Reborn player over Wi-Fi Share — with optional pre-emptive transcoding.**

Y2 Library Sync is a small self-hosted web app for keeping a Y2Reborn player's music in sync with a master library. Put the player into **Wi-Fi Share** mode, enter its address and six-digit code in the browser, and the app mirrors your library onto the player. Enable transcoding and it first builds a second library with high-bitrate tracks converted to a smaller format, other audio symlinked, and non-audio files copied — saving space and bandwidth on the player without touching your originals.

![Y2 Library Sync dashboard](docs/screenshots/dashboard.png)

## ✨ What it does

- **One-way mirror sync** — adds new files, updates changed files, and removes files on the player that are no longer in the library. Files outside the configured destination folder are never touched.
- **Uses the player's built-in Wi-Fi Share** — no USB cable, no custom firmware, no companion app on the player. The six-digit share code is used for the session and never stored or logged.
- **Optional pre-emptive transcodes** — choose a bitrate threshold, output format (Opus, MP3, Ogg Vorbis, M4A/AAC, AAC) and quality. Bitrate is measured from the audio stream with a **5% headroom** above the threshold, so nominal 320 kbps files stay untouched at a 320 setting. Files above the cutoff are transcoded into a second library; remaining audio files become relative symlinks to the master library, and non-audio files (cover art, lyrics, playlists) are copied instead of symlinked. Transcodes run in parallel with up to 4 workers by default (configurable 1–16 in Settings).
- **Live watcher + manual scan** — the second library updates automatically when the master library changes, or on demand with **Scan & transcode now**.
- **Resumable scans** — progress is checkpointed to `/data/manifest.json` about every 20 seconds and after planning. Restarting the container resumes the scan/transcode instead of starting over.
- **Web UI with live progress and activity log** — see scan counts, upload progress, the current file, and a readable history of syncs and warnings.
- **Single small container** — Python standard library plus `ffmpeg`; state, config and manifests live in one `/data` volume.

## 📸 Screenshots

| Sync dashboard | Settings and activity |
| --- | --- |
| ![Sync dashboard](docs/screenshots/dashboard.png) | ![Settings and activity log](docs/screenshots/settings-activity.png) |

*Screenshots show the UI running against a small demo library and a mock Wi-Fi Share server.*

## ⚙️ How it works

```mermaid
flowchart LR
    M["Master library (/music)"] -->|bitrate above threshold| T["ffmpeg transcode"]
    M -->|other audio| S["relative symlink"]
    M -->|non-audio files| C["copied"]
    T --> L["Second library (/transcoded)"]
    S --> L
    C --> L
    L -->|one-way mirror| P["Y2Reborn player (Wi-Fi Share)"]
```

- **With transcoding off**, sync mirrors the master library directly.
- **With transcoding on**, sync first brings the second library up to date, then mirrors that:
  - Audio files whose bitrate exceeds the threshold by more than 5% are transcoded with `ffmpeg` to the configured format and quality bitrate (for example, a 320 kbps threshold transcodes above 336 kbps). Bitrate is read from the audio stream's `bit_rate`; if ffprobe doesn't report one (typical for lossless files), the container bitrate or file size/duration is used as a fallback. Up to `transcode_workers` files are transcoded in parallel. Tags are preserved; embedded cover art is dropped (folder artwork such as `cover.jpg` is copied and synced normally).
  - Other audio files — those at or below the effective cutoff, or whose bitrate could not be read — are relative symlinks pointing back to the master file, so they take no extra space.
  - Non-audio files — cover art, lyrics, playlists — are copied into the second library instead of symlinked.
  - If a transcode output name would collide with another library file, the original extension is appended (for example `song.flac.opus`) so two sources never overwrite each other.
  - A failed transcode falls back to linking the original file and counts under **problems**. **Scan & transcode now** retries failed transcodes.
  - The watcher checks the master library every N seconds (default 10) and picks up new, changed and deleted files. Changing transcode settings starts a rebuild on the next watcher tick or manual scan.
- **Checkpoints & resume:** the manifest is written atomically every ~20 seconds during probing/transcoding and immediately after a complete scan plan is built. Completed probe decisions and transcoded outputs survive a container restart, so only the remaining work is done. Leftover hidden ffmpeg temp files from an interrupted run are cleaned up automatically.
- **Sync state** records the last uploaded size and mtime per file, so same-size edits are re-uploaded too. Extra files and folders inside the destination folder on the player are removed; hidden names are skipped.
- **Relative symlinks** stay valid inside Docker (`/music` ↔ `/transcoded`) and also resolve on the host when the master and second library are mounted side-by-side (as in the included `docker-compose.yml`). Non-audio files are copied rather than symlinked.

## 🚀 Installation

### Requirements

- Docker Engine with Compose v2 (or Podman with Compose)
- The Y2Reborn player and the Docker host on the same network, with **Wi-Fi Share** open on the player while syncing
- The container image includes `ffmpeg`/`ffprobe`; nothing else needs to be installed on the host

### Quick start with Docker Compose (recommended)

```sh
git clone https://github.com/funkmaster-dan/y2-reborn-sync.git
cd y2-reborn-sync
mkdir -p music transcoded data
docker compose up -d --build
```

Open <http://localhost:8080>.

The included `docker-compose.yml` uses these relative folders:

| Host folder | Container path | Purpose |
| --- | --- | --- |
| `./music` | `/music` (read-only) | Master music library |
| `./transcoded` | `/transcoded` | Second library: transcoded files, relative audio symlinks and copied non-audio files |
| `./data` | `/data` | `config.json`, `manifest.json`, `sync_state.json` |

### Using existing folders (for example on a NAS or media server)

Edit the volumes in `docker-compose.yml` to point at your real paths:

```yaml
services:
  y2sync:
    build: .
    container_name: y2sync
    restart: unless-stopped
    ports:
      - "8080:8080"
    volumes:
      - /mnt/usenet/media/music:/music:ro
      - /mnt/usenet/media/music-transcode-library:/transcoded
      - /opt/y2sync/data:/data
```

Then run `docker compose up -d --build` in that folder.

> **Running as a host user:** the container runs as root by default. To create files owned by a specific host user, make the writable folders owned by that UID/GID and add `user: "1000:1000"` under the service. For example:
>
> ```sh
> mkdir -p transcoded data
> chown -R 1000:1000 transcoded data
> ```

### Docker run (without Compose)

```sh
docker build -t y2-reborn-sync:local .

docker run -d \
  --name y2-reborn-sync \
  --restart unless-stopped \
  -p 8080:8080 \
  -v /path/to/music:/music:ro \
  -v /path/to/music-transcode-library:/transcoded \
  -v /path/to/y2sync-data:/data \
  y2-reborn-sync:local
```

### Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `PORT` | `8080` | Web UI / API port inside the container |
| `Y2SYNC_DATA` | `/data` | Folder for config, manifest and sync state |

## 🎵 Using it

1. Open the web UI (by default <http://localhost:8080>).
2. In **Settings**, check the master and second library container paths (defaults `/music` and `/transcoded`), choose the destination storage on the player (`Internal Storage` or `SD Card`) and destination folder (default `/`). Leave destination folder as `/` for Internal Storage; on an SD card consider `/Music` so the rest of the card is not touched.
3. Optionally enable **Pre-emptive transcoding**, choose the bitrate threshold, output format and output quality bitrate, and click **Save settings**. Click **Scan & transcode now** (or wait for the watcher) to populate the second library.
4. On the player open **Settings → Library → Wi-Fi Share** and leave that page on screen.
5. In the web UI enter the player's address (`IP`, or `host:port` for a non-default port), the six-digit code, and click **Sync now**.

When Wi-Fi Share is closed, the player rescans its library automatically, just as it does after a USB copy.

> **SD cards:** mirroring deletes extra files inside the configured destination folder. On an SD card, set a destination folder such as `/Music` so only that folder is managed by Y2 Library Sync.

## 🔧 Configuration reference

Settings are stored in `/data/config.json` and can be edited in the web UI:

| Setting | Default | Notes |
| --- | --- | --- |
| `master_dir` | `/music` | Absolute path inside the container |
| `render_dir` | `/transcoded` | Second library; must not be the master or nested inside it |
| `device_address` | `""` | Last used player address, `IP` or `host:port` |
| `storage_key` | `internal` | `internal` or `sd` |
| `remote_path` | `/` | Destination folder on the player |
| `transcode_enabled` | `false` | Enables the second library, watcher and manual scan |
| `bitrate_threshold_kbps` | `320` | Files more than 5% above this bitrate are transcoded (audio-stream bitrate) |
| `transcode_format` | `opus` | `opus`, `mp3`, `ogg`, `m4a`, `aac` |
| `transcode_bitrate_kbps` | `192` | 32–320 for mp3, up to 510/512 for other formats |
| `transcode_workers` | `4` | Parallel ffmpeg transcodes (1–16); default is up to 4 based on CPU count |
| `watch_interval_seconds` | `10` | Watcher poll interval (2–3600 seconds) |

## 🩺 Troubleshooting

| Symptom | What to check |
| --- | --- |
| “The player did not accept that share code” | The code changes each time Wi-Fi Share is opened or restarted; copy the current six-digit code. Five wrong attempts lock the player for about 30 seconds. |
| “Could not talk to the player” | Confirm the address shown on the player's Wi-Fi Share screen, that the host and player are on the same network, and that port 80 is reachable. Use `host:port` only for a non-default port. |
| “The player has no space left” | Sync mirrors the second/master library; remove files from the library or lower the transcode bitrate, then sync again. Deletions happen before uploads. |
| A track shows under **problems** | Transcoding failed (corrupt source or unsupported audio); the original file was linked instead. Check the activity log; fix the source or run **Scan & transcode now** to retry. |
| Settings saved but library didn't change | With transcoding off, sync reads the master library directly. With transcoding on, check the activity log and run **Scan & transcode now**. |
| Container restarted mid-scan | It resumes from the last checkpoint in `/data/manifest.json`; completed probes and transcodes are skipped and only remaining/missing files are processed. |

## 🛠️ Development

Run locally without Docker (requires Python 3.12+ and `ffmpeg`/`ffprobe` on `PATH`):

```sh
Y2SYNC_DATA=./data PORT=8080 python3 app.py
```

The app uses only the Python standard library plus the `ffmpeg` and `ffprobe` binaries. Rebuild the container after changing `app.py` or `static/index.html` with `docker compose up -d --build`.

---

**Y2 Library Sync** — Wi-Fi Share mirror sync, second library with pre-emptive transcoding and audio symlinks, resumable scans, watcher, manual scan, and web UI.
