#!/usr/bin/env python3
"""Y2 Library Sync.

One-way mirror of a music library onto a Y2Reborn player running its Wi-Fi Share web
server, with an optional second library of pre-emptive transcodes (relative symlinks
for other audio and copies for non-audio files). Standard library only; ffmpeg/ffprobe
are used for transcoding.
"""

from __future__ import annotations

import collections
import concurrent.futures
import copy
import http.client
import json
import math
import os
import posixpath
import re
import shutil
import stat
import subprocess
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("Y2SYNC_DATA", "/data"))
CONFIG_PATH = DATA_DIR / "config.json"
MANIFEST_PATH = DATA_DIR / "manifest.json"
SYNC_STATE_PATH = DATA_DIR / "sync_state.json"
PORT = int(os.environ.get("PORT", "8080"))

DEFAULT_TRANSCODE_WORKERS = max(1, min(4, os.cpu_count() or 1))

DEFAULT_CONFIG = {
    "master_dir": "/music",
    "render_dir": "/transcoded",
    "device_address": "",
    "storage_key": "internal",
    "remote_path": "/",
    "transcode_enabled": False,
    "bitrate_threshold_kbps": 320,
    "transcode_format": "opus",
    "transcode_bitrate_kbps": 192,
    "transcode_workers": DEFAULT_TRANSCODE_WORKERS,
    "watch_interval_seconds": 10,
}

FORMATS = {
    "mp3": {"ext": ".mp3", "encoder": "libmp3lame", "max_kbps": 320, "label": "MP3"},
    "opus": {"ext": ".opus", "encoder": "libopus", "max_kbps": 510, "label": "Opus"},
    "ogg": {"ext": ".ogg", "encoder": "libvorbis", "max_kbps": 500, "label": "Ogg Vorbis"},
    "m4a": {"ext": ".m4a", "encoder": "aac", "max_kbps": 512, "label": "M4A (AAC)"},
    "aac": {"ext": ".aac", "encoder": "aac", "max_kbps": 512, "label": "AAC"},
}

AUDIO_EXTS = {
    ".mp3", ".flac", ".wav", ".m4a", ".m4b", ".aac", ".ogg", ".oga", ".opus",
    ".wma", ".aiff", ".aif", ".ape", ".wv", ".mpc", ".dsf", ".dff",
}

# Only transcode files whose measured bitrate exceeds the configured threshold
# by more than this ratio (5% headroom keeps nominal 320 kbps files out of transcoding).
BITRATE_BUFFER_RATIO = 0.05

# Bump when bitrate probing or transcode decision logic changes, so older manifest
# entries are recomputed instead of reused.
RECONCILE_VERSION = 2

# Manifest checkpoints during scan/transcode let a restarted container resume progress.
CHECKPOINT_INTERVAL_SECONDS = 20.0

LOG_LIMIT = 250
status_lock = threading.Lock()
logs: collections.deque = collections.deque(maxlen=LOG_LIMIT)
_log_seq = 0


def safe_text(value) -> str:
    """Make arbitrary filesystem/exception text safe for logs and JSON."""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    text = str(value)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", "replace").decode("utf-8")
    return text


def log_event(source: str, message: str, level: str = "info") -> None:
    global _log_seq
    message = safe_text(message)
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {source}: {message}", flush=True)
    with status_lock:
        _log_seq += 1
        logs.append({
            "id": _log_seq,
            "time": time.time(),
            "source": source,
            "level": level,
            "message": message,
        })


def atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def read_json_file(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except Exception as exc:  # corrupt file: keep running with a clean slate
        log_event("state", f"Could not read {path.name}: {exc}", "warning")
        return default


def format_bytes(number) -> str:
    value = float(number)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


# ---------------------------------------------------------------------------
# Names, paths, config
# ---------------------------------------------------------------------------

def device_name_ok(name: str) -> bool:
    """Same rule as the player's Wi-Fi Share name_ok()."""
    try:
        if len(name.encode("utf-8")) > 255:
            return False
    except UnicodeEncodeError:
        return False
    if not name or name.startswith("."):
        return False
    if any(ch in name for ch in ("/", "\\", "\0")):
        return False
    return name.strip() == name


def safe_rel(rel) -> bool:
    if not isinstance(rel, str) or not rel or rel.startswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in rel.split("/"))


def safe_join(root: str, rel: str):
    if not safe_rel(rel):
        return None
    root_norm = os.path.normpath(root)
    full = os.path.normpath(os.path.join(root_norm, rel))
    try:
        if os.path.commonpath([root_norm, full]) != root_norm or full == root_norm:
            return None
    except ValueError:
        return None
    return full


