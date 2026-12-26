# -*- coding: utf-8 -*-
"""HTTP-сервер і API веб-інтерфейсу HDrezka Downloader."""
import argparse
import json
import mimetypes
import os
import re
import sys
import traceback
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import providers, tasks, ytdlp

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
MAX_BODY = 1024 * 1024
VIDEO_EXTS = {".mp4", ".m4v", ".webm", ".mkv", ".mov", ".avi", ".ogv", ".ts"}


def is_video_task(task):
    if task.get("status") != "done":
        return False
    rel = task.get("dest_rel") or ""
    ext = os.path.splitext(rel)[1].lower()
    if ext in VIDEO_EXTS:
        return True
    mime = mimetypes.guess_type(rel)[0] or ""
    return mime.startswith("video/")


def parse_range(header, size):
    match = re.match(r"bytes=(\d*)-(\d*)$", (header or "").strip())
    if not match or (not match.group(1) and not match.group(2)):
        raise ValueError("bad range")
    if not match.group(1):
        suffix = int(match.group(2))
        if suffix <= 0:
            raise ValueError("bad range")
        start = max(0, size - suffix)
        end = size - 1
    else:
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else size - 1
    if start >= size or end < start:
        raise ValueError("bad range")
    return start, min(end, size - 1)


def _make_handler(manager):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            if self.command != "GET":
                sys.stderr.write("[%s] %s\n" % (
                    self.log_date_time_string(), fmt % args))

        # ---- відповіді ----

        def _send_json(self, payload, status=200):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_error_json(self, status, message):
            self._send_json({"error": message}, status)

        def _read_json(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ValueError("Некоректний Content-Length")
            if length > MAX_BODY:
                raise ValueError("Занадто великий запит")
            raw = self.rfile.read(length) if length > 0 else b""
            if not raw:
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise ValueError("Некоректний JSON")
            if not isinstance(data, dict):
                raise ValueError("Очікувався JSON-об'єкт")
            return data

        def _serve_static(self, relative):
            rel = relative.replace("\\", "/").lstrip("/")
            if not rel:
                rel = "index.html"
            parts = [p for p in rel.split("/") if p not in ("", ".")]
            if any(p == ".." for p in parts):
                self._send_error_json(404, "Не знайдено")
                return
            path = os.path.abspath(os.path.join(STATIC_DIR, *parts))
            if not path.startswith(STATIC_DIR + os.sep) or not os.path.isfile(path):
                self._send_error_json(404, "Не знайдено")
                return
            with open(path, "rb") as f:
                data = f.read()
            ext = os.path.splitext(path)[1].lower()
            mime = {
                ".html": "text/html; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".svg": "image/svg+xml",
            }.get(ext, "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _serve_file(self, task_id):
            task = manager.get_task(task_id)
            path = manager.file_path(task_id)
            if not path:
                self._send_error_json(404, "Файл не знайдено")
                return
            size = os.path.getsize(path)
            mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
            filename = os.path.basename(task.get("dest_rel") or path)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            disposition = "attachment" if query.get("download") == ["1"] else "inline"
            range_header = self.headers.get("Range")
            status = 200
            start, end = 0, max(0, size - 1)
            if range_header:
                try:
                    start, end = parse_range(range_header, size)
                    status = 206
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            length = 0 if size == 0 else end - start + 1
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            quoted = urllib.parse.quote(filename)
            self.send_header("Content-Disposition",
                             "%s; filename*=UTF-8''%s" % (disposition, quoted))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD" or length == 0:
                return
            try:
                with open(path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(256 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        # ---- маршрутизація ----

        def _dispatch(self, method):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            try:
                if method == "GET":
                    if path == "/":
                        self._serve_static("index.html")
                        return
                    if path in ("/app.js", "/style.css"):
                        self._serve_static(path.lstrip("/"))
                        return
                    if path == "/favicon.ico":
                        self.send_response(204)
                        self.end_headers()
                        return
                    if path == "/api/health":
                        self._send_json({"ok": True})
                        return
                    if path == "/api/settings":
                        self._send_json({"settings": self.server.settings_store.public()})
                        return
                    if path == "/api/tasks":
                        items = []
                        for task in self.server.task_manager.list_tasks():
                            item = dict(task)
                            item["is_video"] = is_video_task(task)
                            items.append(item)
                        self._send_json({"tasks": items})
                        return
                    match = re.match(r"^/api/tasks/([^/]+)/file$", path)
                    if match:
                        self._serve_file(match.group(1))
                        return
                    self._send_error_json(404, "Не знайдено")
                    return
                if method == "HEAD":
                    match = re.match(r"^/api/tasks/([^/]+)/file$", path)
                    if match:
                        self._serve_file(match.group(1))
                        return
                    self._send_error_json(404, "Не знайдено")
                    return
                if method == "POST":
                    body = self._read_json()
                    if path == "/api/settings":
                        public = self.server.settings_store.update(body)
                        self._send_json({"settings": public})
                        return
                    if path == "/api/settings/test":
                        if body.get("provider") == "filmix":
                            result = providers.test_filmix_mirror(body.get("mirror"))
                        else:
                            result = providers.test_mirror(body.get("mirror"))
                        self._send_json(result)
                        return
                    if path == "/api/settings/check-dir":
                        result = providers.check_download_dir(body.get("path"))
                        self._send_json(result)
                        return
                    if path == "/api/settings/create-dir":
                        result = providers.create_download_dir(body.get("path"))
                        self._send_json(result)
                        return
                    if path == "/api/probe":
                        result = providers.probe_url(body.get("url"))
                        self._send_json(result)
                        return
                    if path in ("/api/resolve", "/api/stream", "/api/tasks"):
                        settings = self.server.settings_store.get()
                        if path == "/api/resolve":
                            name = body.get("provider") or "hdrezka"
                            if name == "auto":
                                detected = providers.detect_provider(
                                    body.get("query"), settings)
                                if not detected:
                                    self._send_json({
                                        "kind": "unknown",
                                        "query": body.get("query") or "",
                                    })
                                    return
                                provider = providers.get_provider(detected)
                                result = provider.resolve(settings, body)
                                if isinstance(result, dict):
                                    result["provider"] = detected
                                self._send_json(result)
                                return
                            provider = providers.get_provider(name)
                            self._send_json(provider.resolve(settings, body))
                            return
                        provider = providers.get_provider(
                            body.get("provider") or "hdrezka")
                        if path == "/api/stream":
                            self._send_json(provider.stream(settings, body))
                            return
                        metas = provider.build_tasks(settings, body)
                        created = self.server.task_manager.add_tasks(metas)
                        self._send_json({"tasks": created}, 201)
                        return
                    match = re.match(r"^/api/tasks/([^/]+)/(pause|resume)$", path)
                    if match:
                        task_id, action = match.group(1), match.group(2)
                        if action == "pause":
                            self.server.task_manager.pause_task(task_id)
                        else:
                            self.server.task_manager.resume_task(task_id)
                        self._send_json({"ok": True})
                        return
                    self._send_error_json(404, "Не знайдено")
                    return
                if method == "DELETE":
                    match = re.match(r"^/api/tasks/([^/]+)$", path)
                    if match:
                        query = urllib.parse.parse_qs(parsed.query)
                        delete_file = (query.get("delete_file") or [""])[0].lower() in (
                            "1", "true", "yes")
                        self.server.task_manager.remove_task(
                            match.group(1), delete_file=delete_file)
                        self._send_json({"ok": True})
                        return
                    self._send_error_json(404, "Не знайдено")
                    return
                self._send_error_json(405, "Метод не підтримується")
            except KeyError as e:
                self._send_error_json(404, str(e.args[0]) if e.args else "Не знайдено")
            except (ValueError, RuntimeError) as e:
                self._send_error_json(400, str(e))
            except urllib.error.URLError as e:
                self._send_error_json(502, "Помилка мережі: %s" % e)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                traceback.print_exc()
                self._send_error_json(500, "Внутрішня помилка: %s" % e)

        def do_GET(self):
            self._dispatch("GET")

        def do_HEAD(self):
            self._dispatch("HEAD")

        def do_POST(self):
            self._dispatch("POST")

        def do_DELETE(self):
            self._dispatch("DELETE")

    return Handler


class AppServer(ThreadingHTTPServer):
    daemon_threads = True


def make_server(host, port, manager, settings_store):
    handler = _make_handler(manager)
    server = AppServer((host, port), handler)
    server.task_manager = manager
    server.settings_store = settings_store
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description="Веб-інтерфейс HDrezka Downloader")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    parser.add_argument("--downloads", default=os.environ.get("DOWNLOADS_DIR", "downloads"))
    parser.add_argument("--data", default=os.environ.get("DATA_DIR", "data"))
    args = parser.parse_args(argv)
    ytdlp.configure(args.data)
    ytdlp.start_updater(args.data)
    settings_store = providers.SettingsStore(
        args.data, default_download_dir=os.path.abspath(args.downloads))
    manager = tasks.TaskManager(args.downloads, args.data, settings_store)
    server = make_server(args.host, args.port, manager, settings_store)
    shown_host = "localhost" if args.host in ("0.0.0.0", "::") else args.host
    print("HDrezka web UI: http://%s:%d/  (тека: %s)" % (
        shown_host, args.port, os.path.abspath(args.downloads)), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        manager.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
