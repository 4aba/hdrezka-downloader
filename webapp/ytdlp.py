# -*- coding: utf-8 -*-
"""Обгортка yt-dlp: URL YouTube, метадані, пошук, команда завантаження, автооновлення."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,128}$")
PLAYLIST_MAX = 200
PROGRESS_PREFIX = "YTDLP-PROGRESS|"
PROGRESS_TEMPLATE = (
    "download:" + PROGRESS_PREFIX
    + "%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
    + "%(progress.total_bytes_estimate)s|%(progress.speed)s"
)

BIN_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp"
SHA256SUMS_URL = (
    "https://github.com/yt-dlp/yt-dlp/releases/latest/download/SHA2-256SUMS"
)
UPDATE_INTERVAL = 24 * 3600

CODEC_LABELS = {"av1": "AV1", "hevc": "HEVC", "vp9": "VP9", "h264": "H.264"}
CODEC_FILTERS = {
    "av1": "[vcodec^=av01]",
    "hevc": "[vcodec~='^(hev1|hvc1|hevc)']",
    "vp9": "[vcodec~='^(vp9|vp09)']",
    "h264": "[vcodec~='^avc']",
}
DEFAULT_CODEC_ORDER = ["av1", "hevc", "vp9", "h264"]

_YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com",
}

_DATA_DIR = None


def configure(data_dir):
    """Запам'ятовує теку даних, звідки береться оновлений бінарник."""
    global _DATA_DIR
    _DATA_DIR = os.path.abspath(data_dir) if data_dir else None


def canonical_url(value):
    """Канонічний URL окремого відео YouTube або None."""
    text = str(value or "").strip()
    if not re.match(r"^https?://", text, re.I):
        return None
    parsed = urllib.parse.urlsplit(text)
    host = (parsed.hostname or "").lower()
    if host not in _YOUTUBE_HOSTS:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    vid = None
    if host == "youtu.be":
        vid = parts[0] if parts else None
    elif len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
        vid = parts[1]
    elif parts[:1] == ["watch"]:
        match = re.match(r"^/watch/?$", parsed.path)
        if match:
            vid = (urllib.parse.parse_qs(parsed.query).get("v") or [None])[0]
    if vid and VIDEO_ID_RE.match(vid):
        return "https://www.youtube.com/watch?v=" + vid
    return None


def canonical_playlist_url(value):
    """Канонічний URL плейлиста YouTube (/playlist?list=...) або None."""
    text = str(value or "").strip()
    if not re.match(r"^https?://", text, re.I):
        return None
    parsed = urllib.parse.urlsplit(text)
    host = (parsed.hostname or "").lower()
    if host not in _YOUTUBE_HOSTS:
        return None
    if parsed.path.rstrip("/") != "/playlist":
        return None
    list_id = (urllib.parse.parse_qs(parsed.query).get("list") or [""])[0].strip()
    if not list_id or not PLAYLIST_ID_RE.match(list_id):
        return None
    return "https://www.youtube.com/playlist?list=" + list_id


def is_youtube_url(value):
    text = str(value or "").strip()
    if not re.match(r"^https?://", text, re.I):
        return False
    host = (urllib.parse.urlsplit(text).hostname or "").lower()
    return host in _YOUTUBE_HOSTS or host.endswith(".youtube.com")


def bin_path():
    env = os.environ.get("YTDLP_BIN")
    if env:
        return env
    if _DATA_DIR:
        candidate = os.path.join(_DATA_DIR, "bin", "yt-dlp")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("yt-dlp") or "yt-dlp"


def runtime_args():
    """Node не вмикається в yt-dlp типово; Deno — так."""
    if shutil.which("deno"):
        return []
    if shutil.which("node"):
        return ["--js-runtimes", "node"]
    return []


def format_duration(seconds):
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%d:%02d:%02d" % (h, m, s)
    return "%d:%02d" % (m, s)


def codec_kind(vcodec):
    text = str(vcodec or "").strip().lower()
    if not text or text == "none":
        return None
    if text.startswith("av01"):
        return "av1"
    if text.startswith(("hev1", "hvc1", "hevc")):
        return "hevc"
    if text.startswith(("vp9", "vp09")):
        return "vp9"
    if text.startswith("avc"):
        return "h264"
    return None


def validate_codec(codec):
    if codec in (None, ""):
        return None
    name = str(codec).strip().lower()
    if name not in CODEC_FILTERS:
        raise ValueError("Невідомий кодек: %s" % codec)
    return name


def normalize_codec_order(order):
    if order is None:
        return list(DEFAULT_CODEC_ORDER)
    if not isinstance(order, (list, tuple)):
        raise ValueError("Порядок кодеків має бути списком")
    result = []
    for raw in order:
        name = str(raw or "").strip().lower()
        if name not in CODEC_FILTERS:
            raise ValueError("Невідомий кодек: %s" % raw)
        if name not in result:
            result.append(name)
    return result or list(DEFAULT_CODEC_ORDER)


def format_selector(quality, codec=None, codec_order=None):
    text = str(quality or "best").strip() or "best"
    height = None
    if text != "best":
        match = re.match(r"^(\d{3,4})p$", text)
        if not match:
            raise ValueError("Некоректна якість: %s" % text)
        height = int(match.group(1))
    preferred = validate_codec(codec)
    if preferred is None and codec_order is None:
        if height is None:
            return "bv*+ba/b"
        return "bv*[height<=%d]+ba/b[height<=%d]" % (height, height)
    order = normalize_codec_order(codec_order)
    if preferred:
        order = [preferred] + [c for c in order if c != preferred]
    hfilter = "" if height is None else "[height<=%d]" % height
    parts = ["bv*%s%s+ba" % (hfilter, CODEC_FILTERS[c]) for c in order]
    if height is None:
        parts.extend(["bv*+ba", "b"])
    else:
        parts.extend(["bv*%s+ba" % hfilter, "b%s" % hfilter])
    return "/".join(parts)