def normalize_abs_dir(value, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a folder path")
    value = value.strip()
    if not value:
        raise ValueError(f"{label} is required")
    if not value.startswith("/"):
        raise ValueError(f"{label} must be an absolute path inside the container (starting with /)")
    normalized = posixpath.normpath(value)
    if normalized == "/":
        raise ValueError(f"{label} cannot be the container root (/)")
    return normalized


def normalize_remote_path(value) -> str:
    if value is None:
        value = "/"
    if not isinstance(value, str):
        raise ValueError("Destination folder must be text")
    value = value.strip() or "/"
    if not value.startswith("/"):
        value = "/" + value
    parts = [part for part in value.split("/") if part]
    for part in parts:
        if not device_name_ok(part):
            raise ValueError(f"Invalid destination folder component: {part!r}")
    return "/" + "/".join(parts)


def split_remote_parts(value) -> list:
    normalized = normalize_remote_path(value)
    return [part for part in normalized.split("/") if part]


def parse_device_address(value):
    if not isinstance(value, str):
        raise ValueError("Player address must be text")
    address = value.strip()
    if not address:
        raise ValueError("Enter the player's address shown on the Wi-Fi Share screen")
    lowered = address.lower()
    if lowered.startswith("http://"):
        address = address[7:]
    elif lowered.startswith("https://"):
        address = address[8:]
    address = address.strip().rstrip("/")
    if not address or "/" in address or any(ch.isspace() for ch in address):
        raise ValueError("Enter the player's IP address, optionally with a port (e.g. 192.168.1.23 or 192.168.1.23:8080)")
    if address.count(":") > 1:
        raise ValueError("Use an IPv4 address or hostname, optionally with a port")
    if ":" in address:
        host, port_text = address.rsplit(":", 1)
        if not host or not port_text.isdigit():
            raise ValueError("The port must be a number between 1 and 65535")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError("The port must be a number between 1 and 65535")
    else:
        host, port = address, 80
    if not host or host.startswith("[") or any(ch.isspace() for ch in host):
        raise ValueError("Enter the player's IP address, optionally with a port")
    return host, port


def as_int(value, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a whole number")
    if not math.isfinite(number) or not number.is_integer():
        raise ValueError(f"{label} must be a whole number")
    return int(number)


def normalize_config(raw) -> dict:
    merged = dict(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        for key in DEFAULT_CONFIG:
            if key in raw:
                merged[key] = raw[key]

    master = normalize_abs_dir(merged["master_dir"], "Master library folder")
    render = normalize_abs_dir(merged["render_dir"], "Second library folder")
    if master == render or render.startswith(master + "/") or master.startswith(render + "/"):
        raise ValueError("Master library and second library must be separate, non-nested folders")

    storage_key = merged["storage_key"]
    if not isinstance(storage_key, str) or not device_name_ok(storage_key.strip()):
        raise ValueError("Destination storage key is invalid")
    storage_key = storage_key.strip()

    remote_path = normalize_remote_path(merged["remote_path"])

    device_address = merged["device_address"]
    if device_address is None:
        device_address = ""
    if not isinstance(device_address, str):
        raise ValueError("Player address must be text")
    device_address = device_address.strip()
    if device_address:
        host, port = parse_device_address(device_address)
        device_address = host if port == 80 else f"{host}:{port}"

    enabled = merged["transcode_enabled"]
    if not isinstance(enabled, bool):
        raise ValueError("Enable transcoding must be true or false")

    threshold = as_int(merged["bitrate_threshold_kbps"], "Bitrate threshold")
    if not 32 <= threshold <= 4096:
        raise ValueError("Bitrate threshold must be between 32 and 4096 kbps")

    fmt = merged["transcode_format"]
    if not isinstance(fmt, str) or fmt not in FORMATS:
        raise ValueError("Output format must be one of: " + ", ".join(FORMATS))
    max_kbps = FORMATS[fmt]["max_kbps"]
    bitrate = as_int(merged["transcode_bitrate_kbps"], "Output bitrate")
    if not 32 <= bitrate <= max_kbps:
        raise ValueError(f"Output bitrate for {fmt} must be between 32 and {max_kbps} kbps")

    workers = as_int(merged["transcode_workers"], "Parallel transcodes")
    if not 1 <= workers <= 16:
        raise ValueError("Parallel transcodes must be between 1 and 16")

    interval = as_int(merged["watch_interval_seconds"], "Watch interval")
    if not 2 <= interval <= 3600:
        raise ValueError("Watch interval must be between 2 and 3600 seconds")

    return {
        "master_dir": master,
        "render_dir": render,
        "device_address": device_address,
        "storage_key": storage_key,
        "remote_path": remote_path,
        "transcode_enabled": enabled,
        "bitrate_threshold_kbps": threshold,
        "transcode_format": fmt,
        "transcode_bitrate_kbps": bitrate,
        "transcode_workers": workers,
        "watch_interval_seconds": interval,
    }


config_lock = threading.Lock()
watcher_wake = threading.Event()
stop_event = threading.Event()


def load_config_initial() -> dict:
    raw = read_json_file(CONFIG_PATH, {})
    try:
        return normalize_config(raw if isinstance(raw, dict) else {})
    except ValueError as exc:
        log_event("config", f"Stored settings are invalid ({exc}); using defaults", "warning")
        try:
            return normalize_config({})
        except ValueError:
            return dict(DEFAULT_CONFIG)


config = load_config_initial()


def get_config() -> dict:
    with config_lock:
        return copy.deepcopy(config)


def store_config(new_config: dict, wake: bool = True, write_log: bool = True) -> dict:
    global config
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(CONFIG_PATH, new_config)
    with config_lock:
        config = new_config
    if wake:
        watcher_wake.set()
    if write_log:
        log_event("config", "Settings saved")
    return copy.deepcopy(new_config)


def update_config(payload: dict) -> dict:
    current = get_config()
    for key in DEFAULT_CONFIG:
        if key in payload:
            current[key] = payload[key]
    normalized = normalize_config(current)
    return store_config(normalized)


# ---------------------------------------------------------------------------
# Manifest / second-library helpers
# ---------------------------------------------------------------------------

transcode_lock = threading.Lock()


def manifest_stats(entries: dict) -> dict:
    total = len(entries)
    transcoded = sum(1 for entry in entries.values() if entry.get("type") == "transcode")
    symlinked = sum(1 for entry in entries.values() if entry.get("type") == "symlink")
    copied = sum(1 for entry in entries.values() if entry.get("type") == "copy")
    errors = sum(1 for entry in entries.values() if entry.get("error"))
    return {
        "total": total,
        "transcoded": transcoded,
        "symlinked": symlinked,
        "copied": copied,
        "errors": errors,
    }


def load_manifest() -> dict:
    raw = read_json_file(MANIFEST_PATH, {})
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), dict):
        return {"settings_sig": "", "entries": {}}
    entries = {}
    for rel, entry in raw["entries"].items():
        if not isinstance(rel, str) or not safe_rel(rel) or not isinstance(entry, dict):
            continue
        output = entry.get("output")
        if not isinstance(output, str):
            continue
        # Planned transcode entries can briefly have an empty output before Pass 2 assigns one.
        if output == "":
            if entry.get("type") != "transcode":
                continue
        elif not safe_rel(output):
            continue
        if entry.get("type") not in ("transcode", "symlink", "copy"):
            continue
        entries[rel] = entry
    return {"settings_sig": raw.get("settings_sig", ""), "entries": entries}


manifest = load_manifest()

transcode_status = {
    "running": False,
    "phase": "",
    "current": "",
    "done": 0,
    "total": 0,
    "stats": manifest_stats(manifest["entries"]),
    "last_scan": None,
    "last_summary": "",
    "last_error": None,
}

sync_status = {
    "running": False,
    "phase": "idle",
    "current": "",
    "message": "",
    "done": 0,
    "total": 0,
    "bytes_done": 0,
    "bytes_total": 0,
    "last": None,
}

watcher_state = {"running": False, "started_at": None}


def set_transcode(**kwargs) -> None:
    with status_lock:
        transcode_status.update(kwargs)


def set_sync(**kwargs) -> None:
    with status_lock:
        sync_status.update(kwargs)


def is_sync_running() -> bool:
    with status_lock:
        return bool(sync_status["running"])


def status_snapshot() -> dict:
    cfg = get_config()
    with status_lock:
        transcode = copy.deepcopy(transcode_status)
        sync = copy.deepcopy(sync_status)
        watcher = dict(watcher_state)
        log_items = list(logs)
    transcode["enabled"] = bool(cfg["transcode_enabled"])
    transcode["format"] = cfg["transcode_format"]
    transcode["threshold_kbps"] = cfg["bitrate_threshold_kbps"]
    transcode["bitrate_kbps"] = cfg["transcode_bitrate_kbps"]
    sync["destination"] = f"{cfg['storage_key']}:{cfg['remote_path']}"
    return {
        "transcode": transcode,
        "sync": sync,
        "watcher": watcher,
        "logs": log_items,
        "server_time": time.time(),
    }


def walk_library(root: str):
    """Walk a library folder, skipping names the player's Wi-Fi Share cannot handle.

    Returns (files, dirs, skipped) where files maps relative path -> absolute path,
    dirs is a set of relative folder paths, skipped is a list of display-safe paths.
    """
    if not os.path.isdir(root):
        raise FileNotFoundError(f"Folder not found: {root}")
    files = {}
    dirs = set()
    skipped = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        keep_dirs = []
        for dirname in sorted(dirnames):
            rel = f"{rel_dir}/{dirname}" if rel_dir else dirname
            full = os.path.join(dirpath, dirname)
            if dirname.startswith("."):
                continue
            if os.path.islink(full):
                skipped.append(safe_text(rel))
                continue
            if not device_name_ok(dirname):
                skipped.append(safe_text(rel))
                continue
            dirs.add(rel)
            keep_dirs.append(dirname)
        dirnames[:] = keep_dirs
        for filename in sorted(filenames):
            rel = f"{rel_dir}/{filename}" if rel_dir else filename
            if filename.startswith("."):
                continue
            if not device_name_ok(filename):
                skipped.append(safe_text(rel))
                continue
            full = os.path.join(dirpath, filename)
            try:
                info = os.stat(full)
            except OSError:
                skipped.append(safe_text(rel))
                continue
            if not stat.S_ISREG(info.st_mode):
                skipped.append(safe_text(rel))
                continue
            files[rel] = full
    return files, dirs, skipped


def scan_render_tree(root: str):
    """Return (files, dirs) in the second library. Symlinks are files, never followed."""
    files = set()
    dirs = set()
    if not os.path.isdir(root) or os.path.islink(root):
        return files, dirs
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        keep_dirs = []
        for dirname in dirnames:
            if dirname.startswith("."):
                continue
            full = os.path.join(dirpath, dirname)
            rel = f"{rel_dir}/{dirname}" if rel_dir else dirname
            if os.path.islink(full):
                files.add(rel)
            else:
                dirs.add(rel)
                keep_dirs.append(dirname)
        dirnames[:] = keep_dirs
        for filename in filenames:
            if filename.startswith("."):
                continue
            rel = f"{rel_dir}/{filename}" if rel_dir else filename
            files.add(rel)
    return files, dirs


def cleanup_stale_temps(root: str) -> int:
    """Remove hidden ffmpeg temp files left behind by an interrupted transcode."""
    removed = 0
    if not os.path.isdir(root):
        return 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            dirname for dirname in dirnames
            if not dirname.startswith(".") and not os.path.islink(os.path.join(dirpath, dirname))
        ]
        for filename in filenames:
            if filename.startswith(".y2sync-") and ".tmp." in filename:
                try:
                    os.unlink(os.path.join(dirpath, filename))
                    removed += 1
                except OSError:
                    pass
    return removed


