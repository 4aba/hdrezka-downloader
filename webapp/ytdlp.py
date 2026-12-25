# -*- coding: utf-8 -*-
"""Обгортка yt-dlp: URL YouTube, метадані, пошук і команда завантаження."""
import json
import os
import re
import shutil
import subprocess
import urllib.parse

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PROGRESS_PREFIX = "YTDLP-PROGRESS|"
PROGRESS_TEMPLATE = (
    "download:" + PROGRESS_PREFIX
    + "%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
    + "%(progress.total_bytes_estimate)s|%(progress.speed)s"
)

_YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com",
}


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


def is_youtube_url(value):
    text = str(value or "").strip()
    if not re.match(r"^https?://", text, re.I):
        return False
    host = (urllib.parse.urlsplit(text).hostname or "").lower()
    return host in _YOUTUBE_HOSTS or host.endswith(".youtube.com")


def bin_path():
    return os.environ.get("YTDLP_BIN") or shutil.which("yt-dlp") or "yt-dlp"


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


def format_selector(quality):
    text = str(quality or "best").strip() or "best"
    if text == "best":
        return "bv*+ba/b"
    match = re.match(r"^(\d{3,4})p$", text)
    if not match:
        raise ValueError("Некоректна якість: %s" % text)
    height = int(match.group(1))
    return "bv*[height<=%d]+ba/b[height<=%d]" % (height, height)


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
        "-f", format_selector(job.get("quality") or "best"),
        "-o", out_template,
        "--progress-template", PROGRESS_TEMPLATE,
        *runtime_args(),
        *subtitle_args(job.get("subs") or []),
        job["source_url"],
    ]