def subtitle_args(subs):
    codes = [str(code).strip() for code in (subs or []) if str(code).strip()]
    if not codes:
        return []
    return [
        "--write-subs",
        "--sub-langs", ",".join(codes),
        "--sub-format", "vtt/srt/best",
        "--convert-subs", "vtt",
    ]


def _run_json_cmd(extra_args, timeout):
    cmd = [bin_path(), *extra_args]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError("yt-dlp не встановлено (потрібен для YouTube)")
    except subprocess.TimeoutExpired:
        raise RuntimeError("yt-dlp не відповів вчасно")
    if proc.returncode != 0:
        text = (proc.stderr or proc.stdout or "").strip()
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        raise RuntimeError("yt-dlp: %s" % (lines[-1] if lines else "помилка"))
    return proc.stdout


def get_info(url, timeout=90):
    args = ["--dump-single-json", "--skip-download", "--no-playlist",
            *runtime_args(), url]
    raw = _run_json_cmd(args, timeout)
    try:
        info = json.loads(raw)
    except ValueError:
        raise RuntimeError("yt-dlp повернув некоректні метадані")
    if not isinstance(info, dict):
        raise RuntimeError("yt-dlp повернув некоректні метадані")
    return info


def get_playlist(url, limit=PLAYLIST_MAX, timeout=90):
    """Плоский список відео плейлиста без завантаження."""
    args = ["--flat-playlist", "--dump-single-json", "--skip-download",
            "--playlist-end", str(limit), *runtime_args(), url]
    raw = _run_json_cmd(args, timeout)
    try:
        info = json.loads(raw)
    except ValueError:
        raise RuntimeError("yt-dlp повернув некоректні дані плейлиста")
    if not isinstance(info, dict):
        raise RuntimeError("yt-dlp повернув некоректні дані плейлиста")
    return info


def search(query, limit=20, timeout=90):
    args = ["--flat-playlist", "--dump-json", "--skip-download",
            *runtime_args(), "ytsearch%d:%s" % (limit, query)]
    raw = _run_json_cmd(args, timeout)
    entries = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


def download_cmd(job, work_dir):
    out_template = os.path.join(work_dir, "media.%(ext)s")
    return [
        bin_path(),
        "--newline",
        "--continue",
        "--no-playlist",
        "--merge-output-format", "mp4",
        "-f", format_selector(
            job.get("quality") or "best",
            codec=job.get("codec"),
            codec_order=job.get("codec_order")),
        "-o", out_template,
        "--progress-template", PROGRESS_TEMPLATE,
        # Вирізати сегменти SponsorBlock (реклама, інтро/аутро тощо; без filler).
        "--sponsorblock-remove", "default",
        *runtime_args(),
        *subtitle_args(job.get("subs") or []),
        job["source_url"],
    ]


# --------------------------------------------------------------------------
# Автооновлення бінарника yt-dlp у <data>/bin/yt-dlp
# --------------------------------------------------------------------------

def _urlopen(url, timeout=60):
    req = urllib.request.Request(
        url, headers={"User-Agent": "hdrezka-downloader"})
    return urllib.request.urlopen(req, timeout=timeout)


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _expected_sha256():
    with _urlopen(SHA256SUMS_URL, timeout=30) as resp:
        text = resp.read().decode("utf-8", "replace")
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1] == "yt-dlp":
            value = parts[0].strip().lower()
            if re.match(r"^[0-9a-f]{64}$", value):
                return value
    raise RuntimeError("У SHA2-256SUMS немає рядка для yt-dlp")


def update_binary(data_dir):
    """Перевіряє SHA-256 останнього релізу й атомарно оновлює <data>/bin/yt-dlp."""
    target = os.path.join(os.path.abspath(data_dir), "bin", "yt-dlp")
    expected = _expected_sha256()
    if os.path.isfile(target):
        try:
            if _sha256_file(target) == expected:
                return {"updated": False, "path": target, "sha256": expected}
        except OSError:
            pass
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = "%s.tmp.%d" % (target, os.getpid())
    digest = hashlib.sha256()
    try:
        with _urlopen(BIN_URL, timeout=120) as resp, open(tmp, "wb") as out:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                out.write(chunk)
        actual = digest.hexdigest()
        if actual != expected:
            raise RuntimeError(
                "SHA-256 yt-dlp не збігається (очікував %s, отримав %s)" % (
                    expected[:12], actual[:12]))
        os.chmod(tmp, 0o755)
        os.replace(tmp, target)
        return {"updated": True, "path": target, "sha256": expected}
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def updater_loop(data_dir, interval=UPDATE_INTERVAL, log=print):
    while True:
        try:
            result = update_binary(data_dir)
            if result.get("updated"):
                log("[yt-dlp] бінарник оновлено (%s)" % result["sha256"][:12])
            else:
                log("[yt-dlp] бінарник актуальний (%s)" % result["sha256"][:12])
        except Exception as e:
            log("[yt-dlp] автооновлення не вдалося: %s" % e)
        time.sleep(interval)


def start_updater(data_dir, interval=UPDATE_INTERVAL):
    thread = threading.Thread(
        target=updater_loop, args=(data_dir, interval),
        name="ytdlp-updater", daemon=True)
    thread.start()
    return thread