def remove_render_file(render_root: str, rel: str) -> bool:
    """Remove a file or symlink from the second library. Folders are pruned separately."""
    full = safe_join(render_root, rel)
    if not full:
        return False
    try:
        if os.path.islink(full) or os.path.isfile(full):
            os.unlink(full)
            return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log_event("transcode", f"Could not remove {safe_text(rel)} from second library: {safe_text(exc)}", "warning")
    return False


def prune_empty_dirs(root: str, keep_dirs: set) -> None:
    if not os.path.isdir(root):
        return
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir == ".":
            continue
        rel = rel_dir.replace(os.sep, "/")
        if rel in keep_dirs:
            continue
        try:
            os.rmdir(dirpath)
        except OSError:
            pass


def make_symlink(output_full: str, source_full: str) -> bool:
    """Point output_full at source_full with a relative symlink. Returns True if changed."""
    parent = os.path.dirname(output_full)
    os.makedirs(parent, exist_ok=True)
    target = os.path.relpath(source_full, parent)
    if os.path.islink(output_full):
        if os.readlink(output_full) == target:
            return False
        os.unlink(output_full)
    elif os.path.isdir(output_full):
        shutil.rmtree(output_full)
    elif os.path.exists(output_full):
        os.unlink(output_full)
    os.symlink(target, output_full)
    return True


def is_audio_rel(rel: str) -> bool:
    return posixpath.splitext(rel)[1].lower() in AUDIO_EXTS


def copy_file(output_full: str, source_full: str) -> bool:
    """Copy source_full to output_full, preserving mtime. Returns True if changed."""
    parent = os.path.dirname(output_full)
    os.makedirs(parent, exist_ok=True)
    src_info = os.stat(source_full)
    if os.path.isfile(output_full) and not os.path.islink(output_full):
        dst_info = os.stat(output_full)
        if dst_info.st_size == src_info.st_size and dst_info.st_mtime_ns == src_info.st_mtime_ns:
            return False
    elif os.path.islink(output_full):
        os.unlink(output_full)
    elif os.path.isdir(output_full):
        shutil.rmtree(output_full)
    ext = posixpath.splitext(output_full)[1]
    tmp = os.path.join(parent, f".y2sync-{uuid.uuid4().hex[:12]}.tmp{ext}")
    try:
        shutil.copy2(source_full, tmp)
        os.replace(tmp, output_full)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
    return True


def choose_transcode_output(rel: str, ext: str, reserved: set, used: set):
    """Pick the output path for a transcode, avoiding clashes with source files/outputs."""
    dirname, filename = posixpath.split(rel)
    stem, orig_ext = posixpath.splitext(filename)
    if not stem:
        stem, orig_ext = filename, ""

    def joined(name: str) -> str:
        return posixpath.join(dirname, name) if dirname else name

    def valid(candidate: str) -> bool:
        if candidate == rel:
            return candidate not in used
        if candidate in reserved or candidate in used:
            return False
        return device_name_ok(posixpath.basename(candidate))

    base = joined(stem + ext)
    if valid(base):
        used.add(base)
        return base

    orig_suffix = orig_ext[1:] if orig_ext.startswith(".") else orig_ext
    alt_name = f"{stem}.{orig_suffix}{ext}" if orig_suffix else f"{filename}{ext}"
    if len(alt_name.encode("utf-8", "replace")) > 255:
        return None
    alt = joined(alt_name)
    if valid(alt):
        used.add(alt)
        return alt

    number = 1
    while number <= 1000:
        if orig_suffix:
            numbered = f"{stem}.{orig_suffix}.{number}{ext}"
        else:
            numbered = f"{filename}.{number}{ext}"
        if len(numbered.encode("utf-8", "replace")) > 255:
            return None
        candidate = joined(numbered)
        if valid(candidate):
            used.add(candidate)
            return candidate
        number += 1
    return None


# ---------------------------------------------------------------------------
# Transcoding
# ---------------------------------------------------------------------------

