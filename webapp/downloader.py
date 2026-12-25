# -*- coding: utf-8 -*-
"""HTTP-завантаження з докачуванням (Range), паузою і скасуванням."""
import gzip
import os
import time
import urllib.error
import urllib.request

import hdrezka as hz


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
