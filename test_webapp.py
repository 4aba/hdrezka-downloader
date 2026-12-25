#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тести веб-версії HDrezka Downloader (stdlib unittest)."""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from webapp import downloader, providers, server, tasks


class ProviderHelpersTests(unittest.TestCase):
    def test_translation_sort_ua_ru_alpha(self):
        translators = [
            {"name": "HDrezka Studio"},
            {"name": "Дубляж"},
            {"name": "Русский"},
            {"name": "Українська"},
            {"name": "LostFilm"},
            {"name": "Русский (Кубик)"},
        ]
        names = [t["name"] for t in providers.sorted_translations(translators)]
        self.assertEqual(names[0], "Українська")
        self.assertEqual(names[1:3], ["Русский", "Русский (Кубик)"])
        self.assertEqual(names[3:], ["HDrezka Studio", "LostFilm", "Дубляж"])

    def test_episode_selection(self):
        seasons = {
            1: {"name": "Сезон 1", "episodes": {1: "Еп1", 2: "Еп2", 3: "Еп3"}},
            2: {"name": "Сезон 2", "episodes": {1: "Еп1", 3: "Еп3"}},
        }
        everything = providers.select_episode_pairs(seasons)
        self.assertEqual([(s, e) for s, e, _ in everything],
                         [(1, 1), (1, 2), (1, 3), (2, 1), (2, 3)])
        self.assertEqual(
            [(s, e) for s, e, _ in providers.select_episode_pairs(seasons, "1", "1-2")],
            [(1, 1), (1, 2)])
        self.assertEqual(
            [(s, e) for s, e, _ in providers.select_episode_pairs(seasons, "all", "3")],
            [(1, 3), (2, 3)])
        with self.assertRaises(RuntimeError):
            providers.select_episode_pairs(seasons, "9", "all")
        with self.assertRaises(RuntimeError):
            providers.select_episode_pairs(seasons, "1", "9")
        with self.assertRaises(ValueError):
            providers.select_episode_pairs(seasons, "1", "a-b")
        with self.assertRaises(RuntimeError):
            providers.select_episode_pairs({})

    def test_safe_join(self):
        base = tempfile.mkdtemp()
        try:
            self.assertEqual(tasks.safe_join(base, "a/b.mp4"),
                             os.path.join(os.path.abspath(base), "a", "b.mp4"))
            for bad in ("../x", "a/../../x", "", "/", ".."):
                with self.assertRaises(ValueError):
                    tasks.safe_join(base, bad)
        finally:
            shutil.rmtree(base)

    def test_direct_provider_validates_url(self):
        provider = providers.DirectProvider()
        with self.assertRaises(ValueError):
            provider.build_tasks({}, {"url": "ftp://example.com/a.mp4"})


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_update_masks_password_and_handles_login_change(self):
        store = providers.SettingsStore(self.tmp, env={})
        public = store.public()["hdrezka"]
        self.assertEqual(public["mirror"], "https://hdrezka.me")
        self.assertFalse(public["has_password"])

        public = store.update({"hdrezka": {
            "mirror": "https://hdrezka.me/", "login": "user@example.com",
            "password": "secret"}})
        hd = public["hdrezka"]
        self.assertEqual(hd["mirror"], "https://hdrezka.me")
        self.assertTrue(hd["has_password"])
        self.assertNotIn("password", hd)

        # Порожній пароль при тому ж логіні зберігає старий.
        store.update({"hdrezka": {"login": "user@example.com"}})
        self.assertTrue(store.public()["hdrezka"]["has_password"])
        self.assertEqual(store.get()["hdrezka"]["password"], "secret")

        # Зміна логіна без пароля скидає старий пароль.
        store.update({"hdrezka": {"login": "other@example.com"}})
        self.assertFalse(store.public()["hdrezka"]["has_password"])

        # Порожній логін вимикає збережений пароль.
        store.update({"hdrezka": {"login": "x@example.com", "password": "p"}})
        store.update({"hdrezka": {"login": ""}})
        self.assertFalse(store.public()["hdrezka"]["has_password"])
        with self.assertRaises(ValueError):
            store.update({"hdrezka": {"mirror": "javascript:alert(1)"}})