def probe_bitrate_kbps(path: str):
    """Return the audio-stream bitrate in kbps, or None if the file has no audio stream.

    Prefers the audio stream's bit_rate (so container/cover-art overhead does not
    inflate 320 kbps MP3s); falls back to the container bit rate or size/duration.
    """
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except FileNotFoundError as exc:
        raise RuntimeError("ffprobe is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffprobe timed out") from exc
    if proc.returncode != 0:
        lines = [line for line in (proc.stderr or "").strip().splitlines() if line.strip()]
        raise RuntimeError(lines[-1] if lines else "ffprobe failed")
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("ffprobe returned invalid data") from exc
    streams = [s for s in data.get("streams", []) if isinstance(s, dict) and s.get("codec_type") == "audio"]
    if not streams:
        return None

    def positive_float(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    fmt = data.get("format", {}) if isinstance(data.get("format"), dict) else {}
    stream_total = 0.0
    for stream in streams:
        stream_bps = positive_float(stream.get("bit_rate"))
        if stream_bps:
            stream_total += stream_bps
    bps = stream_total or positive_float(fmt.get("bit_rate"))
    if bps is None:
        duration = positive_float(fmt.get("duration")) or positive_float(streams[0].get("duration"))
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if duration and size:
            bps = size * 8.0 / duration
    return (bps / 1000.0) if bps else None


def run_ffmpeg_transcode(src: str, dst: str, fmt_key: str, bitrate_kbps: int) -> None:
    fmt = FORMATS[fmt_key]
    ext = fmt["ext"]
    parent = os.path.dirname(dst)
    os.makedirs(parent, exist_ok=True)
    # Temp ends with the target extension so ffmpeg picks the muxer; dot prefix hides it.
    tmp = os.path.join(parent, f".y2sync-{uuid.uuid4().hex[:12]}.tmp{ext}")
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-i", src,
        "-map", "0:a:0",
        "-map_metadata", "0",
        "-vn",
        "-c:a", fmt["encoder"],
        "-b:a", f"{bitrate_kbps}k",
        tmp,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if proc.returncode != 0:
            lines = [line for line in (proc.stderr or "").strip().splitlines() if line.strip()]
            raise RuntimeError(lines[-1] if lines else f"ffmpeg exited with status {proc.returncode}")
        if not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
            raise RuntimeError("ffmpeg produced no output")
        os.replace(tmp, dst)
    except FileNotFoundError as exc:
        if not os.path.exists(src):
            raise RuntimeError("source file disappeared") from exc
        raise RuntimeError("ffmpeg is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffmpeg timed out") from exc
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def reconcile_locked(cfg: dict, force: bool = False, retry_failed: bool = False, origin: str = "watcher") -> dict:
    """Scan master_dir and rebuild/update the second library. Caller holds transcode_lock."""
    global manifest
    master = cfg["master_dir"]
    render = cfg["render_dir"]
    settings_sig = json.dumps(
        [
            RECONCILE_VERSION,
            master,
            cfg["transcode_format"],
            cfg["transcode_bitrate_kbps"],
            cfg["bitrate_threshold_kbps"],
            BITRATE_BUFFER_RATIO,
        ],
        separators=(",", ":"),
    )
    prev_manifest = manifest if isinstance(manifest, dict) else {"settings_sig": "", "entries": {}}
    prev_entries = prev_manifest.get("entries") if isinstance(prev_manifest.get("entries"), dict) else {}
    if prev_manifest.get("settings_sig") != settings_sig:
        force = True

    set_transcode(running=True, phase="scanning", current="", done=0, total=0, last_error=None)
    try:
        if not os.path.isdir(master):
            raise FileNotFoundError(f"Master library folder not found: {master}")
        master_real = os.path.realpath(master)
        render_real = os.path.realpath(render)
        if (
            master_real == render_real
            or render_real.startswith(master_real + os.sep)
            or master_real.startswith(render_real + os.sep)
        ):
            raise RuntimeError("Master library and second library resolve to overlapping folders")
        files, dirs, skipped_invalid = walk_library(master)

        source_sigs = {}
        for rel in sorted(list(files)):
            try:
                info = os.stat(files[rel])
            except OSError:
                files.pop(rel, None)
                continue
            source_sigs[rel] = (info.st_size, info.st_mtime_ns)
        total = len(files)
        set_transcode(total=total, done=0, phase="scanning")
        cutoff_kbps = cfg["bitrate_threshold_kbps"] * (1.0 + BITRATE_BUFFER_RATIO)

        # Pass 1: decide copy/symlink/transcode for every source file.
        decisions = {}
        probed_errors = []
        ordered_files = sorted(files)
        last_checkpoint = time.monotonic()

        def checkpoint(entries_map, force_write=False):
            """Persist the manifest so a restart can resume scanning/transcoding."""
            nonlocal last_checkpoint
            global manifest
            now = time.monotonic()
            if not force_write and now - last_checkpoint < CHECKPOINT_INTERVAL_SECONDS:
                return
            manifest = {"settings_sig": settings_sig, "entries": entries_map, "updated_at": time.time()}
            atomic_write_json(MANIFEST_PATH, manifest)
            last_checkpoint = now

        for index, rel in enumerate(ordered_files, 1):
            full = files[rel]
            size, mtime_ns = source_sigs[rel]
            prev = prev_entries.get(rel)
            reusable = False
            if isinstance(prev, dict) and not force:
                if (
                    prev.get("settings_sig") == settings_sig
                    and prev.get("source_size") == size
                    and prev.get("source_mtime_ns") == mtime_ns
                ):
                    if not (retry_failed and prev.get("error")):
                        reusable = True
            if reusable:
                entry = dict(prev)
                entry["source_size"] = size
                entry["source_mtime_ns"] = mtime_ns
                entry["settings_sig"] = settings_sig
                entry.setdefault("wants_transcode", entry.get("type") == "transcode")
                entry.setdefault("probed", True)
            else:
                prev_same_source = (
                    isinstance(prev, dict)
                    and prev.get("source_size") == size
                    and prev.get("source_mtime_ns") == mtime_ns
                )
                ext = posixpath.splitext(rel)[1].lower()
                if prev_same_source and prev.get("probed"):
                    bitrate = prev.get("bitrate_kbps")
                else:
                    bitrate = None
                    if ext in AUDIO_EXTS:
                        try:
                            bitrate = probe_bitrate_kbps(full)
                        except Exception as exc:
                            probed_errors.append(f"{safe_text(rel)}: {safe_text(exc)}")
                            bitrate = None
                wants = bitrate is not None and bitrate > cutoff_kbps
                entry_type = "transcode" if wants else ("symlink" if ext in AUDIO_EXTS else "copy")
                entry = {
                    "source_size": size,
                    "source_mtime_ns": mtime_ns,
                    "settings_sig": settings_sig,
                    "bitrate_kbps": round(bitrate, 3) if isinstance(bitrate, (int, float)) else None,
                    "probed": True,
                    "wants_transcode": bool(wants),
                    "type": entry_type,
                    "output": "" if wants else rel,
                    "error": None,
                }
            decisions[rel] = entry
            if index == 1 or index % 10 == 0 or index == total:
                set_transcode(done=index, total=total, current=safe_text(rel))
            checkpoint(decisions)

        # Pass 2: choose output paths for transcodes without clashing with source names.
        reserved = set(files)
        used_outputs = set()
        target_ext = FORMATS[cfg["transcode_format"]]["ext"]
        for rel in ordered_files:
            entry = decisions[rel]
            if not is_audio_rel(rel):
                entry["type"] = "copy"
                entry["wants_transcode"] = False
                entry["output"] = rel
                continue
            if entry.get("type") == "symlink":
                entry["output"] = rel
                continue
            if not entry.get("wants_transcode"):
                entry["type"] = "symlink"
                entry["output"] = rel
                continue
            if entry.get("error"):
                # Cached failed-transcode fallback: original file symlinked unchanged.
                entry["type"] = "symlink"
                entry["output"] = rel
                continue
            output = choose_transcode_output(rel, target_ext, reserved, used_outputs)
            if output is None:
                entry["type"] = "symlink"
                entry["output"] = rel
                entry["error"] = "Output filename is too long or invalid for the player"
            else:
                entry["type"] = "transcode"
                entry["output"] = output

        # Save the complete plan before applying it: completed outputs already on disk
        # are then reused after a restart, so only missing files are transcoded.
        checkpoint(decisions, force_write=True)

        desired_outputs = {entry["output"] for entry in decisions.values()}
        desired_dirs = set(dirs)
        for rel in list(desired_outputs):
            parts = rel.split("/")[:-1]
            for index in range(1, len(parts) + 1):
                desired_dirs.add("/".join(parts[:index]))

        os.makedirs(render, exist_ok=True)
        changes = 0
        stale_temps = cleanup_stale_temps(render)
        if stale_temps:
            changes += stale_temps

        # Remove files from the second library that are no longer wanted.
        for prev in prev_entries.values():
            if not isinstance(prev, dict):
                continue
            old_output = prev.get("output")
            if isinstance(old_output, str) and old_output not in desired_outputs:
                if remove_render_file(render, old_output):
                    changes += 1
        render_files, _render_dirs = scan_render_tree(render)
        for rel in sorted(render_files):
            if rel not in desired_outputs:
                if remove_render_file(render, rel):
                    changes += 1
        prune_empty_dirs(render, desired_dirs)
        for rel_dir in sorted(desired_dirs, key=lambda value: (value.count("/"), value)):
            full_dir = safe_join(render, rel_dir)
            if full_dir:
                os.makedirs(full_dir, exist_ok=True)

        # Pass 3: apply copies/symlinks/reuse quickly, then run needed transcodes in parallel.
        apply_total = len(ordered_files)
        set_transcode(phase="updating", done=0, total=apply_total, current="")
        apply_errors = []
        done_count = 0
        transcode_jobs = []

        def mark_done(rel: str) -> None:
            nonlocal done_count
            done_count += 1
            set_transcode(done=done_count, current=safe_text(rel))
            checkpoint(decisions)

        for rel in ordered_files:
            entry = decisions[rel]
            full_src = files[rel]
            out_rel = entry.get("output")
            out_full = safe_join(render, out_rel) if isinstance(out_rel, str) else None
            if out_full is None:
                message = "Invalid output path"
                entry["error"] = message
                apply_errors.append(f"{safe_text(rel)}: {message}")
                mark_done(rel)
                continue

            if entry.get("type") == "symlink":
                try:
                    if make_symlink(out_full, full_src):
                        changes += 1
                except OSError as exc:
                    message = safe_text(exc)
                    entry["error"] = message
                    apply_errors.append(f"{safe_text(rel)}: {message}")
                    log_event("transcode", f"Could not link {safe_text(rel)}: {message}", "error")
                mark_done(rel)

            elif entry.get("type") == "copy":
                try:
                    if copy_file(out_full, full_src):
                        changes += 1
                    entry["error"] = None
                except OSError as exc:
                    message = safe_text(exc)
                    entry["error"] = message
                    apply_errors.append(f"{safe_text(rel)}: {message}")
                    log_event("transcode", f"Could not copy {safe_text(rel)}: {message}", "error")
                mark_done(rel)

            elif entry.get("type") == "transcode":
                prev = prev_entries.get(rel)
                can_reuse = (
                    not force
                    and isinstance(prev, dict)
                    and prev.get("type") == "transcode"
                    and not prev.get("error")
                    and prev.get("settings_sig") == settings_sig
                    and prev.get("source_size") == entry.get("source_size")
                    and prev.get("source_mtime_ns") == entry.get("source_mtime_ns")
                    and prev.get("output") == out_rel
                    and os.path.isfile(out_full)
                    and not os.path.islink(out_full)
                    and os.path.getsize(out_full) > 0
                )
                if can_reuse:
                    mark_done(rel)
                else:
                    transcode_jobs.append((rel, full_src, out_rel, out_full))
            else:
                entry["error"] = entry.get("error") or "Unknown entry type"
                mark_done(rel)

        if transcode_jobs:
            def transcode_job(job):
                rel, full_src, out_rel, out_full = job
                try:
                    run_ffmpeg_transcode(
                        full_src, out_full, cfg["transcode_format"], cfg["transcode_bitrate_kbps"]
                    )
                except Exception as exc:
                    message = safe_text(exc) or "Transcode failed"
                    if out_rel != rel:
                        remove_render_file(render, out_rel)
                    link_error = None
                    created_link = False
                    fallback_full = safe_join(render, rel)
                    try:
                        if fallback_full and make_symlink(fallback_full, full_src):
                            created_link = True
                    except OSError as link_exc:
                        link_error = safe_text(link_exc)
                    return rel, message, created_link, link_error
                return rel, None, True, None

            workers = max(
                1,
                min(int(cfg.get("transcode_workers", DEFAULT_TRANSCODE_WORKERS)), len(transcode_jobs)),
            )
            set_transcode(current=f"Transcoding {len(transcode_jobs)} files ({workers} workers)")
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="y2transcode"
            ) as executor:
                futures = [executor.submit(transcode_job, job) for job in transcode_jobs]
                for future in concurrent.futures.as_completed(futures):
                    rel, message, changed, link_error = future.result()
                    entry = decisions[rel]
                    if message is None:
                        entry["error"] = None
                        if changed:
                            changes += 1
                    else:
                        entry["type"] = "symlink"
                        entry["output"] = rel
                        entry["error"] = message
                        apply_errors.append(f"{safe_text(rel)}: {message}")
                        log_event(
                            "transcode",
                            f"Transcode failed for {safe_text(rel)}: {message}; linking the original instead",
                            "error",
                        )
                        if link_error:
                            log_event(
                                "transcode",
                                f"Could not link {safe_text(rel)} after transcode failure: {link_error}",
                                "error",
                            )
                        if changed:
                            changes += 1
                    mark_done(rel)

        checkpoint(decisions, force_write=True)
        stats = manifest_stats(decisions)
        summary = {
            "total": total,
            "transcoded": stats["transcoded"],
            "symlinked": stats["symlinked"],
            "copied": stats["copied"],
            "errors": stats["errors"],
            "changed": changes,
            "skipped_invalid": len(skipped_invalid),
            "probe_errors": probed_errors[:5],
            "probe_error_count": len(probed_errors),
            "origin": origin,
        }
        with status_lock:
            transcode_status["stats"] = stats
            transcode_status["last_scan"] = time.time()
            transcode_status["last_error"] = None
            transcode_status["last_summary"] = (
                f"{total} files: {stats['transcoded']} transcoded, {stats['symlinked']} linked, "
                f"{stats['copied']} copied"
                + (f", {stats['errors']} problems" if stats["errors"] else "")
            )
        if origin == "manual" or changes or apply_errors or probed_errors:
            verb = "scanned" if origin == "manual" else "updated"
            suffix = f" ({changes} change{'s' if changes != 1 else ''})" if changes else ""
            problems = f", {stats['errors']} problem{'s' if stats['errors'] != 1 else ''}" if stats["errors"] else ""
            log_event(
                "transcode",
                f"Second library {verb}: {total} files, {stats['transcoded']} transcoded, "
                f"{stats['symlinked']} linked, {stats['copied']} copied{problems}{suffix}",
            )
            if skipped_invalid:
                sample = ", ".join(skipped_invalid[:3])
                log_event(
                    "transcode",
                    f"Skipped {len(skipped_invalid)} item(s) with names the player can't store (e.g. {sample})",
                    "warning",
                )
            if probed_errors:
                log_event(
                    "transcode",
                    f"Could not read the bitrate of {len(probed_errors)} file(s); linking them unchanged "
                    f"(e.g. {probed_errors[0]})",
                    "warning",
                )
        return summary
    except Exception as exc:
        message = safe_text(str(exc) or exc.__class__.__name__)
        with status_lock:
            transcode_status["last_error"] = message
            transcode_status["last_summary"] = "Scan failed"
        log_event("transcode", f"Library scan failed: {message}", "error")
        raise
    finally:
        with status_lock:
            transcode_status["running"] = False
            transcode_status["phase"] = ""
            transcode_status["current"] = ""


