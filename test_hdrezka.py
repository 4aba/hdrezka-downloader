#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Мінімальні self-check тести для hdrezka.py (stdlib unittest)."""

import base64
import unittest

import hdrezka as hz


class DecodeTests(unittest.TestCase):
    def test_plain_passthrough(self):
        self.assertEqual(hz.decode_url("[360p]http://x/a.mp4"), "[360p]http://x/a.mp4")
        self.assertEqual(hz.decode_url("http://x/a.mp4"), "http://x/a.mp4")

    def test_known_salt(self):
        payload = "[360p]http://example.com/video.mp4"
        b64 = base64.b64encode(payload.encode()).decode()
        salt = hz.SALTS[0]
        encoded = "#h" + b64[:8] + "//_//" + salt + b64[8:]
        self.assertEqual(hz.decode_url(encoded), payload)

    def test_unknown_salt_fallback_16(self):
        payload = "the-real-decoded-payload-value"
        b64 = base64.b64encode(payload.encode()).decode()
        encoded = b64[:8] + "//_//" + "ABCDEFGHIJKLMNOP" + b64[8:]
        self.assertEqual(hz.decode_url(encoded), payload)


class ParseStreamsTests(unittest.TestCase):
    RAW = (
        "[360p]https://a/x.mp4:hls:manifest.m3u8 or https://b/x.mp4 "
        "or https://a/x.mp4,"
        "[<span class=\"pjs-prem-quality\">1080p Ultra"
        "<img src=\"i.svg\" alt=\"\"></span>]"
        "https://c/u.mp4:hls:manifest.m3u8 or https://c/u.mp4,"
        "[1080p]https://d/f.mp4"
    )

    def test_formats(self):
        f = hz.parse_streams(self.RAW)
        self.assertEqual(list(f), ["360p", "1080p Ultra", "1080p"])
        self.assertEqual(f["360p"]["hls"], ["https://a/x.mp4:hls:manifest.m3u8"])
        self.assertEqual(f["360p"]["mp4"], ["https://b/x.mp4", "https://a/x.mp4"])
        self.assertFalse(f["360p"]["premium"])
        self.assertEqual(f["1080p Ultra"]["mp4"], ["https://c/u.mp4"])
        self.assertTrue(f["1080p Ultra"]["premium"])
        self.assertEqual(f["1080p"]["mp4"], ["https://d/f.mp4"])

    def test_quality_selection(self):
        f = hz.parse_streams(self.RAW)
        self.assertEqual(hz.sorted_qualities(f), ["1080p Ultra", "1080p", "360p"])
        self.assertEqual(hz.resolve_quality(f, "best"), ("1080p", False))
        self.assertEqual(hz.resolve_quality(f, "1080"), ("1080p", False))
        self.assertEqual(hz.resolve_quality(f, "1080p Ultra"), ("1080p Ultra", True))
        self.assertEqual(hz.resolve_quality(f, "360p"), ("360p", False))
        with self.assertRaises(RuntimeError):
            hz.resolve_quality(f, "720p")

    def test_hls_only_derives_mp4(self):
        f = hz.parse_streams("[720p]https://x/v.mp4:hls:manifest.m3u8")
        self.assertEqual(f["720p"]["mp4"], ["https://x/v.mp4"])
        self.assertEqual(f["720p"]["hls"], ["https://x/v.mp4:hls:manifest.m3u8"])

    def test_old_two_url_format(self):
        f = hz.parse_streams("[480p]https://x/v.m3u8 or https://x/v.mp4")
        self.assertEqual(f["480p"]["hls"], ["https://x/v.m3u8"])
        self.assertEqual(f["480p"]["mp4"], ["https://x/v.mp4"])


class SubtitlesTests(unittest.TestCase):
    def test_parse_and_select(self):
        subs = hz.parse_subtitles(
            "[Русский]https://x/a.vtt,[Українська]https://x/b.vtt,"
            "[English]https://x/c.vtt",
            {"Русский": "ru", "Українська": "ua", "English": "en"})
        self.assertEqual([s["code"] for s in subs], ["ru", "ua", "en"])
        self.assertEqual([s["code"] for s in hz.select_subtitles(subs, "ru,en")],
                         ["ru", "en"])
        self.assertEqual([s["code"] for s in hz.select_subtitles(subs, "all")],
                         ["ru", "ua", "en"])
        self.assertEqual(hz.select_subtitles(subs, "de"), [])
        self.assertEqual(hz.parse_subtitles(False, {}), [])