class _RangeFileHandler(BaseHTTPRequestHandler):
    payload = b""
    content_type = "video/mp4"
    seen_ranges = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        rng = self.headers.get("Range")
        type(self).seen_ranges.append(rng)
        data = type(self).payload
        size = len(data)
        start, end = 0, size - 1
        status = 200
        if rng and rng.startswith("bytes="):
            spec = rng[6:].split("-", 1)
            try:
                start = int(spec[0]) if spec[0] else 0
                end = int(spec[1]) if len(spec) > 1 and spec[1] else size - 1
            except ValueError:
                self.send_response(416)
                self.end_headers()
                return
            if start >= size or end < start:
                self.send_response(416)
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206
        body = data[start:end + 1]
        self.send_response(status)
        self.send_header("Content-Type", self.content_type)
        self.send_header("Content-Length", str(len(body)))
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class _RangeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class WebAppIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _RangeFileHandler.payload = bytes(range(256)) * 200  # 51200 байт
        _RangeFileHandler.content_type = "video/mp4"
        cls.file_server = _RangeServer(("127.0.0.1", 0), _RangeFileHandler)
        cls.file_thread = threading.Thread(
            target=cls.file_server.serve_forever, daemon=True)
        cls.file_thread.start()
        cls.file_base = "http://127.0.0.1:%d" % cls.file_server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.file_server.shutdown()
        cls.file_server.server_close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.downloads = os.path.join(self.tmp, "downloads")
        self.data = os.path.join(self.tmp, "data")
        self.settings = providers.SettingsStore(self.data, env={})
        self.manager = tasks.TaskManager(
            self.downloads, self.data, self.settings)
        _RangeFileHandler.seen_ranges = []

    def tearDown(self):
        self.manager.stop()
        shutil.rmtree(self.tmp)

    def _wait_done(self, task_id, timeout=8):
        deadline = time.time() + timeout
        task = None
        while time.time() < deadline:
            task = self.manager.get_task(task_id)
            if task and task["status"] in ("done", "error", "paused"):
                return task
            time.sleep(0.03)
        return task

    def test_direct_download_and_streaming_file_api(self):
        metas = providers.get_provider("direct").build_tasks({}, {
            "url": self.file_base + "/clip.mp4", "filename": "clip.mp4"})
        created = self.manager.add_tasks(metas)
        self.assertEqual(len(created), 1)
        task_id = created[0]["id"]
        task = self._wait_done(task_id)
        self.assertEqual(task["status"], "done", task)
        self.assertEqual(task["actual_quality"], None)
        self.assertEqual(task["total"], len(_RangeFileHandler.payload))
        path = self.manager.file_path(task_id)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), _RangeFileHandler.payload)

        app = server.make_server("127.0.0.1", 0, self.manager, self.settings)
        thread = threading.Thread(target=app.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:%d" % app.server_address[1]
        try:
            with urllib.request.urlopen(base + "/api/tasks") as resp:
                listing = json.loads(resp.read().decode("utf-8"))
            item = next(t for t in listing["tasks"] if t["id"] == task_id)
            self.assertTrue(item["is_video"])
            self.assertEqual(item["status"], "done")

            req = urllib.request.Request(
                base + "/api/tasks/" + task_id + "/file",
                headers={"Range": "bytes=10-19"})
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
                self.assertEqual(resp.headers.get("Content-Range"),
                                 "bytes 10-19/%d" % len(_RangeFileHandler.payload))
                self.assertEqual(resp.read(), _RangeFileHandler.payload[10:20])

            with urllib.request.urlopen(base + "/") as resp:
                html = resp.read().decode("utf-8")
            self.assertIn("HDrezka Downloader", html)
            with urllib.request.urlopen(base + "/app.js") as resp:
                self.assertIn("openPlayer", resp.read().decode("utf-8"))
        finally:
            app.shutdown()
            app.server_close()

    def test_resume_download_uses_range(self):
        payload = _RangeFileHandler.payload
        dest = os.path.join(self.downloads, "resume.mp4")
        os.makedirs(self.downloads, exist_ok=True)
        with open(dest + ".part", "wb") as f:
            f.write(payload[:5000])
        _RangeFileHandler.seen_ranges = []
        job = {
            "urls": [self.file_base + "/resume.mp4"],
            "referer": "",
            "opener": lambda req: urllib.request.urlopen(req, timeout=10),
        }
        downloader.download_job(
            job, dest, lambda *args: None,
            threading.Event(), threading.Event(), retries=1)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), payload)
        self.assertIn("bytes=5000-", _RangeFileHandler.seen_ranges)
        self.assertFalse(os.path.exists(dest + ".part"))

    def test_settings_api_roundtrip(self):
        app = server.make_server("127.0.0.1", 0, self.manager, self.settings)
        thread = threading.Thread(target=app.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:%d" % app.server_address[1]
        try:
            req = urllib.request.Request(
                base + "/api/settings",
                data=json.dumps({"hdrezka": {
                    "mirror": "https://example.com/",
                    "login": "u@example.com", "password": "p"}}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            hd = data["settings"]["hdrezka"]
            self.assertTrue(hd["has_password"])
            self.assertEqual(hd["mirror"], "https://example.com")
            self.assertNotIn("password", hd)
        finally:
            app.shutdown()
            app.server_close()


if __name__ == "__main__":
    unittest.main()