def scan_worker(cfg: dict) -> None:
    try:
        reconcile_locked(cfg, force=False, retry_failed=True, origin="manual")
    except Exception:
        pass
    finally:
        transcode_lock.release()


def start_scan() -> bool:
    """Start a manual scan. Returns False when a scan is already under way."""
    cfg = get_config()
    if not cfg["transcode_enabled"]:
        raise ValueError("Enable pre-emptive transcoding in settings and save before scanning")
    if is_sync_running():
        raise BusyError("Wait for the current sync to finish before scanning")
    if not transcode_lock.acquire(blocking=False):
        return False
    try:
        set_transcode(running=True, phase="starting", current="", done=0, total=0, last_error=None)
        thread = threading.Thread(target=scan_worker, args=(cfg,), name="scan", daemon=True)
        thread.start()
    except Exception:
        transcode_lock.release()
        set_transcode(running=False, phase="")
        raise
    return True


def watcher_loop() -> None:
    with status_lock:
        watcher_state["running"] = True
        watcher_state["started_at"] = time.time()
    try:
        while not stop_event.is_set():
            cfg = get_config()
            if cfg["transcode_enabled"] and not is_sync_running():
                if transcode_lock.acquire(blocking=False):
                    try:
                        reconcile_locked(cfg, force=False, retry_failed=False, origin="watcher")
                    except Exception:
                        pass
                    finally:
                        transcode_lock.release()
            timeout = max(1, int(cfg.get("watch_interval_seconds") or 10))
            watcher_wake.wait(timeout)
            watcher_wake.clear()
    finally:
        with status_lock:
            watcher_state["running"] = False


