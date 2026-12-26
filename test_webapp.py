#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тести веб-версії HDrezka Downloader (stdlib unittest)."""
import base64
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from webapp import downloader, providers, server, tasks, ytdlp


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


def _filmix_encode(payload, split=False):
    b64 = base64.b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    chunks = providers.FILMIX_GARBAGE_CHUNKS
    if split:
        body = ("".join(g[:7] for g in chunks) + b64[:5] + ":<:" +
                b64[5:] + "".join(g[7:] for g in chunks))
    else:
        body = (chunks[0] + b64[:3] + ":<:" + chunks[1] + b64[3:] +
                chunks[2] + chunks[3] + chunks[4])
    return "#2" + body


class FilmixHelpersTests(unittest.TestCase):
    def test_decode_contiguous_and_split_chunks(self):
        payload = '[480p]https://cdn.example/a_480.mp4,[720p]https://cdn.example/a_720.mp4'
        self.assertEqual(
            providers.filmix_decode(_filmix_encode(payload)), payload)
        self.assertEqual(
            providers.filmix_decode(_filmix_encode(payload, split=True)), payload)
        with self.assertRaises(ValueError):
            providers.filmix_decode("plain-string")
        broken = _filmix_encode(payload).replace(
            providers.FILMIX_GARBAGE_CHUNKS[0], "", 1)
        with self.assertRaises(ValueError):
            providers.filmix_decode(broken)

    def test_parse_file_field_and_manifest(self):
        field = ("[480p]https://cdn/a_480.mp4,[720p]https://cdn/a_720.mp4,"
                 "[4K UHD]https://cdn/a_2160.mp4")
        self.assertEqual(providers.parse_filmix_file_field(field), {
            480: "https://cdn/a_480.mp4",
            720: "https://cdn/a_720.mp4",
            2160: "https://cdn/a_2160.mp4",
        })
        movie = providers.parse_filmix_manifest([
            {"title": "", "id": "", "file": field}])
        self.assertIsNone(movie["seasons"])
        self.assertEqual(movie["movie"]["qualities"][720], "https://cdn/a_720.mp4")
        series = providers.parse_filmix_manifest([
            {"title": " Сезон 1", "folder": [
                {"title": "Серия 1 (Сезон 1)", "id": "s1e1",
                 "file": "[480p]https://cdn/s01e01_480.mp4,[720p]https://cdn/s01e01_720.mp4"},
                {"title": "Серия 2 (Сезон 1)", "id": "s1e2",
                 "file": "[480p]https://cdn/s01e02_480.mp4"},
            ]},
            {"title": " Сезон 2", "folder": [
                {"title": "Серия 1 (Сезон 2)", "id": "s2e1",
                 "file": "[720p]https://cdn/s02e01_720.mp4"},
            ]},
        ])
        self.assertEqual(sorted(series["seasons"]), [1, 2])
        self.assertEqual(sorted(series["seasons"][1]["episodes"]), [1, 2])
        self.assertEqual(
            series["seasons"][1]["episodes"][1]["qualities"][720],
            "https://cdn/s01e01_720.mp4")
        with self.assertRaises(RuntimeError):
            providers.parse_filmix_manifest([])
        with self.assertRaises(RuntimeError):
            providers.parse_filmix_manifest([{"title": "empty", "file": ""}])

    def test_select_quality_limits_to_720p(self):
        qualities = {480: "u480", 720: "u720", 1080: "u1080"}
        self.assertEqual(providers.filmix_select_quality(qualities, "best"), 720)
        self.assertEqual(providers.filmix_select_quality(qualities, "720p"), 720)
        self.assertEqual(providers.filmix_select_quality(qualities, "480p"), 480)
        self.assertEqual(
            providers.filmix_select_quality({480: "u480", 720: "u720"}, "720p"), 720)
        self.assertEqual(
            providers.filmix_select_quality({480: "u480"}, "720p"), 480)
        with self.assertRaises(RuntimeError):
            providers.filmix_select_quality(qualities, "1080p")
        with self.assertRaises(RuntimeError):
            providers.filmix_select_quality({1080: "u1080"}, "best")
        with self.assertRaises(ValueError):
            providers.filmix_select_quality(qualities, "bad")

    def test_page_info_and_post_id(self):
        url = "https://filmix.gg/mults/semejnye/35526-v-zhil-byl-pes-eter-1982.html"
        self.assertEqual(providers.extract_filmix_post_id(url), 35526)
        self.assertEqual(
            providers.extract_filmix_post_id("https://filmix.gg/play/134276"), 134276)
        self.assertIsNone(providers.extract_filmix_post_id("https://filmix.gg/"))
        doc = ('<html><head><title>Жил-был пёс смотреть онлайн, 1982</title>'
               '<meta property="og:title" content="Жил-был пёс"></head><body>'
               '<span class="label">Год:</span><a itemprop="copyrightYear">1982</a>'
               '</body></html>')
        info = providers.parse_filmix_page(doc, url)
        self.assertEqual(info, {"title": "Жил-был пёс", "year": "1982", "series": False})
        play_doc = ('<meta content="Эйфория (2019) смотреть сериал" property="og:title">')
        info = providers.parse_filmix_page(
            play_doc, "https://filmix.gg/play/134276")
        self.assertEqual(info["title"], "Эйфория")
        self.assertEqual(info["year"], "2019")
        self.assertTrue(info["series"])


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


    def test_general_download_dir_and_provider_settings(self):
        store = providers.SettingsStore(self.tmp, env={})
        public = store.public()
        self.assertEqual(public["general"]["download_dir"], "")
        self.assertEqual(public["hdrezka"]["quality"], "best")
        self.assertEqual(public["youtube"]["quality"], "best")
        self.assertEqual(public["youtube"]["codec_order"],
                         ytdlp.DEFAULT_CODEC_ORDER)
        self.assertEqual(public["filmix"]["mirror"], "https://filmix.gg")
        self.assertEqual(public["filmix"]["quality"], "best")

        missing = os.path.join(self.tmp, "new-downloads")
        with self.assertRaises(ValueError):
            store.update({"general": {"download_dir": missing}})
        info = providers.check_download_dir(missing)
        self.assertFalse(info["exists"])
        self.assertIsNotNone(info["free_bytes"])
        created = providers.create_download_dir(missing)
        self.assertTrue(created["exists"])
        self.assertTrue(created["writable"])
        self.assertGreaterEqual(created["free_bytes"], 0)

        public = store.update({
            "general": {"download_dir": missing},
            "hdrezka": {"quality": "720p"},
            "youtube": {"quality": "1080p",
                        "codec_order": ["hevc", "av1", "vp9", "h264"]},
            "filmix": {"mirror": "https://filmix.my/", "quality": "720p"},
        })
        self.assertEqual(public["general"]["download_dir"], missing)
        self.assertEqual(public["hdrezka"]["quality"], "720p")
        self.assertEqual(public["youtube"]["quality"], "1080p")
        self.assertEqual(public["youtube"]["codec_order"][0], "hevc")
        self.assertEqual(public["filmix"]["mirror"], "https://filmix.my")
        self.assertEqual(public["filmix"]["quality"], "720p")

        with self.assertRaises(ValueError):
            store.update({"general": {"download_dir": "relative/path"}})
        with self.assertRaises(ValueError):
            store.update({"youtube": {"quality": "bad"}})
        with self.assertRaises(ValueError):
            store.update({"youtube": {"codec_order": ["av1", "bogus"]}})
        with self.assertRaises(ValueError):
            store.update({"filmix": {"quality": "1080p"}})
        with self.assertRaises(ValueError):
            store.update({"filmix": {"mirror": "ftp://filmix.gg"}})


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

    def test_custom_download_dir_snapshot(self):
        custom = os.path.join(self.tmp, "custom")
        os.makedirs(custom)
        self.settings.update({"general": {"download_dir": custom}})
        metas = providers.get_provider("direct").build_tasks({}, {
            "url": self.file_base + "/clip.mp4", "filename": "clip.mp4"})
        task_id = self.manager.add_tasks(metas)[0]["id"]
        task = self._wait_done(task_id)
        self.assertEqual(task["status"], "done", task)
        expected = os.path.join(custom, "clip.mp4")
        self.assertTrue(os.path.isfile(expected))
        self.assertEqual(self.manager.file_path(task_id), expected)

        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.settings.update({"general": {"download_dir": other}})
        self.assertEqual(self.manager.file_path(task_id), expected)

    def test_remove_task_record_only_and_delete_file(self):
        def make_direct_task(filename):
            metas = providers.get_provider("direct").build_tasks({}, {
                "url": self.file_base + "/clip.mp4", "filename": filename})
            return self.manager.add_tasks(metas)[0]["id"]

        first_id = make_direct_task("first.mp4")
        first = self._wait_done(first_id)
        self.assertEqual(first["status"], "done", first)
        first_path = self.manager.file_path(first_id)
        self.assertTrue(os.path.isfile(first_path))

        app = server.make_server("127.0.0.1", 0, self.manager, self.settings)
        thread = threading.Thread(target=app.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:%d" % app.server_address[1]

        def delete(task_id, query=""):
            req = urllib.request.Request(
                base + "/api/tasks/" + task_id + query, method="DELETE")
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            self.assertEqual(delete(first_id), {"ok": True})
            self.assertIsNone(self.manager.get_task(first_id))
            self.assertTrue(os.path.isfile(first_path))

            second_id = make_direct_task("second.mp4")
            second = self._wait_done(second_id)
            self.assertEqual(second["status"], "done", second)
            second_path = self.manager.file_path(second_id)
            sidecar = os.path.splitext(second_path)[0] + ".ukr.vtt"
            with open(sidecar, "w", encoding="utf-8") as f:
                f.write("WEBVTT")
            with self.manager.lock:
                self.manager.tasks[second_id]["subs"] = [{"code": "ukr"}]
            self.assertEqual(delete(second_id, "?delete_file=1"), {"ok": True})
            self.assertIsNone(self.manager.get_task(second_id))
            self.assertFalse(os.path.exists(second_path))
            self.assertFalse(os.path.exists(sidecar))

            partial = os.path.join(self.downloads, "partial.mp4.part")
            with open(partial, "wb") as f:
                f.write(b"part")
            with self.manager.lock:
                self.manager.tasks["partial1"] = {
                    "id": "partial1", "provider": "direct",
                    "title": "partial", "status": "paused",
                    "dest_rel": "partial.mp4",
                    "download_dir": self.downloads,
                    "subs": [],
                }
                self.manager._save_locked()
            self.manager.remove_task("partial1", delete_file=False)
            self.assertTrue(os.path.exists(partial))
            self.assertIsNone(self.manager.get_task("partial1"))

            with self.manager.lock:
                self.manager.tasks["partial2"] = {
                    "id": "partial2", "provider": "direct",
                    "title": "partial", "status": "paused",
                    "dest_rel": "partial.mp4",
                    "download_dir": self.downloads,
                    "subs": [],
                }
                self.manager._save_locked()
            self.manager.remove_task("partial2", delete_file=True)
            self.assertFalse(os.path.exists(partial))
        finally:
            app.shutdown()
            app.server_close()

    def test_auto_resolve_probe_and_dir_api(self):
        app = server.make_server("127.0.0.1", 0, self.manager, self.settings)
        thread = threading.Thread(target=app.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:%d" % app.server_address[1]

        def post(path, payload):
            req = urllib.request.Request(
                base + path, data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            unknown = post("/api/resolve", {
                "provider": "auto", "query": "https://example.com/file.mp4"})
            self.assertEqual(unknown["kind"], "unknown")
            probe = post("/api/probe", {"url": self.file_base + "/clip.mp4"})
            self.assertEqual(probe["filename"], "clip.mp4")
            self.assertEqual(probe["size"], len(_RangeFileHandler.payload))
            missing = os.path.join(self.tmp, "api-dir")
            status = post("/api/settings/check-dir", {"path": missing})
            self.assertFalse(status["exists"])
            created = post("/api/settings/create-dir", {"path": missing})
            self.assertTrue(created["exists"])
            self.assertTrue(created["writable"])
        finally:
            app.shutdown()
            app.server_close()

    def test_detect_provider(self):
        self.assertEqual(providers.detect_provider(
            "https://youtu.be/dQw4w9WgXcQ", {}), "youtube")
        self.assertEqual(providers.detect_provider(
            "https://hdrezka.me/films/x.html", {}), "hdrezka")
        self.assertEqual(providers.detect_provider(
            "https://rezka.ag/films/x.html", {}), "hdrezka")
        self.assertEqual(providers.detect_provider(
            "https://mirror.example/x", {"hdrezka": {"mirror": "https://mirror.example"}}),
            "hdrezka")
        self.assertEqual(providers.detect_provider(
            "https://filmix.gg/mults/semejnye/35526-v-zhil-byl-pes-eter-1982.html",
            {}), "filmix")
        self.assertEqual(providers.detect_provider(
            "https://filmix.my/film/1-x.html", {}), "filmix")
        self.assertEqual(providers.detect_provider(
            "https://mirror.example/x", {"filmix": {"mirror": "https://mirror.example"}}),
            "filmix")
        self.assertIsNone(providers.detect_provider(
            "https://example.com/file.mp4", {}))
        self.assertIsNone(providers.detect_provider("just text", {}))


class _FakeFilmixClient:
    def __init__(self, page, final_url, video_map, playlists):
        self.page = page
        self.final_url = final_url
        self.video_map = video_map
        self.playlists = playlists
        self.calls = []

    def open(self, req):
        return urllib.request.urlopen(req, timeout=10)

    def load_post_page(self, page_url):
        self.calls.append(("page", page_url))
        return self.page, self.final_url

    def player_data(self, post_id, referer=""):
        self.calls.append(("player", post_id, referer))
        return dict(self.video_map)

    def fetch_playlist(self, encoded, referer=""):
        self.calls.append(("playlist", encoded, referer))
        return self.playlists[encoded]


class FilmixProviderTests(unittest.TestCase):
    MOVIE_URL = "https://filmix.gg/mults/semejnye/35526-v-zhil-byl-pes-eter-1982.html"
    MOVIE_PAGE = ('<title>Жил-был пёс смотреть онлайн, 1982</title>'
                  '<meta property="og:title" content="Жил-был пёс">'
                  '<a itemprop="copyrightYear">1982</a>')
    SERIES_URL = "https://filmix.gg/seria/drama/134276-v-euforiua-2019.html"
    SERIES_PAGE = ('<title>Эйфория смотреть онлайн с 1 по 3 сезон, 2026</title>'
                   '<meta property="og:title" content="Эйфория">'
                   '<a itemprop="copyrightYear">2019</a>')

    def _movie_client(self):
        video_map = {
            "Оригинал": "enc-orig",
            "Дубляж, Аматор [1080, Ukr]": "enc-ukr",
        }
        playlists = {
            "enc-orig": {"movie": {
                "title": "", "id": "",
                "qualities": {480: "https://cdn/orig_480.mp4"}},
                "seasons": None},
            "enc-ukr": {"movie": {
                "title": "", "id": "",
                "qualities": {
                    480: "https://cdn/ukr_480.mp4",
                    720: "https://cdn/ukr_720.mp4",
                    1080: "https://cdn/ukr_1080.mp4"}},
                "seasons": None},
        }
        return _FakeFilmixClient(
            self.MOVIE_PAGE, self.MOVIE_URL, video_map, playlists)

    def _series_client(self):
        video_map = {"Syncmer HBO": "enc-sync"}
        ep = lambda q: {480: "https://cdn/e_480.mp4",
                        720: "https://cdn/e_720.mp4",
                        1080: "https://cdn/e_1080.mp4"}
        seasons = {
            1: {"name": "Сезон 1", "episodes": {
                1: {"title": "Серия 1 (Сезон 1)", "id": "s1e1", "qualities": ep(1)},
                2: {"title": "Серия 2 (Сезон 1)", "id": "s1e2", "qualities": ep(2)},
            }},
            2: {"name": "Сезон 2", "episodes": {
                1: {"title": "Серия 1 (Сезон 2)", "id": "s2e1", "qualities": ep(3)},
            }},
        }
        playlists = {"enc-sync": {"movie": None, "seasons": seasons}}
        return _FakeFilmixClient(
            self.SERIES_PAGE, self.SERIES_URL, video_map, playlists)

    def test_movie_resolve_stream_build_prepare(self):
        provider = providers.FilmixProvider()
        client = self._movie_client()
        with mock.patch.object(providers, "make_filmix_client", return_value=client):
            resolved = provider.resolve({}, {"query": self.MOVIE_URL})
            self.assertEqual(resolved["kind"], "video")
            video = resolved["video"]
            self.assertEqual(video["provider"], "filmix")
            self.assertEqual(video["title"], "Жил-был пёс")
            self.assertEqual(video["year"], "1982")
            self.assertFalse(video["series"])
            self.assertEqual(video["default_translator"],
                             "Дубляж, Аматор [1080, Ukr]")
            self.assertEqual([t["name"] for t in video["translators"]],
                             ["Дубляж, Аматор [1080, Ukr]", "Оригинал"])

            stream = provider.stream({}, {
                "url": self.MOVIE_URL,
                "translator_id": "Дубляж, Аматор [1080, Ukr]"})
            self.assertEqual([f["name"] for f in stream["formats"]],
                             ["720p", "480p"])
            self.assertEqual(stream["subtitles"], [])
            self.assertEqual(stream["seasons"], [])

            metas = provider.build_tasks({
                "filmix": {"quality": "480p"},
            }, {
                "url": self.MOVIE_URL,
                "translator_id": "Дубляж, Аматор [1080, Ukr]",
            })
            self.assertEqual(len(metas), 1)
            meta = metas[0]
            self.assertEqual(meta["provider"], "filmix")
            self.assertEqual(meta["title"], "Жил-был пёс (1982)")
            self.assertEqual(meta["quality"], "480p")
            self.assertEqual(meta["translator_name"],
                             "Дубляж, Аматор [1080, Ukr]")
            job = provider.prepare({"filmix": {"quality": "480p"}}, meta)
            self.assertEqual(job["urls"], ["https://cdn/ukr_480.mp4"])
            self.assertEqual(job["actual_quality"], "480p")
            self.assertIn("480p", job["dest_rel"])
            self.assertTrue(job["dest_rel"].endswith(".mp4"))

            best_job = provider.prepare({}, dict(meta, quality="best"))
            self.assertEqual(best_job["urls"], ["https://cdn/ukr_720.mp4"])
            self.assertEqual(best_job["actual_quality"], "720p")

            with self.assertRaises(RuntimeError):
                provider.build_tasks({}, {
                    "url": self.MOVIE_URL,
                    "translator_id": "Оригинал",
                    "quality": "1080p",
                })
        with mock.patch.object(providers, "make_filmix_client", return_value=client):
            orig = provider.build_tasks({}, {
                "url": self.MOVIE_URL,
                "translator_id": "Оригинал",
            })[0]
            orig_job = provider.prepare({}, orig)
            self.assertEqual(orig_job["actual_quality"], "480p")

    def test_series_seasons_and_episode_tasks(self):
        provider = providers.FilmixProvider()
        client = self._series_client()
        with mock.patch.object(providers, "make_filmix_client", return_value=client):
            video = provider.resolve({}, {"query": self.SERIES_URL})["video"]
            self.assertTrue(video["series"])
            self.assertEqual(video["title"], "Эйфория")
            self.assertEqual(video["year"], "2019")
            stream = provider.stream({}, {
                "url": self.SERIES_URL, "translator_id": "Syncmer HBO"})
            self.assertEqual([f["name"] for f in stream["formats"]],
                             ["720p", "480p"])
            self.assertEqual(stream["seasons"], [
                {"season": 1, "name": "Сезон 1", "episodes": 2},
                {"season": 2, "name": "Сезон 2", "episodes": 1},
            ])
            self.assertEqual(stream["default_season"], 1)
            self.assertEqual(stream["default_episode"], 1)

            metas = provider.build_tasks({}, {
                "url": self.SERIES_URL,
                "translator_id": "Syncmer HBO",
                "quality": "best",
                "season": "1",
                "episodes": "2",
            })
            self.assertEqual(len(metas), 1)
            meta = metas[0]
            self.assertEqual(meta["name_base"], "Эйфория (2019) - S01E02")
            self.assertIn("Серия 2 (Сезон 1)", meta["title"])
            self.assertEqual(meta["series_dir"], "Эйфория (2019)")
            job = provider.prepare({}, meta)
            self.assertEqual(job["urls"], ["https://cdn/e_720.mp4"])
            self.assertEqual(job["actual_quality"], "720p")
            self.assertTrue(job["dest_rel"].startswith("Эйфория (2019)/"))
            self.assertEqual(job["file_name"], job["dest_rel"].split("/", 1)[1])

            all_meta = provider.build_tasks({}, {
                "url": self.SERIES_URL,
                "translator_id": "Syncmer HBO",
                "season": "all",
                "episodes": "all",
            })
            self.assertEqual(
                [m["name_base"] for m in all_meta],
                ["Эйфория (2019) - S01E01", "Эйфория (2019) - S01E02",
                 "Эйфория (2019) - S02E01"])
            with self.assertRaises(RuntimeError):
                provider.build_tasks({}, {
                    "url": self.SERIES_URL,
                    "translator_id": "Syncmer HBO",
                    "season": "9",
                    "episodes": "all",
                })

    def test_search_results_and_single_match(self):
        provider = providers.FilmixProvider()
        results = [
            {"id": 134276, "section": 7, "title": "Эйфория", "year": 2019,
             "alt_name": "euforiua-2019", "quality": "WEB-DLRip 1080"},
            {"id": 15488, "section": 0, "title": "Эйфория", "year": 2006,
             "alt_name": "eyforiya-euphoria-2006", "quality": "DVDRip 480"},
        ]
        with mock.patch.object(providers, "filmix_search", return_value=results):
            out = provider.resolve({}, {"query": "Эйфория"})
        self.assertEqual(out["kind"], "results")
        self.assertEqual(out["items"][0]["url"],
                         "https://filmix.gg/seria/134276-euforiua-2019.html")
        self.assertEqual(out["items"][1]["url"],
                         "https://filmix.gg/film/15488-eyforiya-euphoria-2006.html")
        self.assertIn("серіал", out["items"][0]["info"])

        single = [{"id": 35526, "section": 14, "title": "Жил-был пёс",
                   "year": 1982, "alt_name": "zhil-byl-pes-eter-1982"}]
        client = self._movie_client()
        with mock.patch.object(providers, "filmix_search", return_value=single), \
                mock.patch.object(providers, "make_filmix_client",
                                  return_value=client):
            out = provider.resolve({}, {"query": "Жил-был пёс"})
        self.assertEqual(out["kind"], "video")
        self.assertEqual(out["video"]["title"], "Жил-был пёс")
        with mock.patch.object(providers, "filmix_search", return_value=[]):
            with self.assertRaises(RuntimeError):
                provider.resolve({}, {"query": "nope"})


class YoutubeProviderTests(unittest.TestCase):
    URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    INFO = {
        "title": "Test / Video: 1",
        "channel": "Test Channel",
        "duration": 125,
        "formats": [
            {"vcodec": "avc1", "height": 1080},
            {"vcodec": "av01.0.08M.08", "height": 1080},
            {"vcodec": "hev1.1.6.L93.B0", "height": 2160},
            {"vcodec": "vp9", "height": 2160},
            {"vcodec": "none", "height": None},
            {"vcodec": "avc1", "height": 720},
        ],
        "subtitles": {"uk": [], "en": [], "bad code!": []},
    }

    def test_canonical_url(self):
        good = [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ?t=10",
            "https://m.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1",
            "https://www.youtube.com/shorts/dQw4w9WgXcQ",
            "https://www.youtube.com/embed/dQw4w9WgXcQ",
            "https://www.youtube.com/live/dQw4w9WgXcQ",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        ]
        for url in good:
            self.assertEqual(ytdlp.canonical_url(url), self.URL, url)
        for bad in (
            "https://www.youtube.com/playlist?list=PL123",
            "https://www.youtube.com/@channel",
            "https://example.com/watch?v=dQw4w9WgXcQ",
            "dQw4w9WgXcQ",
        ):
            self.assertIsNone(ytdlp.canonical_url(bad), bad)
        self.assertTrue(ytdlp.is_youtube_url(
            "https://www.youtube.com/playlist?list=PL123"))
        self.assertFalse(ytdlp.is_youtube_url("https://example.com/"))

    def test_resolve_stream_build_prepare_with_mock(self):
        provider = providers.YoutubeProvider()
        with mock.patch.object(ytdlp, "get_info", return_value=self.INFO):
            resolved = provider.resolve({}, {"query": self.URL})
            self.assertEqual(resolved["kind"], "video")
            video = resolved["video"]
            self.assertEqual(video["provider"], "youtube")
            self.assertEqual(video["url"], self.URL)
            self.assertEqual(video["channel"], "Test Channel")
            self.assertEqual(video["duration_text"], "2:05")

            stream = provider.stream({}, {"url": "https://youtu.be/dQw4w9WgXcQ"})
            self.assertEqual([f["name"] for f in stream["formats"]],
                             ["best", "2160p", "1080p", "720p"])
            self.assertEqual([c["name"] for c in stream["codecs"]],
                             ["av1", "hevc", "vp9", "h264"])
            self.assertEqual([s["code"] for s in stream["subtitles"]],
                             ["en", "uk"])

            metas = provider.build_tasks({}, {
                "url": self.URL, "quality": "1080p", "subs": ["uk"]})
            self.assertEqual(len(metas), 1)
            meta = metas[0]
            self.assertEqual(meta["provider"], "youtube")
            self.assertEqual(meta["quality"], "1080p")
            self.assertEqual(meta["subs"], ["uk"])
            self.assertNotIn("/", meta["name_base"])
            self.assertNotIn(":", meta["name_base"])
            job = provider.prepare({}, meta)
            self.assertEqual(job["kind"], "ytdlp")
            self.assertEqual(job["actual_quality"], "1080p")
            self.assertTrue(job["dest_rel"].endswith(".mp4"))
            self.assertEqual(job["subtitles"], [])

        best_job = provider.prepare({}, dict(metas[0], quality="best"))
        self.assertIsNone(best_job["actual_quality"])
        with self.assertRaises(ValueError):
            provider.build_tasks({}, {"url": self.URL, "quality": "1080p Ultra"})
        with self.assertRaises(ValueError):
            provider.resolve({}, {
                "query": "https://www.youtube.com/@channel"})

    def test_canonical_playlist_url(self):
        self.assertEqual(
            ytdlp.canonical_playlist_url(
                "https://www.youtube.com/playlist?list=PL123"),
            "https://www.youtube.com/playlist?list=PL123")
        self.assertEqual(
            ytdlp.canonical_playlist_url(
                "https://m.youtube.com/playlist?list=PLabc_-1&si=x"),
            "https://www.youtube.com/playlist?list=PLabc_-1")
        self.assertEqual(
            ytdlp.canonical_playlist_url(
                "https://music.youtube.com/playlist?list=OLAK5uy_abc"),
            "https://www.youtube.com/playlist?list=OLAK5uy_abc")
        for bad in (
            self.URL,
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123",
            "https://www.youtube.com/playlist",
            "https://www.youtube.com/playlist?list=",
            "https://www.youtube.com/playlist?list=bad%20id",
            "https://www.youtube.com/@channel",
            "https://example.com/playlist?list=PL123",
        ):
            self.assertIsNone(ytdlp.canonical_playlist_url(bad), bad)

    def test_resolve_playlist_and_mix_rejected(self):
        provider = providers.YoutubeProvider()
        info = {
            "title": "Мій плейлист",
            "channel": "Канал",
            "playlist_count": 250,
            "entries": [
                {"id": "dQw4w9WgXcQ", "title": "Перше", "duration": 61},
                {"url": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
                 "title": "Друге", "channel": "Інший", "duration": 3661},
                {"id": "deleted0001", "title": "[Deleted video]"},
                {"title": "Без id"},
                {"id": "bbbbbbbbbbb", "title": "Третє"},
            ],
        }
        with mock.patch.object(ytdlp, "get_playlist", return_value=info) as gp:
            result = provider.resolve({}, {
                "query": "https://www.youtube.com/playlist?list=PL123"})
        gp.assert_called_once_with("https://www.youtube.com/playlist?list=PL123")
        self.assertEqual(result["kind"], "playlist")
        pl = result["playlist"]
        self.assertEqual(pl["title"], "Мій плейлист")
        self.assertEqual(pl["channel"], "Канал")
        self.assertTrue(pl["truncated"])
        self.assertEqual(pl["total"], 250)
        self.assertEqual(len(pl["entries"]), 3)
        first, second, third = pl["entries"]
        self.assertEqual(first, {
            "url": self.URL, "title": "Перше",
            "channel": "Канал", "duration_text": "1:01"})
        self.assertEqual(second["url"],
                         "https://www.youtube.com/watch?v=aaaaaaaaaaa")
        self.assertEqual(second["channel"], "Інший")
        self.assertEqual(second["duration_text"], "1:01:01")
        self.assertEqual(third["url"],
                         "https://www.youtube.com/watch?v=bbbbbbbbbbb")
        self.assertEqual(third["channel"], "Канал")

        with self.assertRaises(ValueError):
            provider.resolve({}, {
                "query": "https://www.youtube.com/playlist?list=RDmix123"})
        with mock.patch.object(ytdlp, "get_playlist",
                               return_value={"title": "Порожній", "entries": []}):
            with self.assertRaises(RuntimeError):
                provider.resolve({}, {
                    "query": "https://www.youtube.com/playlist?list=PLempty"})

    def test_playlist_stream_and_build_tasks(self):
        provider = providers.YoutubeProvider()
        stream = provider.stream({}, {"playlist": True})
        self.assertEqual(
            [f["name"] for f in stream["formats"]],
            ["best", "2160p", "1440p", "1080p", "720p", "480p", "360p"])
        self.assertEqual([c["name"] for c in stream["codecs"]],
                         list(ytdlp.DEFAULT_CODEC_ORDER))
        self.assertEqual(stream["subtitles"][0],
                         {"code": "uk", "title": "Українська"})

        payload = {
            "entries": [
                {"url": "https://youtu.be/dQw4w9WgXcQ",
                 "title": "Перше / відео", "channel": "Канал"},
                {"url": "https://www.youtube.com/watch?v=aaaaaaaaaaa&list=PL1",
                 "title": "Друге: [x]", "channel": ""},
            ],
            "quality": "1080p",
            "subs": ["uk"],
        }
        with mock.patch.object(ytdlp, "get_info",
                               side_effect=AssertionError("get_info не потрібен")):
            metas = provider.build_tasks({
                "youtube": {"codec_order": ["h264", "av1"]},
            }, payload)
        self.assertEqual(len(metas), 2)
        first, second = metas
        self.assertEqual(first["provider"], "youtube")
        self.assertEqual(first["title"], "Перше / відео")
        self.assertNotIn("/", first["name_base"])
        self.assertEqual(first["source_url"], self.URL)
        self.assertEqual(first["quality"], "1080p")
        self.assertIsNone(first["codec"])
        self.assertEqual(first["codec_order"], ["h264", "av1"])
        self.assertEqual(first["subs"], ["uk"])
        self.assertEqual(first["channel"], "Канал")
        self.assertEqual(second["source_url"],
                         "https://www.youtube.com/watch?v=aaaaaaaaaaa")
        self.assertEqual(second["channel"], "")
        job = provider.prepare({}, first)
        self.assertEqual(job["kind"], "ytdlp")
        self.assertEqual(job["source_url"], self.URL)
        self.assertEqual(job["subs"], ["uk"])
        self.assertTrue(job["dest_rel"].endswith(".mp4"))

        with mock.patch.object(ytdlp, "get_info",
                               side_effect=AssertionError("get_info не потрібен")):
            with self.assertRaises(ValueError):
                provider.build_tasks({}, {"entries": []})
            with self.assertRaises(ValueError):
                provider.build_tasks({}, {"entries": [{"url": "not a url"}]})
            with self.assertRaises(ValueError):
                provider.build_tasks({}, {"entries": ["bad"]})
            with self.assertRaises(ValueError):
                provider.build_tasks({}, {"entries": [
                    {"url": self.URL}] * (ytdlp.PLAYLIST_MAX + 1)})
            with self.assertRaises(ValueError):
                provider.build_tasks({}, {"entries": [{"url": self.URL}],
                                          "quality": "1080p Ultra"})

    def test_codec_priority_and_explicit_codec(self):
        self.assertEqual(
            ytdlp.format_selector("best"),
            "bv*+ba/b")
        ordered = ytdlp.format_selector(
            "1080p", codec_order=["av1", "hevc", "vp9", "h264"])
        parts = ordered.split("/")
        self.assertEqual(parts[0], "bv*[height<=1080][vcodec^=av01]+ba")
        self.assertEqual(parts[1],
                         "bv*[height<=1080][vcodec~='^(hev1|hvc1|hevc)']+ba")
        self.assertEqual(parts[2],
                         "bv*[height<=1080][vcodec~='^(vp9|vp09)']+ba")
        self.assertEqual(parts[3], "bv*[height<=1080][vcodec~='^avc']+ba")
        self.assertEqual(parts[-2], "bv*[height<=1080]+ba")
        self.assertEqual(parts[-1], "b[height<=1080]")
        explicit = ytdlp.format_selector(
            "best", codec="h264", codec_order=["av1", "hevc"])
        self.assertTrue(explicit.startswith("bv*[vcodec~='^avc']+ba/"))
        with self.assertRaises(ValueError):
            ytdlp.format_selector("720p", codec="mpeg2")
        with self.assertRaises(ValueError):
            ytdlp.normalize_codec_order(["av1", "mpeg2"])

        provider = providers.YoutubeProvider()
        with mock.patch.object(ytdlp, "get_info", return_value=self.INFO):
            metas = provider.build_tasks({
                "youtube": {"quality": "720p",
                            "codec_order": ["h264", "vp9"]},
            }, {"url": self.URL})
            self.assertEqual(metas[0]["quality"], "720p")
            self.assertIsNone(metas[0]["codec"])
            self.assertEqual(metas[0]["codec_order"], ["h264", "vp9"])
            job = provider.prepare({}, metas[0])
            self.assertEqual(job["codec_order"], ["h264", "vp9"])
            with mock.patch.object(ytdlp, "bin_path", return_value="yt-dlp"), \
                    mock.patch.object(ytdlp, "runtime_args", return_value=[]):
                cmd = ytdlp.download_cmd(job, "/tmp/work")
            selector = cmd[cmd.index("-f") + 1]
            self.assertTrue(selector.startswith("bv*[height<=720][vcodec~='^avc']+ba/"))

            explicit_meta = provider.build_tasks(
                {}, {"url": self.URL, "quality": "1080p", "codec": "av1"})[0]
            self.assertEqual(explicit_meta["codec"], "av1")
            explicit_job = provider.prepare({}, explicit_meta)
            self.assertEqual(explicit_job["codec"], "av1")
            with mock.patch.object(ytdlp, "bin_path", return_value="yt-dlp"), \
                    mock.patch.object(ytdlp, "runtime_args", return_value=[]):
                cmd = ytdlp.download_cmd(explicit_job, "/tmp/work")
            selector = cmd[cmd.index("-f") + 1]
            self.assertTrue(selector.startswith(
                "bv*[height<=1080][vcodec^=av01]+ba/"))
            with self.assertRaises(ValueError):
                provider.build_tasks({}, {"url": self.URL, "codec": "mpeg2"})

    def test_resolve_search_with_mock(self):
        provider = providers.YoutubeProvider()
        entries = [
            {"id": "dQw4w9WgXcQ", "title": "Song", "channel": "C",
             "duration": 61},
            {"title": "Без id"},
        ]
        with mock.patch.object(ytdlp, "search", return_value=entries):
            result = provider.resolve({}, {"query": "song"})
        self.assertEqual(result["kind"], "results")
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["url"], self.URL)
        self.assertEqual(item["title"], "Song")
        self.assertEqual(item["info"], "C · 1:01")

    def test_format_selector_and_download_cmd(self):
        self.assertEqual(ytdlp.format_selector("best"), "bv*+ba/b")
        self.assertEqual(ytdlp.format_selector("720p"),
                         "bv*[height<=720]+ba/b[height<=720]")
        with self.assertRaises(ValueError):
            ytdlp.format_selector("1080p Ultra")
        with mock.patch.object(ytdlp, "bin_path", return_value="yt-dlp"), \
                mock.patch.object(ytdlp, "runtime_args",
                                  return_value=["--js-runtimes", "node"]):
            cmd = ytdlp.download_cmd({
                "source_url": self.URL, "quality": "1080p", "subs": ["uk"],
            }, "/tmp/work")
        self.assertEqual(cmd[0], "yt-dlp")
        self.assertIn("--merge-output-format", cmd)
        self.assertEqual(cmd[cmd.index("--merge-output-format") + 1], "mp4")
        self.assertEqual(cmd[cmd.index("-f") + 1],
                         "bv*[height<=1080]+ba/b[height<=1080]")
        self.assertEqual(cmd[cmd.index("-o") + 1],
                         "/tmp/work/media.%(ext)s")
        self.assertEqual(cmd[cmd.index("--sub-langs") + 1], "uk")
        self.assertEqual(cmd[cmd.index("--sponsorblock-remove") + 1], "default")
        self.assertIn("--js-runtimes", cmd)
        self.assertEqual(cmd[-1], self.URL)


class _FakeResp:
    def __init__(self, data):
        self._bio = io.BytesIO(data)

    def read(self, size=-1):
        return self._bio.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class YtdlpUpdaterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_data_dir = ytdlp._DATA_DIR

    def tearDown(self):
        ytdlp._DATA_DIR = self.old_data_dir
        shutil.rmtree(self.tmp)

    def test_update_binary_verifies_and_skips_same(self):
        payload = b"#!/usr/bin/env python3\nprint('ok')\n"
        sha = hashlib.sha256(payload).hexdigest()
        sums = (sha + "  yt-dlp\n").encode("utf-8")
        calls = []

        def fake_urlopen(url, timeout=60):
            calls.append(url)
            if url == ytdlp.SHA256SUMS_URL:
                return _FakeResp(sums)
            if url == ytdlp.BIN_URL:
                return _FakeResp(payload)
            raise AssertionError(url)

        with mock.patch.object(ytdlp, "_urlopen", side_effect=fake_urlopen):
            first = ytdlp.update_binary(self.tmp)
            self.assertTrue(first["updated"])
            target = os.path.join(self.tmp, "bin", "yt-dlp")
            with open(target, "rb") as f:
                self.assertEqual(f.read(), payload)
            self.assertTrue(os.access(target, os.X_OK))
            self.assertEqual(os.listdir(os.path.dirname(target)), ["yt-dlp"])
            second = ytdlp.update_binary(self.tmp)
            self.assertFalse(second["updated"])
            self.assertEqual(calls.count(ytdlp.BIN_URL), 1)
            self.assertEqual(calls.count(ytdlp.SHA256SUMS_URL), 2)

    def test_update_binary_rejects_bad_checksum(self):
        payload = b"bad-binary"
        sums = ("0" * 64 + "  yt-dlp\n").encode("utf-8")

        def fake_urlopen(url, timeout=60):
            if url == ytdlp.SHA256SUMS_URL:
                return _FakeResp(sums)
            return _FakeResp(payload)

        with mock.patch.object(ytdlp, "_urlopen", side_effect=fake_urlopen):
            with self.assertRaises(RuntimeError):
                ytdlp.update_binary(self.tmp)
        bin_dir = os.path.join(self.tmp, "bin")
        self.assertFalse(os.path.exists(os.path.join(bin_dir, "yt-dlp")))
        self.assertEqual(os.listdir(bin_dir), [])

    def test_bin_path_prefers_env_then_data_binary(self):
        with mock.patch.dict(os.environ, {"PATH": ""}, clear=True):
            ytdlp.configure(self.tmp)
            self.assertEqual(ytdlp.bin_path(), "yt-dlp")
            target = os.path.join(self.tmp, "bin", "yt-dlp")
            os.makedirs(os.path.dirname(target))
            with open(target, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n")
            os.chmod(target, 0o755)
            self.assertEqual(ytdlp.bin_path(), target)
            with mock.patch.dict(os.environ, {"YTDLP_BIN": "/custom/yt-dlp"}):
                self.assertEqual(ytdlp.bin_path(), "/custom/yt-dlp")


class YoutubeDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.downloads = os.path.join(self.tmp, "downloads")
        self.data = os.path.join(self.tmp, "data")
        self.fake = os.path.join(self.tmp, "fake-yt-dlp")
        with open(self.fake, "w", encoding="utf-8") as f:
            f.write(
                "#!%s\n"
                "import os, sys\n"
                "args = sys.argv[1:]\n"
                "tmpl = args[args.index('-o') + 1]\n"
                "work = os.path.dirname(tmpl)\n"
                "print('YTDLP-PROGRESS|100|1000|NA|50', flush=True)\n"
                "print('YTDLP-PROGRESS|500|1000|NA|100', flush=True)\n"
                "print('[Merger] Merging formats into media.mp4', flush=True)\n"
                "with open(os.path.join(work, 'media.mp4'), 'wb') as out:\n"
                "    out.write(b'x' * 1000)\n"
                "if '--write-subs' in args:\n"
                "    with open(os.path.join(work, 'media.uk.vtt'), 'w') as out:\n"
                "        out.write('WEBVTT\\n')\n"
                "print('YTDLP-PROGRESS|1000|1000|NA|0', flush=True)\n"
                % sys.executable)
        os.chmod(self.fake, 0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_download_ytdlp_and_subtitles(self):
        os.makedirs(self.downloads, exist_ok=True)
        dest = os.path.join(self.downloads, "Clip.mp4")
        calls = []
        job = {
            "kind": "ytdlp",
            "source_url": YoutubeProviderTests.URL,
            "quality": "best",
            "subs": ["uk"],
            "dest_rel": "Clip.mp4",
        }
        with mock.patch.dict(os.environ, {"YTDLP_BIN": self.fake}):
            path = downloader.run_job(
                job, dest, lambda d, t, s: calls.append((d, t, s)),
                threading.Event(), threading.Event())
        self.assertEqual(path, dest)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"x" * 1000)
        with open(os.path.join(self.downloads, "Clip.uk.vtt"),
                  encoding="utf-8") as f:
            self.assertEqual(f.read(), "WEBVTT\n")
        self.assertFalse(os.path.exists(dest + ".ytdlp"))
        self.assertIn((500, 1000, 100.0), calls)
        self.assertEqual(calls[-1], (1000, 1000, 0.0))

    def test_download_retries_after_403(self):
        os.makedirs(self.downloads, exist_ok=True)
        marker = os.path.join(self.tmp, "failed-once")
        flaky = os.path.join(self.tmp, "flaky-yt-dlp")
        with open(flaky, "w", encoding="utf-8") as f:
            f.write(
                "#!%s\n"
                "import os, sys\n"
                "marker = %r\n"
                "if not os.path.exists(marker):\n"
                "    open(marker, 'w').close()\n"
                "    print('ERROR: unable to download video data: HTTP Error 403: Forbidden', file=sys.stderr)\n"
                "    sys.exit(1)\n"
                "args = sys.argv[1:]\n"
                "tmpl = args[args.index('-o') + 1]\n"
                "with open(os.path.join(os.path.dirname(tmpl), 'media.mp4'), 'wb') as out:\n"
                "    out.write(b'y' * 321)\n"
                % (sys.executable, marker))
        os.chmod(flaky, 0o755)
        dest = os.path.join(self.downloads, "Flaky.mp4")
        job = {
            "kind": "ytdlp",
            "source_url": YoutubeProviderTests.URL,
            "quality": "best",
            "subs": [],
            "dest_rel": "Flaky.mp4",
        }
        with mock.patch.dict(os.environ, {"YTDLP_BIN": flaky}), \
                mock.patch.object(downloader, "_sleep_check", return_value=None):
            path = downloader.run_job(
                job, dest, lambda *args: None,
                threading.Event(), threading.Event())
        self.assertEqual(path, dest)
        self.assertTrue(os.path.exists(marker))
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"y" * 321)

    def test_task_manager_youtube_pipeline(self):
        settings = providers.SettingsStore(self.data, env={})
        manager = tasks.TaskManager(self.downloads, self.data, settings)
        try:
            with mock.patch.dict(os.environ, {"YTDLP_BIN": self.fake}), \
                    mock.patch.object(ytdlp, "get_info",
                                      return_value=YoutubeProviderTests.INFO):
                metas = providers.get_provider("youtube").build_tasks({}, {
                    "url": YoutubeProviderTests.URL, "quality": "best",
                    "subs": ["uk"]})
                task_id = manager.add_tasks(metas)[0]["id"]
                deadline = time.time() + 8
                task = None
                while time.time() < deadline:
                    task = manager.get_task(task_id)
                    if task and task["status"] in ("done", "error"):
                        break
                    time.sleep(0.03)
            self.assertEqual(task["status"], "done", task)
            self.assertTrue(task["dest_rel"].endswith(".mp4"))
            self.assertEqual(task["total"], 1000)
            path = manager.file_path(task_id)
            self.assertIsNotNone(path)
            self.assertTrue(os.path.isfile(os.path.join(
                self.downloads, "Test Video 1.uk.vtt")))
        finally:
            manager.stop()


if __name__ == "__main__":
    unittest.main()