class HelpersTests(unittest.TestCase):
    def test_parse_range(self):
        self.assertEqual(hz.parse_range("1"), [1])
        self.assertEqual(hz.parse_range("1,3-5"), [1, 3, 4, 5])
        self.assertEqual(hz.parse_range("2-3, 1"), [1, 2, 3])
        for bad in ("", "a", "3-1", "1-", "-2"):
            if bad == "":
                self.assertEqual(hz.parse_range(bad), [])
            else:
                with self.assertRaises(ValueError):
                    hz.parse_range(bad)

    def test_sanitize_filename(self):
        self.assertEqual(hz.sanitize_filename('a/b:c*d?"e'), "a b c d e")
        self.assertEqual(hz.sanitize_filename("  ..  "), "video")
        long = "Ж" * 300
        self.assertLessEqual(len(hz.sanitize_filename(long).encode("utf-8")), 200)

    def test_compact_ranges(self):
        self.assertEqual(hz._compact_ranges([1, 2, 3, 5, 7, 8]), "1-3, 5, 7-8")


class ParseVideoTests(unittest.TestCase):
    MOVIE_HTML = """
    <h1 itemprop="name">Матрица</h1>
    <div class="b-post__origtitle">The Matrix</div>
    <a href="/year/1999/">1999</a>
    <meta content="video.movie" property="og:type"/>
    <script>initCDNMoviesEvents(981, 56, 0, 0, 0, 'hdrezka.me', false, true, {});
    </script>
    <ul id="translators-list">
      <li><a title="Дубляж" class="b-translator__items" data-translator_id="56"
             data-camrip="0" data-ads="0" data-director="0">Дубляж</a></li>
      <li><a title="Дубляж" class="b-translator__items" data-translator_id="56"
             data-camrip="0" data-ads="0" data-director="0">Дубляж</a></li>
      <li><a title="Гоблин (реж. версия)" class="b-translator__items"
             data-translator_id="80" data-camrip="0" data-ads="1"
             data-director="1">Гоблин <span>(реж. версия)</span></a></li>
    </ul>
    """

    def test_translators_dedupe_and_default(self):
        v = hz.parse_video(self.MOVIE_HTML, "https://hdrezka.me/films/x.html")
        self.assertEqual(v["id"], "981")
        self.assertEqual(v["title"], "Матрица")
        self.assertEqual(v["orig"], "The Matrix")
        self.assertEqual(v["year"], "1999")
        self.assertFalse(v["series"])
        self.assertEqual(len(v["translators"]), 2)
        self.assertTrue(v["translators"][0]["default"])
        self.assertEqual(v["translators"][1]["director"], "1")
        self.assertEqual(v["translators"][1]["ads"], "1")
        self.assertEqual(v["translators"][1]["name"], "Гоблин (реж. версия)")

    SERIES_HTML = """
    <h1 itemprop="name">Разоблачение монстра</h1>
    <meta content="video.tv_series" property="og:type"/>
    <script>initCDNSeriesEvents(95034, 238, 1, 1, false, 'hdrezka.me', false, false, {});
    </script>
    <table class="b-post__info"><tr><td class="l"><h2>В переводе</h2>:</td>
      <td>Оригинал (+субтитры)</td></tr></table>
    """

    def test_single_translator_fallback(self):
        v = hz.parse_video(self.SERIES_HTML, "https://hdrezka.me/series/x.html")
        self.assertTrue(v["series"])
        self.assertEqual(v["id"], "95034")
        self.assertEqual(len(v["translators"]), 1)
        t = v["translators"][0]
        self.assertEqual(t["id"], "238")
        self.assertEqual(t["name"], "Оригинал (+субтитры)")
        self.assertTrue(t["default"])


class LoginCookieTests(unittest.TestCase):
    def test_set_cookies(self):
        c = hz.Client("https://hdrezka.me")
        c.set_cookies("dle_user_id=123; dle_password=abc==")
        names = sorted(ck.name for ck in c.jar)
        self.assertEqual(names, ["dle_password", "dle_user_id"])


if __name__ == "__main__":
    unittest.main()