# ---------------------------------------------------------------------------
# Y2 Wi-Fi Share client
# ---------------------------------------------------------------------------

class DeviceError(Exception):
    pass


class BusyError(Exception):
    pass


class Y2Device:
    """Minimal client for Y2Reborn's Wi-Fi Share HTTP API (port 80 on the player)."""

    COOKIE_NAME = "y2share"

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.cookie = None

    def _connection(self, timeout: float = 30.0):
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def _network_error(self, exc) -> DeviceError:
        detail = str(exc) or exc.__class__.__name__
        return DeviceError(f"Could not talk to the player at {self.host}:{self.port}: {detail}")

    def _request(self, method: str, target: str, timeout: float = 30.0):
        conn = self._connection(timeout)
        try:
            headers = {}
            if self.cookie:
                headers["Cookie"] = self.cookie
            conn.request(method, target, headers=headers)
            response = conn.getresponse()
            body = response.read()
            return response.status, response.headers, body
        except (OSError, http.client.HTTPException) as exc:
            raise self._network_error(exc) from exc
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def login(self, code: str) -> None:
        target = "/api/enter?" + urllib.parse.urlencode({"code": code})
        status, headers, body = self._request("POST", target)
        text = body.decode("utf-8", "replace").strip()
        if status == 403:
            raise DeviceError("The player did not accept that share code. Check the 6-digit code on its Wi-Fi Share screen.")
        if status == 429:
            raise DeviceError("Too many wrong codes; the player is locked for about 30 seconds. Try again shortly.")
        if status != 200:
            raise DeviceError(f"The player answered {status} during sign-in: {text or 'no details'}")
        cookie_pair = None
        for value in (headers.get_all("Set-Cookie") or []):
            first = value.split(";", 1)[0].strip()
            if first.startswith(self.COOKIE_NAME + "="):
                cookie_pair = first
                break
        if not cookie_pair:
            raise DeviceError("The player did not return a Wi-Fi Share session cookie. Is Wi-Fi Share still open?")
        self.cookie = cookie_pair

    def _auth_error(self):
        return DeviceError("The player rejected the session. Keep Wi-Fi Share open on the player and try again.")

    def list_storages(self) -> list:
        status, _headers, body = self._request("GET", "/api/list")
        if status == 401:
            raise self._auth_error()
        if status != 200:
            raise DeviceError(f"Could not list the player's storages ({status}): {body.decode('utf-8', 'replace').strip()}")
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise DeviceError("Unexpected response while listing the player's storages") from exc
        storages = data.get("storages") if isinstance(data, dict) else None
        if not isinstance(storages, list):
            raise DeviceError("Unexpected response while listing the player's storages")
        return storages

    def list_dir(self, root_key: str, path: str):
        query = urllib.parse.urlencode({"root": root_key, "path": path})
        status, _headers, body = self._request("GET", "/api/list?" + query)
        if status == 404:
            return None
        if status == 401:
            raise self._auth_error()
        if status != 200:
            raise DeviceError(f"Could not list {path} on the player ({status}): {body.decode('utf-8', 'replace').strip()}")
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise DeviceError(f"Unexpected response while listing {path} on the player") from exc
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise DeviceError(f"Unexpected response while listing {path} on the player")
        return data

    def delete(self, root_key: str, path: str) -> None:
        query = urllib.parse.urlencode({"root": root_key, "path": path})
        status, _headers, body = self._request("POST", "/api/delete?" + query)
        if status in (200, 404):
            return
        if status == 401:
            raise self._auth_error()
        text = body.decode("utf-8", "replace").strip()
        raise DeviceError(f"Could not remove {path} from the player ({status}): {text or 'no details'}")

    def make_folder(self, root_key: str, path: str) -> bool:
        """Create one folder. Returns True if created, False if it already existed."""
        query = urllib.parse.urlencode({"root": root_key, "path": path})
        status, _headers, body = self._request("POST", "/api/folder?" + query)
        if status == 200:
            return True
        if status == 409:
            return False
        if status == 401:
            raise self._auth_error()
        text = body.decode("utf-8", "replace").strip()
        raise DeviceError(f"Could not create folder {path} on the player ({status}): {text or 'no details'}")

    def upload(self, root_key: str, path: str, local_path: str, size: int, progress=None) -> None:
        """Replace or create one file on the player."""
        query = urllib.parse.urlencode({"root": root_key, "path": path, "replace": "1"})
        target = "/api/file?" + query
        conn = self._connection(timeout=120.0)
        send_error = None
        try:
            conn.putrequest("PUT", target)
            conn.putheader("Cookie", self.cookie or "")
            conn.putheader("Content-Length", str(size))
            conn.putheader("Content-Type", "application/octet-stream")
            conn.endheaders()
            try:
                remaining = int(size)
                sent = 0
                with open(local_path, "rb") as handle:
                    while remaining > 0:
                        chunk = handle.read(min(256 * 1024, remaining))
                        if not chunk:
                            raise DeviceError(f"{path} changed while uploading; please sync again")
                        conn.send(chunk)
                        remaining -= len(chunk)
                        sent += len(chunk)
                        if progress:
                            progress(sent)
            except DeviceError:
                raise
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
                send_error = exc
            try:
                response = conn.getresponse()
                body = response.read()
            except (OSError, http.client.HTTPException) as exc:
                if send_error is not None:
                    raise DeviceError(
                        f"Connection lost while uploading {path}: {send_error or send_error.__class__.__name__}"
                    ) from exc
                raise self._network_error(exc) from exc
            if response.status == 200:
                return
            text = body.decode("utf-8", "replace").strip()
            if response.status == 401:
                raise self._auth_error()
            if response.status == 507:
                raise DeviceError(f"The player has no space left for {path}")
            if response.status == 409:
                raise DeviceError(f"The player could not replace {path}: {text or 'name is taken'}")
            raise DeviceError(f"Upload of {path} failed on the player ({response.status}): {text or 'no details'}")
        except DeviceError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            if send_error is not None:
                raise DeviceError(
                    f"Connection lost while uploading {path}: {send_error or send_error.__class__.__name__}"
                ) from exc
            raise self._network_error(exc) from exc
        finally:
            try:
                conn.close()
            except Exception:
                pass


