# -*- coding: utf-8 -*-
"""HTTP-завантаження з докачуванням (Range), паузою і скасуванням."""
import gzip
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request

import hdrezka as hz
from . import ytdlp


class DownloadPaused(Exception):
    pass


class DownloadCanceled(Exception):
    pass


def _check(pause_event, cancel_event):
    if cancel_event.is_set():
        raise DownloadCanceled()
    if pause_event.is_set():
        raise DownloadPaused()


def _sleep_check(seconds, pause_event, cancel_event):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _check(pause_event, cancel_event)
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))


def download_job(job, dest_path, progress, pause_event, cancel_event, retries=5):
    urls = job["urls"]
    part = dest_path + ".part"
    headers = {"User-Agent": hz.UA}
    referer = job.get("referer") or ""
    if referer:
        headers["Referer"] = referer
    opener = job["opener"]
    last_err = None
    for attempt in range(retries):
        for url in urls:
            _check(pause_event, cancel_event)
            try:
                _download_once(url, part, dest_path, headers, opener,
                               progress, pause_event, cancel_event)
                return
            except (DownloadPaused, DownloadCanceled):
                raise
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code in (401, 403, 404, 410) and len(urls) > 1:
                    continue
            except Exception as e:
                last_err = e
        if attempt + 1 < retries:
            _sleep_check(min(2 ** attempt, 8), pause_event, cancel_event)
    raise RuntimeError("Не вдалося завантажити: %s" % last_err)


def _download_once(url, part, dest_path, base_headers, opener,
                   progress, pause_event, cancel_event):
    offset = os.path.getsize(part) if os.path.exists(part) else 0
    headers = dict(base_headers)
    if offset:
        headers["Range"] = "bytes=%d-" % offset
    req = urllib.request.Request(url, headers=headers)
    with opener(req) as resp:
        status = getattr(resp, "status", None) or resp.getcode()
        if offset and status == 200:
            offset = 0  # сервер проігнорував Range — починаємо з нуля
            mode = "wb"
        elif offset and status == 206:
            mode = "ab"
        else:
            mode = "wb" if offset == 0 else "ab"
        total = None
        content_range = resp.headers.get("Content-Range") or ""
        if "/" in content_range:
            tail = content_range.rsplit("/", 1)[1]
            if tail.isdigit():
                total = int(tail)
        if total is None:
            length = resp.headers.get("Content-Length") or ""
            if length.isdigit():
                total = offset + int(length)
        done = offset
        last_done = done
        last_time = time.monotonic()
        last_emit = 0.0
        speed = 0.0
        progress(done, total, 0.0)
        with open(part, mode) as f:
            while True:
                _check(pause_event, cancel_event)
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                now = time.monotonic()
                if now - last_emit >= 0.4:
                    speed = (done - last_done) / max(now - last_time, 0.001)
                    last_time, last_done = now, done
                    last_emit = now
                    progress(done, total, speed)
                _check(pause_event, cancel_event)
        if total is not None and done < total:
            raise IOError("з'єднання обірвалось на %s з %s байт" % (done, total))
        if done == 0:
            raise IOError("отримано 0 байт")
        progress(done, total or done, 0.0)
        os.replace(part, dest_path)


def run_job(job, dest_path, progress, pause_event, cancel_event):
    """Запускає потрібний завантажувач; повертає фактичний шлях файлу."""
    if job.get("kind") == "ytdlp":
        return download_ytdlp(job, dest_path, progress, pause_event,
                              cancel_event)
    download_job(job, dest_path, progress, pause_event, cancel_event)
    return dest_path


def _num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < 0:
        return None
    return number


def apply_ytdlp_progress(line, progress):
    if not line.startswith(ytdlp.PROGRESS_PREFIX):
        return False
    parts = line[len(ytdlp.PROGRESS_PREFIX):].split("|")
    if len(parts) < 4:
        return False
    done = _num(parts[0])
    if done is None:
        return False
    total = _num(parts[1])
    if not total:
        total = _num(parts[2])
    speed = _num(parts[3]) or 0.0
    progress(done, total, speed)
    return True