def list_remote_tree(device: Y2Device, storage_key: str, base_parts: list):
    """Return (files, dirs, base_exists) relative to the configured remote base."""
    base_path = "/" + "/".join(base_parts)
    data = device.list_dir(storage_key, base_path)
    if data is None:
        return {}, set(), False
    files = {}
    dirs = set()

    def visit(prefix: str, entries: list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            if not isinstance(name, str) or not name or name.startswith("."):
                continue
            if any(ch in name for ch in ("/", "\\", "\0")):
                continue
            rel = f"{prefix}/{name}" if prefix else name
            if entry.get("folder"):
                dirs.add(rel)
                sub_path = "/" + "/".join(base_parts + rel.split("/"))
                sub = device.list_dir(storage_key, sub_path)
                if sub is None:
                    raise DeviceError(f"Folder {sub_path} disappeared while reading the player")
                visit(rel, sub["entries"])
            else:
                try:
                    size = int(entry.get("size", 0))
                except (TypeError, ValueError):
                    size = 0
                try:
                    mtime = int(entry.get("time", 0))
                except (TypeError, ValueError):
                    mtime = 0
                files[rel] = {"size": size, "time": mtime}

    visit("", data["entries"])
    return files, dirs, True


# ---------------------------------------------------------------------------
# One-way mirror sync
# ---------------------------------------------------------------------------

def read_sync_state() -> dict:
    raw = read_json_file(SYNC_STATE_PATH, {})
    if not isinstance(raw, dict):
        return {"destination": None, "files": {}}
    if not isinstance(raw.get("files"), dict):
        raw["files"] = {}
    return raw


def write_sync_state(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(SYNC_STATE_PATH, data)


def sync_worker(host: str, port: int, code: str) -> None:
    started = time.time()
    cfg = get_config()
    summary = {
        "added": 0,
        "updated": 0,
        "deleted": 0,
        "skipped": 0,
        "folders_created": 0,
        "bytes_uploaded": 0,
    }
    state_data = None
    state_files = None
    try:
        if cfg["transcode_enabled"]:
            set_sync(
                phase="preparing",
                message="Updating the second library before syncing",
                current="",
                done=0,
                total=0,
                bytes_done=0,
                bytes_total=0,
            )
            transcode_lock.acquire()
            try:
                reconcile_locked(cfg, force=False, retry_failed=False, origin="sync")
            finally:
                transcode_lock.release()
            source_root = cfg["render_dir"]
            source_label = "second library"
        else:
            source_root = cfg["master_dir"]
            source_label = "master library"

        if not os.path.isdir(source_root):
            raise RuntimeError(f"Source library folder not found: {source_root}")

        set_sync(
            phase="listing",
            message="Reading the local library",
            current="",
            done=0,
            total=0,
            bytes_done=0,
            bytes_total=0,
        )
        local_files, local_dirs, skipped_invalid = walk_library(source_root)
        local_dirs = set(local_dirs)
        for rel in local_files:
            parts = rel.split("/")[:-1]
            for index in range(1, len(parts) + 1):
                local_dirs.add("/".join(parts[:index]))

        set_sync(phase="connecting", message=f"Connecting to {host}:{port}")
        device = Y2Device(host, port)
        device.login(code)

        storage_key = cfg["storage_key"]
        storages = device.list_storages()
        available = [s.get("key") for s in storages if isinstance(s, dict)]
        if storage_key not in available:
            names = ", ".join(str(name) for name in available if name)
            raise DeviceError(
                f"Storage '{storage_key}' is not available on the player "
                f"(available: {names or 'none'}). Check the destination storage in settings."
            )

        base_parts = split_remote_parts(cfg["remote_path"])
        base_path = "/" + "/".join(base_parts)
        set_sync(phase="listing", message="Reading folders on the player")
        remote_files, remote_dirs, base_exists = list_remote_tree(device, storage_key, base_parts)

        remote_map = {rel: "file" for rel in remote_files}
        for rel in remote_dirs:
            remote_map[rel] = "dir"
        desired_files = set(local_files)
        desired_dirs = set(local_dirs)
        desired_prefixes = set()
        for rel in desired_files | desired_dirs:
            parts = rel.split("/")
            for index in range(1, len(parts)):
                desired_prefixes.add("/".join(parts[:index]))

        # Decide what on the player is stale (files not in the library, conflicting types,
        # and whole folders that no longer exist locally).
        stale = []
        skip_prefixes = []
        for rel in sorted(remote_map, key=lambda value: (value.count("/"), value)):
            if any(rel.startswith(prefix + "/") for prefix in skip_prefixes):
                continue
            remote_type = remote_map[rel]
            desired_type = "file" if rel in desired_files else ("dir" if rel in desired_dirs else None)
            if desired_type == remote_type:
                continue
            if remote_type == "dir" and rel in desired_prefixes:
                continue
            stale.append((rel, remote_type))
            if remote_type == "dir":
                skip_prefixes.append(rel)

        removed_count = 0
        for rel, remote_type in stale:
            if remote_type == "file":
                removed_count += 1
            else:
                removed_count += 1 + sum(1 for other in remote_map if other.startswith(rel + "/"))

        state_data = read_sync_state()
        destination = {"storage": storage_key, "path": base_path}
        if state_data.get("destination") != destination:
            state_data = {"destination": destination, "files": {}}
        state_files = state_data.get("files") if isinstance(state_data.get("files"), dict) else {}
        state_data["files"] = state_files

        upload_jobs = []
        new_sigs = {}
        skipped_files = 0
        for rel in sorted(local_files):
            full = local_files[rel]
            try:
                info = os.stat(full)
            except OSError as exc:
                raise RuntimeError(f"Could not read {safe_text(rel)}: {safe_text(exc)}") from exc
            sig = {"size": info.st_size, "mtime_ns": info.st_mtime_ns}
            new_sigs[rel] = sig
            remote = remote_files.get(rel)
            if remote is not None and remote.get("size") == info.st_size:
                previous = state_files.get(rel)
                if previous is None:
                    skipped_files += 1
                    continue
                if (
                    isinstance(previous, dict)
                    and previous.get("size") == info.st_size
                    and previous.get("mtime_ns") == info.st_mtime_ns
                ):
                    skipped_files += 1
                    continue
            upload_jobs.append({
                "rel": rel,
                "full": full,
                "size": info.st_size,
                "existed": rel in remote_map,
            })
        summary["skipped"] = skipped_files

        if stale:
            set_sync(phase="deleting", message="Removing files no longer in the library", current="", done=0, total=len(stale))
            for index, (rel, _remote_type) in enumerate(stale, 1):
                set_sync(current=safe_text(rel), done=index - 1)
                full_path = "/" + "/".join(base_parts + rel.split("/"))
                device.delete(storage_key, full_path)
                set_sync(done=index)
            summary["deleted"] = removed_count

        # Ensure the destination folder and all local folders exist (top-down).
        full_dirs_to_create = []
        if base_parts and not base_exists:
            for index in range(1, len(base_parts) + 1):
                full_dirs_to_create.append("/" + "/".join(base_parts[:index]))
        missing_local_dirs = sorted(
            (rel for rel in desired_dirs if rel not in remote_dirs),
            key=lambda value: (value.count("/"), value),
        )
        for rel_dir in missing_local_dirs:
            full_dirs_to_create.append("/" + "/".join(base_parts + rel_dir.split("/")))
        seen_dirs = set()
        ordered_dirs = []
        for path in full_dirs_to_create:
            if path not in seen_dirs:
                seen_dirs.add(path)
                ordered_dirs.append(path)
        created_folders = 0
        if ordered_dirs:
            set_sync(phase="folders", message="Creating folders", current="", done=0, total=len(ordered_dirs))
            for index, path in enumerate(ordered_dirs, 1):
                set_sync(current=safe_text(path), done=index - 1)
                if device.make_folder(storage_key, path):
                    created_folders += 1
                set_sync(done=index)
        summary["folders_created"] = created_folders

        total_bytes = sum(job["size"] for job in upload_jobs)
        set_sync(
            phase="uploading",
            message="Uploading",
            current="",
            done=0,
            total=len(upload_jobs),
            bytes_done=0,
            bytes_total=total_bytes,
        )
        completed_bytes = 0
        for index, job in enumerate(upload_jobs, 1):
            rel = job["rel"]
            size = job["size"]
            set_sync(current=safe_text(rel), done=index - 1)
            full_path = "/" + "/".join(base_parts + rel.split("/"))

            def on_progress(sent, base_bytes=completed_bytes):
                set_sync(bytes_done=base_bytes + sent)

            device.upload(storage_key, full_path, job["full"], size, progress=on_progress)
            completed_bytes += size
            state_files[rel] = new_sigs[rel]
            if job["existed"]:
                summary["updated"] += 1
            else:
                summary["added"] += 1
            summary["bytes_uploaded"] += size
            set_sync(done=index, bytes_done=completed_bytes)
            if index % 10 == 0:
                write_sync_state(state_data)

        for rel, sig in new_sigs.items():
            state_files[rel] = sig
        state_data["destination"] = destination
        state_data["files"] = {rel: new_sigs[rel] for rel in local_files}
        write_sync_state(state_data)

        if skipped_invalid:
            sample = ", ".join(skipped_invalid[:3])
            log_event(
                "sync",
                f"Skipped {len(skipped_invalid)} file(s) with names the player can't store (e.g. {sample})",
                "warning",
            )

        summary.update({
            "ok": True,
            "time": time.time(),
            "duration": round(time.time() - started, 2),
            "source": source_label,
            "destination": f"{storage_key}:{base_path}",
            "error": None,
        })
        set_sync(running=False, phase="done", current="", message="", last=summary)
        parts = []
        if summary["added"]:
            parts.append(f"{summary['added']} added")
        if summary["updated"]:
            parts.append(f"{summary['updated']} updated")
        if summary["deleted"]:
            parts.append(f"{summary['deleted']} removed")
        if summary["skipped"]:
            parts.append(f"{summary['skipped']} unchanged")
        if summary["folders_created"]:
            parts.append(f"{summary['folders_created']} folders created")
        uploaded = f" ({format_bytes(summary['bytes_uploaded'])} uploaded)" if summary["bytes_uploaded"] else ""
        detail = ", ".join(parts) if parts else "nothing to do"
        log_event("sync", f"Sync complete from {source_label} → {storage_key}:{base_path}: {detail}{uploaded}")

    except Exception as exc:
        message = safe_text(str(exc) or exc.__class__.__name__)
        try:
            if state_data is not None and state_files is not None:
                state_data["files"] = state_files
                write_sync_state(state_data)
        except Exception:
            pass
        summary.update({
            "ok": False,
            "time": time.time(),
            "duration": round(time.time() - started, 2),
            "destination": f"{cfg['storage_key']}:{cfg['remote_path']}",
            "error": message,
        })
        set_sync(running=False, phase="error", current="", message="", last=summary)
        log_event("sync", f"Sync failed: {message}", "error")


def start_sync(host: str, port: int, code: str) -> None:
    with status_lock:
        if sync_status["running"]:
            raise BusyError("A sync is already running; wait for it to finish")
        sync_status.update({
            "running": True,
            "phase": "starting",
            "current": "",
            "message": "Starting sync",
            "done": 0,
            "total": 0,
            "bytes_done": 0,
            "bytes_total": 0,
        })
    try:
        thread = threading.Thread(target=sync_worker, args=(host, port, code), name="sync", daemon=True)
        thread.start()
    except Exception:
        with status_lock:
            sync_status.update(running=False, phase="idle", message="")
        raise


# ---------------------------------------------------------------------------
# Web UI / API server
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "Y2LibrarySync/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, data) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _read_json_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("Invalid Content-Length")
        if length < 0 or length > 1024 * 1024:
            raise ValueError("Request body is too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("Invalid JSON body")
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path in ("/", "/index.html"):
                try:
                    body = (STATIC_DIR / "index.html").read_bytes()
                except OSError as exc:
                    log_event("server", f"Could not read the web UI file: {exc}", "error")
                    self._send_json(500, {"error": "Web UI file is missing"})
                    return
                self._send_bytes(200, body, "text/html; charset=utf-8")
            elif path == "/api/config":
                self._send_json(200, get_config())
            elif path == "/api/status":
                self._send_json(200, status_snapshot())
            elif path == "/favicon.ico":
                self._send_bytes(200, b"", "image/x-icon")
            else:
                self._send_json(404, {"error": "Not found"})
        except Exception as exc:
            log_event("server", f"Request failed: {safe_text(exc)}", "error")
            self._send_json(500, {"error": "Internal server error"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            payload = self._read_json_body()
            if path == "/api/config":
                saved = update_config(payload)
                self._send_json(200, saved)
            elif path == "/api/scan":
                started = start_scan()
                self._send_json(200, {"started": started})
            elif path == "/api/sync":
                address = payload.get("address", "")
                code = payload.get("code", "")
                host, port = parse_device_address(address)
                if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code.strip()):
                    raise ValueError("Enter the 6-digit Wi-Fi Share code shown on the player")
                code = code.strip()
                # Remember the address, never the share code.
                cfg = get_config()
                cfg["device_address"] = address.strip()
                normalized = normalize_config(cfg)
                store_config(normalized, wake=False, write_log=False)
                start_sync(host, port, code)
                self._send_json(200, {"started": True})
            else:
                self._send_json(404, {"error": "Not found"})
        except ValueError as exc:
            self._send_json(400, {"error": safe_text(exc)})
        except BusyError as exc:
            self._send_json(409, {"error": safe_text(exc)})
        except Exception as exc:
            log_event("server", f"Request failed: {safe_text(exc)}", "error")
            self._send_json(500, {"error": "Internal server error"})


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    watcher = threading.Thread(target=watcher_loop, name="watcher", daemon=True)
    watcher.start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log_event("server", f"Y2 Library Sync listening on http://0.0.0.0:{PORT} (data folder: {DATA_DIR})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        watcher_wake.set()
        server.server_close()


if __name__ == "__main__":
    main()