def _terminate_process(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass


_SUB_EXTS = {".vtt", ".srt", ".ass", ".ssa", ".ttml", ".lrc"}


def _pick_media_file(work_dir):
    best_name = None
    best_size = -1
    for name in os.listdir(work_dir):
        path = os.path.join(work_dir, name)
        if not os.path.isfile(path):
            continue
        if name.endswith(".part") or name.endswith(".ytdl"):
            continue
        if os.path.splitext(name)[1].lower() in _SUB_EXTS:
            continue
        size = os.path.getsize(path)
        if size > best_size:
            best_name, best_size = name, size
    return best_name


def _move_ytdlp_subtitles(work_dir, base_dest):
    for name in os.listdir(work_dir):
        path = os.path.join(work_dir, name)
        if not os.path.isfile(path):
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext not in _SUB_EXTS:
            continue
        stem = os.path.splitext(name)[0]
        lang = stem[5:] if stem.startswith("media.") else stem
        lang = re.sub(r"[^A-Za-z0-9_-]", "_", lang).strip("_")
        if not lang:
            continue
        os.replace(path, "%s.%s%s" % (base_dest, lang, ext))


def download_ytdlp(job, dest_path, progress, pause_event, cancel_event,
                   retries=2):
    last_err = None
    for attempt in range(retries):
        try:
            return _download_ytdlp_once(
                job, dest_path, progress, pause_event, cancel_event)
        except (DownloadPaused, DownloadCanceled):
            raise
        except RuntimeError as e:
            last_err = e
            if attempt + 1 >= retries or "403" not in str(e):
                raise
            _sleep_check(1.5, pause_event, cancel_event)
            progress(0, None, 0.0)
    raise last_err


def _download_ytdlp_once(job, dest_path, progress, pause_event, cancel_event):
    work_dir = dest_path + ".ytdlp"
    os.makedirs(work_dir, exist_ok=True)
    cmd = ytdlp.download_cmd(job, work_dir)
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            start_new_session=True)
    except OSError as e:
        raise RuntimeError("Не вдалося запустити yt-dlp: %s" % e)
    lines = queue.Queue()

    def _reader():
        try:
            for raw_line in proc.stdout:
                lines.put(raw_line.rstrip("\r\n"))
        finally:
            lines.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    tail = []
    progress(0, None, 0.0)
    try:
        finished = False
        while not finished:
            if cancel_event.is_set() or pause_event.is_set():
                _terminate_process(proc)
                if cancel_event.is_set():
                    raise DownloadCanceled()
                raise DownloadPaused()
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                finished = True
                break
            if apply_ytdlp_progress(line, progress):
                continue
            if line.strip():
                tail.append(line.strip())
                if len(tail) > 20:
                    tail.pop(0)
        rc = proc.wait()
        if cancel_event.is_set():
            raise DownloadCanceled()
        if pause_event.is_set():
            raise DownloadPaused()
        if rc != 0:
            raise RuntimeError("yt-dlp: %s" % (
                tail[-1] if tail else "код виходу %d" % rc))
        final_name = _pick_media_file(work_dir)
        if not final_name:
            raise RuntimeError("yt-dlp не створив відеофайл")
        actual_ext = os.path.splitext(final_name)[1].lower() or ".mp4"
        base_dest = os.path.splitext(dest_path)[0]
        final_path = base_dest + actual_ext
        if final_path != dest_path and os.path.exists(final_path):
            n = 2
            while os.path.exists("%s (%d)%s" % (base_dest, n, actual_ext)):
                n += 1
            final_path = "%s (%d)%s" % (base_dest, n, actual_ext)
        os.replace(os.path.join(work_dir, final_name), final_path)
        _move_ytdlp_subtitles(work_dir, os.path.splitext(final_path)[0])
        shutil.rmtree(work_dir, ignore_errors=True)
        size = os.path.getsize(final_path)
        progress(size, size, 0.0)
        return final_path
    finally:
        if proc.poll() is None:
            _terminate_process(proc)
        if proc.stdout:
            proc.stdout.close()


def download_subtitle_file(opener, url, referer, dest_path):
    if os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
        return False
    headers = {"User-Agent": hz.UA}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with opener(req) as resp:
        data = resp.read()
        if (resp.headers.get("Content-Encoding") or "").lower() == "gzip" or \
                data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
    if not data:
        raise RuntimeError("порожній файл субтитрів")
    tmp = dest_path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dest_path)
    return True
