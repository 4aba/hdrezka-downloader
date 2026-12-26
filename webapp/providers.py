# -*- coding: utf-8 -*-
"""Провайдери завантажень і налаштування веб-інтерфейсу."""
import base64
import binascii
import copy
import html
import http.cookiejar
import itertools
import json
import os
import posixpath
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import hdrezka as hz
from . import ytdlp

DEFAULT_SETTINGS = {
    "general": {"download_dir": ""},
    "hdrezka": {
        "mirror": hz.DEFAULT_MIRROR, "login": "", "password": "",
        "quality": "best",
    },
    "youtube": {
        "quality": "best",
        "codec_order": list(ytdlp.DEFAULT_CODEC_ORDER),
    },
    "filmix": {
        "mirror": "https://filmix.gg",
        "quality": "best",
    },
}


def normalize_mirror(mirror):
    value = str(mirror or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Дзеркало має бути http:// або https://")
    return value


def normalize_hdrezka_quality(value):
    text = str(value or "best").strip() or "best"
    if len(text) > 40 or any(ord(ch) < 32 for ch in text):
        raise ValueError("Некоректна бажана якість HDrezka")
    return text


def normalize_youtube_quality(value):
    text = str(value or "best").strip() or "best"
    ytdlp.format_selector(text)
    return text


FILMIX_QUALITIES = ("best", "480p", "720p")


def normalize_filmix_quality(value):
    text = str(value or "best").strip().lower() or "best"
    if text not in FILMIX_QUALITIES:
        raise ValueError("Некоректна бажана якість Filmix")
    return text


def _dir_path(path):
    text = str(path or "").strip()
    if not text:
        raise ValueError("Вкажіть теку завантажень")
    if not os.path.isabs(text):
        raise ValueError("Шлях до теки завантажень має бути абсолютним")
    return os.path.abspath(text)


def check_download_dir(path):
    value = _dir_path(path)
    exists = os.path.isdir(value)
    info = {
        "path": value,
        "exists": exists,
        "writable": False,
        "free_bytes": None,
        "total_bytes": None,
        "parent_exists": os.path.isdir(os.path.dirname(value)),
    }
    probe = value
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    if probe and os.path.isdir(probe):
        try:
            usage = shutil.disk_usage(probe)
            info["free_bytes"] = usage.free
            info["total_bytes"] = usage.total
        except OSError:
            pass
    if exists:
        info["writable"] = os.access(value, os.W_OK)
    return info


def create_download_dir(path):
    value = _dir_path(path)
    try:
        os.makedirs(value, exist_ok=True)
    except OSError as e:
        raise RuntimeError("Не вдалося створити папку %s: %s" % (
            value, e.strerror or e))
    info = check_download_dir(value)
    if not info["exists"] or not info["writable"]:
        raise RuntimeError("Папка недоступна для запису: %s" % value)
    return info


_HDREZKA_HOST_RE = re.compile(r"(^|\.)(hdrezka|rezka)\.", re.I)
_FILMIX_HOST_RE = re.compile(r"(^|\.)filmix\.", re.I)


def detect_provider(value, settings=None):
    """Визначає провайдера за URL/доменом; None — якщо не вдалося."""
    text = str(value or "").strip()
    if ytdlp.is_youtube_url(text):
        return "youtube"
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    host = (parsed.hostname or "").lower()
    settings = settings or {}
    mirror = (settings.get("hdrezka") or {}).get("mirror")
    mirror_host = (
        urllib.parse.urlsplit(mirror or hz.DEFAULT_MIRROR).hostname or ""
    ).lower()
    if host == mirror_host or _HDREZKA_HOST_RE.search(host):
        return "hdrezka"
    fm_mirror = (settings.get("filmix") or {}).get("mirror")
    fm_mirror_host = (
        urllib.parse.urlsplit(fm_mirror or DEFAULT_SETTINGS["filmix"]["mirror"]).hostname or ""
    ).lower()
    if host == fm_mirror_host or _FILMIX_HOST_RE.search(host) or host == "filmixapp.cyou":
        return "filmix"
    return None


class SettingsStore:
    """JSON-налаштування в data_dir; простір імен на провайдера."""

    def __init__(self, data_dir, env=None, default_download_dir=None):
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "settings.json")
        self.lock = threading.Lock()
        env = os.environ if env is None else env
        if default_download_dir is None:
            default_download_dir = env.get("DOWNLOADS_DIR") or ""
        default_download_dir = str(default_download_dir or "").strip()
        self.default_download_dir = (
            os.path.abspath(default_download_dir) if default_download_dir else "")
        self.settings = copy.deepcopy(DEFAULT_SETTINGS)
        loaded = False
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    for name in self.settings:
                        if isinstance(raw.get(name), dict):
                            self.settings[name].update(raw[name])
                    loaded = True
            except (OSError, ValueError):
                loaded = False
        if not loaded:
            hd = self.settings["hdrezka"]
            try:
                hd["mirror"] = normalize_mirror(
                    env.get("HDREZKA_MIRROR") or hz.DEFAULT_MIRROR)
            except ValueError:
                hd["mirror"] = hz.DEFAULT_MIRROR
            hd["login"] = str(env.get("HDREZKA_LOGIN") or "").strip()
            hd["password"] = str(env.get("HDREZKA_PASSWORD") or "")
            if self.default_download_dir:
                self.settings["general"]["download_dir"] = self.default_download_dir
            self._save_locked()
        hd = self.settings["hdrezka"]
        try:
            hd["mirror"] = normalize_mirror(hd.get("mirror"))
        except ValueError:
            hd["mirror"] = hz.DEFAULT_MIRROR
        hd["login"] = str(hd.get("login") or "").strip()
        hd["password"] = str(hd.get("password") or "")
        if not hd["login"]:
            hd["password"] = ""
        try:
            hd["quality"] = normalize_hdrezka_quality(hd.get("quality"))
        except ValueError:
            hd["quality"] = "best"
        gen = self.settings.setdefault("general", dict(DEFAULT_SETTINGS["general"]))
        gen["download_dir"] = str(gen.get("download_dir") or "").strip()
        if not gen["download_dir"] and self.default_download_dir:
            gen["download_dir"] = self.default_download_dir
        yt = self.settings.setdefault("youtube", dict(DEFAULT_SETTINGS["youtube"]))
        try:
            yt["quality"] = normalize_youtube_quality(yt.get("quality"))
        except ValueError:
            yt["quality"] = "best"
        try:
            yt["codec_order"] = ytdlp.normalize_codec_order(yt.get("codec_order"))
        except ValueError:
            yt["codec_order"] = list(ytdlp.DEFAULT_CODEC_ORDER)
        fm = self.settings.setdefault("filmix", dict(DEFAULT_SETTINGS["filmix"]))
        try:
            fm["mirror"] = normalize_mirror(fm.get("mirror"))
        except ValueError:
            fm["mirror"] = DEFAULT_SETTINGS["filmix"]["mirror"]
        try:
            fm["quality"] = normalize_filmix_quality(fm.get("quality"))
        except ValueError:
            fm["quality"] = "best"

    def _save_locked(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.settings, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def _public_locked(self):
        out = {}
        for name, values in self.settings.items():
            item = {}
            for key, value in values.items():
                if key == "password":
                    item["has_password"] = bool(value)
                else:
                    item[key] = value
            out[name] = item
        return copy.deepcopy(out)

    def get(self):
        with self.lock:
            return copy.deepcopy(self.settings)

    def public(self):
        with self.lock:
            return self._public_locked()

    def update(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("Очікувався JSON-об'єкт")
        with self.lock:
            data = copy.deepcopy(self.settings)
            gen_new = payload.get("general")
            if isinstance(gen_new, dict) and "download_dir" in gen_new:
                gen = data.setdefault("general", dict(DEFAULT_SETTINGS["general"]))
                raw = str(gen_new.get("download_dir") or "").strip()
                if not raw and self.default_download_dir:
                    raw = self.default_download_dir
                value = _dir_path(raw)
                if not os.path.isdir(value):
                    raise ValueError("Папка завантажень не існує: %s" % value)
                if not os.access(value, os.W_OK):
                    raise ValueError("Немає прав на запис у папку: %s" % value)
                gen["download_dir"] = value
            hd_new = payload.get("hdrezka")
            if isinstance(hd_new, dict):
                hd = data.setdefault("hdrezka", dict(DEFAULT_SETTINGS["hdrezka"]))
                old_login = str(hd.get("login") or "")
                if "mirror" in hd_new:
                    hd["mirror"] = normalize_mirror(hd_new.get("mirror"))
                if "login" in hd_new:
                    hd["login"] = str(hd_new.get("login") or "").strip()
                if "quality" in hd_new:
                    hd["quality"] = normalize_hdrezka_quality(hd_new.get("quality"))
                password = hd_new.get("password")
                if password:
                    hd["password"] = str(password)
                elif hd["login"] != old_login:
                    hd["password"] = ""
                if not hd["login"]:
                    hd["password"] = ""
            yt_new = payload.get("youtube")
            if isinstance(yt_new, dict):
                yt = data.setdefault("youtube", dict(DEFAULT_SETTINGS["youtube"]))
                if "quality" in yt_new:
                    yt["quality"] = normalize_youtube_quality(yt_new.get("quality"))
                if "codec_order" in yt_new:
                    yt["codec_order"] = ytdlp.normalize_codec_order(
                        yt_new.get("codec_order"))
            fm_new = payload.get("filmix")
            if isinstance(fm_new, dict):
                fm = data.setdefault("filmix", dict(DEFAULT_SETTINGS["filmix"]))
                if "mirror" in fm_new:
                    fm["mirror"] = normalize_mirror(fm_new.get("mirror"))
                if "quality" in fm_new:
                    fm["quality"] = normalize_filmix_quality(fm_new.get("quality"))
            self.settings = data
            self._save_locked()
            return self._public_locked()


def test_mirror(mirror):
    value = normalize_mirror(mirror)
    started = time.monotonic()
    client = hz.Client(value, timeout=20)
    raw, final = client.get_html(value + "/")
    if not raw:
        raise RuntimeError("Дзеркало повернуло порожню сторінку")
    ms = int((time.monotonic() - started) * 1000)
    return {"ok": True, "latency_ms": ms,
            "message": "Дзеркало доступне (%d мс)" % ms}


# --------------------------------------------------------------------------
# Спільні хелпери
# --------------------------------------------------------------------------

_UA_RE = re.compile(r"(укр|ukrain|\bua\b)", re.I)
_RU_RE = re.compile(r"(рус|рос|russ|\bru\b)", re.I)


def translation_group(name):
    text = name or ""
    if _UA_RE.search(text):
        return 0
    if _RU_RE.search(text):
        return 1
    return 2


def translation_sort_key(translator):
    return (translation_group(translator.get("name")),
            (translator.get("name") or "").casefold())


def sorted_translations(translators):
    return sorted(translators, key=translation_sort_key)


def select_episode_pairs(seasons, season_spec="all", episode_spec="all"):
    if not seasons:
        raise RuntimeError("У цієї озвучки немає серій")
    season_text = str(season_spec if season_spec not in (None, "") else "all").strip()
    if season_text.lower() in ("all", "a", "всі", "*"):
        wanted_seasons = sorted(seasons)
    else:
        wanted_seasons = hz.parse_range(season_text, "сезонів")
        missing = [s for s in wanted_seasons if s not in seasons]
        if missing:
            raise RuntimeError("Немає сезонів %s. Доступні: %s" % (
                ", ".join(map(str, missing)), ", ".join(map(str, sorted(seasons)))))
    episode_text = str(episode_spec if episode_spec not in (None, "") else "all").strip()
    episode_nums = None
    if episode_text.lower() not in ("all", "a", "всі", "*"):
        episode_nums = hz.parse_range(episode_text, "серій")
    pairs = []
    for season in wanted_seasons:
        episodes = seasons[season]["episodes"]
        available = sorted(episodes)
        if episode_nums is not None:
            missing = [e for e in episode_nums if e not in episodes]
            if missing:
                raise RuntimeError("У сезоні %d немає серій %s. Доступні: %s" % (
                    season, ", ".join(map(str, missing)),
                    ", ".join(map(str, available))))
            selected = [e for e in available if e in episode_nums]
        else:
            selected = available
        for episode in selected:
            pairs.append((season, episode, episodes[episode]))
    if not pairs:
        raise RuntimeError("Не вибрано жодної серії")
    return pairs


def make_hdrezka_client(settings):
    hd = settings.get("hdrezka") or {}
    client = hz.Client(hd.get("mirror") or hz.DEFAULT_MIRROR, timeout=30)
    login = str(hd.get("login") or "").strip()
    password = str(hd.get("password") or "")
    if login:
        if not password:
            raise RuntimeError("У налаштуваннях вказано логін без пароля")
        client.login(login, password)
    return client


def _video_payload(video, client=None):
    translators = sorted_translations([dict(t) for t in video["translators"]])
    default_id = next(
        (t["id"] for t in translators if t.get("default")),
        translators[0]["id"] if translators else "")
    url = video.get("url") or ""
    if client is not None and url:
        url = client.normalize(url)
    return {
        "provider": "hdrezka",
        "url": url,
        "title": video["title"],
        "orig": video.get("orig") or "",
        "year": video.get("year") or "",
        "series": bool(video.get("series")),
        "translators": translators,
        "default_translator": str(default_id),
    }


def _parse_subs(payload):
    subs_raw = payload.get("subs") or []
    if isinstance(subs_raw, str):
        codes = [x.strip() for x in subs_raw.split(",") if x.strip()]
    elif isinstance(subs_raw, list):
        codes = [str(x).strip() for x in subs_raw if str(x).strip()]
    else:
        raise ValueError("Некоректний список субтитрів")
    return list(dict.fromkeys(codes))


class HdrezkaProvider:
    name = "hdrezka"

    def resolve(self, settings, payload):
        query = str(payload.get("query") or "").strip()
        if not query:
            raise ValueError("Вкажіть назву або URL")
        client = make_hdrezka_client(settings)
        if re.match(r"https?://", query, re.I):
            return {"kind": "video", "video": self._load_video(client, query)}
        results = hz.quick_search(client, query)
        if not results:
            raise RuntimeError("Нічого не знайдено за запитом %r" % query)
        if len(results) == 1:
            return {"kind": "video",
                    "video": self._load_video(client, client.normalize(results[0]["url"]))}
        items = [{
            "title": r["title"], "info": r["info"],
            "url": client.normalize(r["url"]),
        } for r in results[:30]]
        return {"kind": "results", "items": items}

    def _load_video(self, client, page_url):
        raw, final = client.get_html(page_url)
        video = hz.parse_video(raw, final)
        video["url"] = client.normalize(final)
        return _video_payload(video, client)

    def stream(self, settings, payload):
        page_url = str(payload.get("url") or "").strip()
        if not page_url:
            raise ValueError("Немає URL відео")
        client = make_hdrezka_client(settings)
        raw, final = client.get_html(page_url)
        video = hz.parse_video(raw, final)
        translators = video["translators"]
        tid = str(payload.get("translator_id") or "")
        translator = next((t for t in translators if str(t["id"]) == tid), None)
        if translator is None:
            raise RuntimeError("Озвучку не знайдено на сторінці")
        seasons_out = []
        season_pick = episode_pick = None
        if video["series"]:
            seasons = hz.get_episodes(client, video, translator)
            if not seasons:
                raise RuntimeError("У цієї озвучки немає серій")
            for season in sorted(seasons):
                seasons_out.append({
                    "season": season,
                    "name": seasons[season]["name"],
                    "episodes": len(seasons[season]["episodes"]),
                })
            if payload.get("season") not in (None, ""):
                try:
                    season_pick = int(payload["season"])
                except (TypeError, ValueError):
                    raise ValueError("Некоректний сезон")
            else:
                season_pick = sorted(seasons)[0]
            if season_pick not in seasons:
                raise RuntimeError("Немає сезону %s" % season_pick)
            episodes = sorted(seasons[season_pick]["episodes"])
            if payload.get("episode") not in (None, ""):
                try:
                    episode_pick = int(payload["episode"])
                except (TypeError, ValueError):
                    raise ValueError("Некоректна серія")
            else:
                episode_pick = episodes[0]
            if episode_pick not in seasons[season_pick]["episodes"]:
                raise RuntimeError("У сезоні %d немає серії %s" % (
                    season_pick, episode_pick))
            stream = hz.get_stream(client, video, translator, season_pick, episode_pick)
        else:
            stream = hz.get_stream(client, video, translator)
        formats = []
        for name in hz.sorted_qualities(stream["formats"]):
            fmt = stream["formats"][name]
            formats.append({
                "name": name,
                "premium": bool(fmt["premium"]),
                "hls_only": not fmt["mp4"] and bool(fmt["hls"]),
            })
        subs = [{"code": s["code"], "title": s["title"]}
                for s in stream["subtitles"]]
        return {
            "formats": formats,
            "subtitles": subs,
            "seasons": seasons_out,
            "default_season": season_pick,
            "default_episode": episode_pick,
        }

    def build_tasks(self, settings, payload):
        page_url = str(payload.get("url") or "").strip()
        if not page_url:
            raise ValueError("Немає URL відео")
        hd_settings = settings.get("hdrezka") or {}
        quality = str(payload.get("quality") or hd_settings.get("quality")
                      or "best").strip() or "best"
        subs = _parse_subs(payload)
        client = make_hdrezka_client(settings)
        raw, final = client.get_html(page_url)
        video = hz.parse_video(raw, final)
        if not video["translators"]:
            raise RuntimeError("На сторінці не знайдено озвучок")
        tid = str(payload.get("translator_id") or "")
        translator = next(
            (t for t in video["translators"] if str(t["id"]) == tid), None)
        if translator is None:
            raise RuntimeError("Оберіть озвучку")
        if video["series"]:
            seasons = hz.get_episodes(client, video, translator)
            pairs = select_episode_pairs(
                seasons, payload.get("season", "all"),
                payload.get("episodes", "all"))
        else:
            pairs = [(None, None, "")]
        first_season, first_episode, _ = pairs[0]
        if video["series"]:
            first_stream = hz.get_stream(
                client, video, translator, first_season, first_episode)
        else:
            first_stream = hz.get_stream(client, video, translator)
        qname, qpremium = hz.resolve_quality(first_stream["formats"], quality)
        if qpremium:
            raise RuntimeError(
                "Якість %s доступна лише з HDrezka Premium (без підписки CDN "
                "віддає тизер). Увійдіть у налаштуваннях або виберіть іншу "
                "якість." % qname)
        base = video["title"]
        if video.get("year"):
            base = "%s (%s)" % (base, video["year"])
        series_dir = hz.sanitize_filename(base) if video["series"] else ""
        source_url = client.normalize(final)
        tasks = []
        for season, episode, episode_title in pairs:
            if video["series"]:
                name_base = "%s - S%02dE%02d" % (base, season, episode)
                title = name_base
                if episode_title:
                    title += " — " + episode_title
            else:
                name_base = base
                title = base
            tasks.append({
                "provider": self.name,
                "title": title,
                "name_base": name_base,
                "series_dir": series_dir,
                "source_url": source_url,
                "translator_id": str(translator["id"]),
                "translator_name": translator["name"],
                "quality": quality,
                "season": season,
                "episode": episode,
                "subs": subs,
            })
        return tasks

    def prepare(self, settings, task):
        client = make_hdrezka_client(settings)
        raw, final = client.get_html(task["source_url"])
        video = hz.parse_video(raw, final)
        translator = next(
            (t for t in video["translators"]
             if str(t["id"]) == str(task.get("translator_id"))), None)
        if translator is None:
            raise RuntimeError("Озвучку «%s» не знайдено на сторінці" %
                               task.get("translator_name", ""))
        if video["series"]:
            stream = hz.get_stream(
                client, video, translator, task["season"], task["episode"])
        else:
            stream = hz.get_stream(client, video, translator)
        hd_settings = settings.get("hdrezka") or {}
        qrequested = (task.get("quality") or hd_settings.get("quality")
                      or "best")
        qname, qpremium = hz.resolve_quality(stream["formats"], qrequested)
        if qpremium:
            raise RuntimeError(
                "Якість %s доступна лише з HDrezka Premium (без підписки CDN "
                "віддає тизер)" % qname)
        fmt = stream["formats"][qname]
        if not fmt["mp4"]:
            raise RuntimeError(
                "Для якості %s немає прямого MP4-посилання (лише HLS)" % qname)
        filename = hz.sanitize_filename("%s - %s [%s].mp4" % (
            task["name_base"], translator["name"], qname))
        folder = task.get("series_dir") or ""
        dest_rel = posixpath.join(folder, filename) if folder else filename
        wanted_subs = set(task.get("subs") or [])
        subs = [{"code": s["code"], "url": s["url"]}
                for s in stream["subtitles"] if s["code"] in wanted_subs]
        return {
            "urls": list(fmt["mp4"]),
            "referer": final,
            "opener": client.open,
            "dest_rel": dest_rel,
            "subtitles": subs,
            "actual_quality": qname,
            "file_name": filename,
        }


# --------------------------------------------------------------------------
# YouTube (yt-dlp)
# --------------------------------------------------------------------------

YOUTUBE_SUB_LANGS = {
    "uk": "Українська", "en": "English", "ru": "Русский",
    "pl": "Polski", "de": "Deutsch", "fr": "Français",
    "es": "Español", "it": "Italiano", "ja": "日本語",
}


def _youtube_channel(info):
    return str(info.get("channel") or info.get("uploader") or "").strip()


def _youtube_url_from_entry(entry):
    url = ytdlp.canonical_url(entry.get("url"))
    if url:
        return url
    vid = str(entry.get("id") or "").strip()
    if ytdlp.VIDEO_ID_RE.match(vid):
        return "https://www.youtube.com/watch?v=" + vid
    return None


def _youtube_playlist_payload(info):
    channel = _youtube_channel(info)
    raw_entries = info.get("entries")
    if not isinstance(raw_entries, list):
        raw_entries = []
    entries = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        url = _youtube_url_from_entry(entry)
        if not url:
            continue
        title = str(entry.get("title") or "YouTube").strip()
        if title in ("[Deleted video]", "[Private video]"):
            continue
        entries.append({
            "url": url,
            "title": title,
            "channel": _youtube_channel(entry) or channel,
            "duration_text": ytdlp.format_duration(entry.get("duration")),
        })
    total = info.get("playlist_count")
    if not isinstance(total, int):
        total = info.get("n_entries")
    if not isinstance(total, int):
        total = len(raw_entries)
    return {
        "title": str(info.get("title") or "Плейлист YouTube").strip(),
        "channel": channel,
        "entries": entries,
        "total": total,
        "truncated": len(raw_entries) < total,
    }


def _is_youtube_mix(url):
    list_id = (urllib.parse.parse_qs(
        urllib.parse.urlsplit(url).query).get("list") or [""])[0]
    return list_id.upper().startswith("RD")


def _youtube_settings(settings):
    yt = (settings or {}).get("youtube") or {}
    try:
        quality = normalize_youtube_quality(yt.get("quality"))
    except ValueError:
        quality = "best"
    try:
        order = ytdlp.normalize_codec_order(yt.get("codec_order"))
    except ValueError:
        order = list(ytdlp.DEFAULT_CODEC_ORDER)
    return quality, order


class YoutubeProvider:
    name = "youtube"

    def resolve(self, settings, payload):
        query = str(payload.get("query") or "").strip()
        if not query:
            raise ValueError("Вкажіть назву або URL")
        url = ytdlp.canonical_url(query)
        if url:
            info = ytdlp.get_info(url)
            return {"kind": "video", "video": self._video_payload(info, url)}
        playlist_url = ytdlp.canonical_playlist_url(query)
        if playlist_url:
            if _is_youtube_mix(playlist_url):
                raise ValueError(
                    "YouTube-мікси (list=RD…) не підтримуються: список формується динамічно")
            playlist = _youtube_playlist_payload(
                ytdlp.get_playlist(playlist_url))
            if not playlist["entries"]:
                raise RuntimeError("Плейлист порожній або недоступний")
            return {"kind": "playlist", "playlist": playlist}
        if ytdlp.is_youtube_url(query):
            raise ValueError(
                "Підтримуються окремі відео та плейлисти (/playlist?list=…); канали не підтримуються")
        items = []
        for entry in ytdlp.search(query):
            item_url = _youtube_url_from_entry(entry)
            if not item_url:
                continue
            parts = [_youtube_channel(entry),
                     ytdlp.format_duration(entry.get("duration"))]
            items.append({
                "title": str(entry.get("title") or item_url),
                "info": " · ".join(p for p in parts if p),
                "url": item_url,
            })
        if not items:
            raise RuntimeError("Нічого не знайдено за запитом %r" % query)
        return {"kind": "results", "items": items[:20]}

    def _video_payload(self, info, url):
        channel = _youtube_channel(info)
        duration = info.get("duration")
        return {
            "provider": "youtube",
            "url": url,
            "title": str(info.get("title") or "YouTube").strip(),
            "channel": channel,
            "duration_text": ytdlp.format_duration(duration),
        }

    def stream(self, settings, payload):
        if payload.get("playlist"):
            formats = [{"name": "best"}]
            for height in (2160, 1440, 1080, 720, 480, 360):
                formats.append({"name": "%dp" % height, "height": height})
            codec_list = [
                {"name": name, "label": ytdlp.CODEC_LABELS[name]}
                for name in ytdlp.DEFAULT_CODEC_ORDER
            ]
            subs = [
                {"code": code, "title": title}
                for code, title in YOUTUBE_SUB_LANGS.items()
            ]
            return {
                "formats": formats,
                "codecs": codec_list,
                "subtitles": subs,
                "seasons": [],
                "default_season": None,
                "default_episode": None,
            }
        url = ytdlp.canonical_url(payload.get("url"))
        if not url:
            raise ValueError("Потрібен URL відео YouTube")
        info = ytdlp.get_info(url)
        heights = set()
        codecs = set()
        for fmt in info.get("formats") or []:
            if not isinstance(fmt, dict):
                continue
            kind = ytdlp.codec_kind(fmt.get("vcodec"))
            if kind:
                codecs.add(kind)
            if fmt.get("vcodec") in (None, "none"):
                continue
            try:
                height = int(fmt.get("height") or 0)
            except (TypeError, ValueError):
                height = 0
            if height > 0:
                heights.add(height)
        formats = [{"name": "best"}]
        for height in sorted(heights, reverse=True):
            formats.append({"name": "%dp" % height, "height": height})
        codec_list = [
            {"name": name, "label": ytdlp.CODEC_LABELS[name]}
            for name in ytdlp.DEFAULT_CODEC_ORDER if name in codecs
        ]
        subs = []
        for code in sorted((info.get("subtitles") or {}).keys()):
            if not re.match(r"^[A-Za-z0-9_-]+$", str(code)):
                continue
            title = YOUTUBE_SUB_LANGS.get(
                str(code).split("-")[0], str(code))
            subs.append({"code": code, "title": title})
        return {
            "formats": formats,
            "codecs": codec_list,
            "subtitles": subs,
            "seasons": [],
            "default_season": None,
            "default_episode": None,
        }

    def build_tasks(self, settings, payload):
        default_quality, codec_order = _youtube_settings(settings)
        quality = str(payload.get("quality") or default_quality).strip() or "best"
        codec = ytdlp.validate_codec(payload.get("codec"))
        ytdlp.format_selector(quality, codec=codec, codec_order=codec_order)
        subs = _parse_subs(payload)
        for code in subs:
            if not re.match(r"^[A-Za-z0-9_-]+$", code):
                raise ValueError("Некоректний код субтитрів: %s" % code)
        entries = payload.get("entries")
        if entries is not None:
            if not isinstance(entries, list) or not entries:
                raise ValueError("Виберіть хоча б одне відео плейлиста")
            if len(entries) > ytdlp.PLAYLIST_MAX:
                raise ValueError(
                    "Забагато відео за раз (максимум %d)" % ytdlp.PLAYLIST_MAX)
            metas = []
            for raw in entries:
                if not isinstance(raw, dict):
                    raise ValueError("Некоректний елемент плейлиста")
                url = ytdlp.canonical_url(raw.get("url"))
                if not url:
                    raise ValueError("Некоректний URL відео YouTube")
                title = str(raw.get("title") or "YouTube").strip()
                metas.append({
                    "provider": self.name,
                    "title": title,
                    "name_base": hz.sanitize_filename(title),
                    "source_url": url,
                    "quality": quality,
                    "codec": codec,
                    "codec_order": list(codec_order),
                    "subs": list(subs),
                    "channel": str(raw.get("channel") or "").strip(),
                })
            return metas
        url = ytdlp.canonical_url(payload.get("url"))
        if not url:
            raise ValueError("Потрібен URL відео YouTube")
        info = ytdlp.get_info(url)
        title = str(info.get("title") or "YouTube").strip()
        return [{
            "provider": self.name,
            "title": title,
            "name_base": hz.sanitize_filename(title),
            "source_url": url,
            "quality": quality,
            "codec": codec,
            "codec_order": list(codec_order),
            "subs": subs,
            "channel": _youtube_channel(info),
        }]

    def prepare(self, settings, task):
        url = ytdlp.canonical_url(task.get("source_url"))
        if not url:
            raise ValueError("Потрібен URL відео YouTube")
        default_quality, default_order = _youtube_settings(settings)
        quality = str(task.get("quality") or default_quality).strip() or "best"
        codec = ytdlp.validate_codec(task.get("codec"))
        try:
            codec_order = ytdlp.normalize_codec_order(task.get("codec_order"))
        except ValueError:
            codec_order = default_order
        ytdlp.format_selector(quality, codec=codec, codec_order=codec_order)
        base = hz.sanitize_filename(task.get("name_base") or task.get("title"))
        filename = base + ".mp4"
        return {
            "kind": "ytdlp",
            "source_url": url,
            "quality": quality,
            "codec": codec,
            "codec_order": codec_order,
            "subs": list(task.get("subs") or []),
            "dest_rel": filename,
            "file_name": filename,
            "title": task.get("title") or base,
            "actual_quality": None if quality == "best" else quality,
            "subtitles": [],
        }


# --------------------------------------------------------------------------
# Filmix (сайтовий player-data + #2-декодер; пошук через мобільний API)
# --------------------------------------------------------------------------

FILMIX_DEFAULT_MIRROR = "https://filmix.gg"
FILMIX_SEARCH_API = "http://filmixapp.cyou/api/v2"
FILMIX_DEVICE = {
    "user_dev_id": "abcdef0123456789",
    "user_dev_name": "hdrezka-web",
    "user_dev_vendor": "Xiaomi",
    "user_dev_os": "11",
    "user_dev_apk": "2.0.9",
}
FILMIX_MAX_QUALITY = 720
FILMIX_GARBAGE_CHUNKS = (
    "MTluMWlLQnI4OXVic2tTNXpU",
    "Mm93S0RVb0d6c3VMTkV5aE54",
    "SURhQnQwOEM5V2Y3bFlyMGVI",
    "bE5qSTlWNVUxZ01uc3h0NFFy",
    "bzl3UHQwaWk0MkdXZVM3TDdB",
)
_FILMIX_FILE_RE = re.compile(r"\[([^\]]+)\]([^,\[]+)")


def _remove_filmix_chunk(text, chunk):
    if chunk in text:
        return text.replace(chunk, "", 1), True
    floor = max(4, len(chunk) // 4)
    for k in range(len(chunk) - 1, floor - 1, -1):
        prefix, suffix = chunk[:k], chunk[k:]
        pi = text.find(prefix)
        if pi < 0:
            continue
        si = text.find(suffix, pi + len(prefix))
        if si < 0:
            continue
        return text[:pi] + text[pi + len(prefix):si] + text[si + len(suffix):], True
    return text, False


def filmix_decode(encoded):
    text = str(encoded or "").strip()
    if not text.startswith("#2"):
        raise ValueError("Filmix: рядок не у форматі #2")
    text = re.sub(r"[:<]", "", text[2:])
    remaining = list(FILMIX_GARBAGE_CHUNKS)
    while remaining:
        progressed = False
        for chunk in list(remaining):
            if chunk in text:
                text = text.replace(chunk, "", 1)
                remaining.remove(chunk)
                progressed = True
        if not progressed:
            break
    if remaining:
        for order in itertools.permutations(remaining):
            candidate = text
            ok = True
            for chunk in order:
                candidate, found = _remove_filmix_chunk(candidate, chunk)
                if not found:
                    ok = False
                    break
            if ok:
                text = candidate
                remaining = []
                break
        else:
            raise ValueError("Filmix: не вдалося декодувати #2 (маркери могли змінитися)")
    pad = (-len(text)) % 4
    if pad:
        text += "=" * pad
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError("Filmix: помилка base64 у #2: %s" % e)
    for byte in raw:
        if byte < 0x20 and byte not in (9, 10, 13) or byte == 0x7F:
            raise ValueError("Filmix: декодований #2 містить керуючі байти")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError("Filmix: #2 не є текстом UTF-8: %s" % e)


def _filmix_label_to_quality(label):
    norm = str(label or "").strip().upper()
    if "4K" in norm or "UHD" in norm:
        return 2160
    match = re.search(r"\d+", norm)
    if match:
        value = int(match.group(0))
        if value > 0:
            return value
    return None


def parse_filmix_file_field(raw):
    out = {}
    for match in _FILMIX_FILE_RE.finditer(str(raw or "")):
        quality = _filmix_label_to_quality(match.group(1))
        if quality:
            out[quality] = match.group(2).strip()
    return out


def parse_filmix_manifest(data):
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list) or not data:
        raise RuntimeError("Filmix: порожній manifest")
    entries = [item for item in data if isinstance(item, dict)]
    if not entries:
        raise RuntimeError("Filmix: manifest не містить записів")
    has_folder = any(isinstance(item.get("folder"), list) and item["folder"]
                     for item in entries)
    if not has_folder:
        entry = entries[0]
        qualities = parse_filmix_file_field(entry.get("file") or "")
        if not qualities:
            raise RuntimeError("Filmix: у manifest немає якостей")
        return {
            "movie": {
                "title": str(entry.get("title") or "").strip(),
                "id": str(entry.get("id") or "").strip(),
                "qualities": qualities,
            },
            "seasons": None,
        }
    seasons = {}
    for index, season in enumerate(entries):
        title = str(season.get("title") or "").strip()
        match = re.search(r"\d+", title)
        season_num = int(match.group(0)) if match else index + 1
        episodes = {}
        folder = season.get("folder")
        if not isinstance(folder, list):
            continue
        for ep_index, ep in enumerate(folder):
            if not isinstance(ep, dict):
                continue
            ep_title = str(ep.get("title") or "").strip()
            ep_id = str(ep.get("id") or "").strip()
            qualities = parse_filmix_file_field(ep.get("file") or "")
            if not qualities:
                continue
            em = re.match(r"^s\d+e(\d+)$", ep_id, re.I)
            if not em:
                em = re.search(r"(?:серия|эпизод|episode|ep)\s*(\d+)", ep_title, re.I)
            ep_num = int(em.group(1)) if em else ep_index + 1
            episodes[ep_num] = {
                "title": ep_title or ep_id or ("Серія %d" % ep_num),
                "id": ep_id,
                "qualities": qualities,
            }
        if episodes:
            seasons[season_num] = {
                "name": title or ("Сезон %d" % season_num),
                "episodes": episodes,
            }
    if not seasons:
        raise RuntimeError("Filmix: manifest не містить серій")
    return {"movie": None, "seasons": seasons}


def parse_filmix_manifest_text(raw_json):
    try:
        data = json.loads(raw_json)
    except ValueError as e:
        raise RuntimeError("Filmix: некоректний JSON manifest: %s" % e)
    return parse_filmix_manifest(data)


def filmix_quality_name(quality):
    if quality >= 2160:
        return "4K"
    return "%dp" % quality


def filmix_select_quality(qualities, requested="best"):
    available = sorted(q for q in qualities if q <= FILMIX_MAX_QUALITY)
    if not available:
        raise RuntimeError(
            "Filmix: немає якості до %dp (вищі доступні лише з Pro-акаунтом)" %
            FILMIX_MAX_QUALITY)
    req = str(requested or "best").strip().lower()
    if req in ("", "best", "max", "auto"):
        return max(available)
    match = re.match(r"^(\d+)(?:p)?$", req)
    if not match:
        raise ValueError("Некоректна бажана якість Filmix: %s" % requested)
    want = int(match.group(1))
    if want > FILMIX_MAX_QUALITY:
        raise RuntimeError(
            "Filmix: якість %dp доступна лише з Pro-акаунтом; оберіть до %dp" %
            (want, FILMIX_MAX_QUALITY))
    if want in qualities:
        return want
    lower = [q for q in available if q <= want]
    if lower:
        return max(lower)
    raise RuntimeError("Filmix: якість %dp недоступна. Доступні: %s" % (
        want, ", ".join(filmix_quality_name(q) for q in available)))


def _decode_filmix_bytes(raw, charset=None):
    if charset:
        try:
            return raw.decode(charset)
        except (LookupError, UnicodeDecodeError):
            pass
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1251", "replace")


def _meta_content(doc, prop):
    for tag in re.findall(r"<meta\b[^>]*>", doc, re.I):
        if re.search(r'(?:property|name)=["\']%s["\']' % re.escape(prop), tag, re.I):
            match = re.search(r'content=["\']([^"\']*)["\']', tag, re.I)
            if match:
                return html.unescape(match.group(1))
    return ""


def parse_filmix_page(doc, final_url):
    og_title = _meta_content(doc, "og:title").strip()
    title_tag = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", doc, re.I | re.S)
    if match:
        title_tag = html.unescape(re.sub(r"\s+", " ", match.group(1))).strip()
    raw_title = og_title or title_tag
    year = ""
    ym = re.search(
        r'itemprop=["\']copyrightYear["\'][^>]*>\s*((?:19|20)\d{2})', doc, re.I)
    if not ym:
        ym = re.search(r"Год:.*?((?:19|20)\d{2})", doc, re.I | re.S)
    if not ym:
        for source in (og_title, title_tag):
            ym = re.search(r"\b((?:19|20)\d{2})\b", source)
            if ym:
                break
    if ym:
        year = ym.group(1)
    title = re.split(r"\s+смотреть\b", raw_title, maxsplit=1)[0].strip()
    title = re.sub(r"\s*\(\s*(?:19|20)\d{2}\s*\)\s*$", "", title).strip()
    if not title:
        title = title_tag or "Filmix"
    path = urllib.parse.urlsplit(final_url).path
    series = bool(re.search(r"/seria(?:/|$)", path, re.I)) or bool(
        re.search(r"сериал|сезон", raw_title, re.I))
    return {"title": title, "year": year, "series": series}


def extract_filmix_post_id(url):
    try:
        parsed = urllib.parse.urlsplit(str(url or ""))
    except ValueError:
        return None
    match = re.search(r"/(\d+)-[^/]*\.html", parsed.path, re.I)
    if match:
        return int(match.group(1))
    match = re.match(r"^/play/(\d+)/?$", parsed.path, re.I)
    if match:
        return int(match.group(1))
    return None


class FilmixClient:
    """Сесія сайту Filmix (cookie jar + браузерні заголовки)."""

    def __init__(self, mirror=FILMIX_DEFAULT_MIRROR, timeout=30):
        self.mirror = normalize_mirror(mirror)
        self.timeout = timeout
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self.headers = {
            "User-Agent": hz.UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,uk;q=0.8,en;q=0.7",
        }

    def open(self, req):
        return self.opener.open(req, timeout=self.timeout)

    def get_text(self, url, headers=None, limit=2 * 1024 * 1024):
        merged = dict(self.headers)
        if headers:
            merged.update(headers)
        req = urllib.request.Request(url, headers=merged)
        with self.open(req) as resp:
            raw = resp.read(limit)
            final = resp.geturl()
            charset = None
            try:
                charset = resp.headers.get_content_charset()
            except Exception:
                charset = None
        return _decode_filmix_bytes(raw, charset), final

    def load_post_page(self, page_url):
        return self.get_text(page_url, limit=4 * 1024 * 1024)

    def player_data(self, post_id, referer=""):
        if not referer:
            _, referer = self.load_post_page("%s/play/%s" % (self.mirror, post_id))
        parsed = urllib.parse.urlsplit(self.mirror)
        origin = "%s://%s" % (parsed.scheme, parsed.netloc)
        headers = dict(self.headers)
        headers.update({
            "X-Requested-With": "XMLHttpRequest",
            "Origin": origin,
            "Referer": referer,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
        })
        form = urllib.parse.urlencode({
            "post_id": str(post_id), "showfull": "true"}).encode("utf-8")
        target = "%s/api/movies/player-data?t=%d" % (
            self.mirror, int(time.time() * 1000))
        req = urllib.request.Request(target, data=form, headers=headers, method="POST")
        with self.open(req) as resp:
            raw = resp.read(4 * 1024 * 1024)
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise RuntimeError("Filmix: некоректна відповідь player-data")
        if not isinstance(payload, dict) or payload.get("type") != "success":
            raise RuntimeError("Filmix: player-data повернув помилку")
        message = payload.get("message")
        tr = (message or {}).get("translations") if isinstance(message, dict) else None
        if not isinstance(tr, dict):
            raise RuntimeError("Filmix: player-data без translations")
        if tr.get("lv"):
            raise RuntimeError("Filmix: контент заблоковано правовласником")
        video = tr.get("video")
        if not isinstance(video, dict) or not video:
            raise RuntimeError(
                "Filmix: player-data не повернув озвучок (сторінка не прогріта "
                "або контент недоступний)")
        return {str(name): str(value) for name, value in video.items()
                if isinstance(value, str)}

    def fetch_playlist(self, encoded, referer=""):
        decoded = filmix_decode(encoded).strip()
        if decoded.startswith("["):
            qualities = parse_filmix_file_field(decoded)
            if not qualities:
                raise RuntimeError("Filmix: у відповіді немає якостей")
            return {
                "movie": {"title": "", "id": "", "qualities": qualities},
                "seasons": None,
            }
        headers = {"Accept": "*/*"}
        if referer:
            headers["Referer"] = referer
        body, _ = self.get_text(decoded, headers=headers, limit=8 * 1024 * 1024)
        return parse_filmix_manifest_text(filmix_decode(body.strip()))


def make_filmix_client(settings):
    fm = (settings or {}).get("filmix") or {}
    return FilmixClient(fm.get("mirror") or FILMIX_DEFAULT_MIRROR, timeout=30)


def test_filmix_mirror(mirror):
    value = normalize_mirror(mirror)
    started = time.monotonic()
    client = FilmixClient(value, timeout=20)
    text, _ = client.get_text(value + "/", limit=64 * 1024)
    if not text.strip():
        raise RuntimeError("Дзеркало Filmix повернуло порожню сторінку")
    ms = int((time.monotonic() - started) * 1000)
    return {"ok": True, "latency_ms": ms,
            "message": "Дзеркало Filmix доступне (%d мс)" % ms}


def filmix_search(query):
    text = str(query or "").strip()
    if not text:
        raise ValueError("Вкажіть назву або URL")
    params = dict(FILMIX_DEVICE)
    params["story"] = text
    url = "%s/search?%s" % (FILMIX_SEARCH_API, urllib.parse.urlencode(params))
    req = urllib.request.Request(url, headers={"User-Agent": ""})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read(4 * 1024 * 1024)
    except urllib.error.URLError as e:
        raise RuntimeError("Filmix: пошук недоступний: %s" % e)
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise RuntimeError("Filmix: некоректна відповідь пошуку")
    if not isinstance(data, list):
        message = data.get("message") if isinstance(data, dict) else ""
        raise RuntimeError("Filmix: пошук не вдався" + (": %s" % message if message else ""))
    return [item for item in data if isinstance(item, dict)]


def _filmix_translators(video_map):
    translators = [{"id": name, "name": name} for name in video_map]
    return sorted_translations(translators)


def _filmix_formats(playlist):
    if playlist.get("movie"):
        qualities = set(playlist["movie"].get("qualities") or {})
    else:
        qualities = set()
        for season in (playlist.get("seasons") or {}).values():
            for episode in (season.get("episodes") or {}).values():
                qualities.update((episode.get("qualities") or {}).keys())
    available = sorted((q for q in qualities if q <= FILMIX_MAX_QUALITY), reverse=True)
    if not available:
        raise RuntimeError(
            "Filmix: немає якостей до %dp (вищі доступні лише з Pro-акаунтом)" %
            FILMIX_MAX_QUALITY)
    return [{"name": filmix_quality_name(q), "premium": False, "hls_only": False}
            for q in available]


class FilmixProvider:
    name = "filmix"

    def resolve(self, settings, payload):
        query = str(payload.get("query") or "").strip()
        if not query:
            raise ValueError("Вкажіть назву або URL")
        if re.match(r"^https?://", query, re.I):
            return {"kind": "video", "video": self._load_video(settings, query)}
        results = filmix_search(query)
        if not results:
            raise RuntimeError("Нічого не знайдено за запитом %r" % query)
        if len(results) == 1:
            url = self._result_url(settings, results[0])
            if not url:
                raise RuntimeError("Filmix: результат пошуку без URL")
            return {"kind": "video", "video": self._load_video(settings, url)}
        items = []
        for item in results[:30]:
            url = self._result_url(settings, item)
            if not url:
                continue
            title = str(item.get("title") or "").strip() or url
            parts = []
            if item.get("year"):
                parts.append(str(item["year"]))
            if item.get("section") == 7:
                parts.append("серіал")
            if item.get("quality"):
                parts.append(str(item["quality"]))
            items.append({"title": title, "info": " · ".join(parts), "url": url})
        if not items:
            raise RuntimeError("Нічого не знайдено за запитом %r" % query)
        return {"kind": "results", "items": items}

    def _result_url(self, settings, item):
        try:
            post_id = int(item.get("id"))
        except (TypeError, ValueError):
            return ""
        alt = str(item.get("alt_name") or "").strip()
        if not alt:
            fm = (settings or {}).get("filmix") or {}
            mirror = fm.get("mirror") or FILMIX_DEFAULT_MIRROR
            return "%s/play/%d" % (mirror, post_id)
        fm = (settings or {}).get("filmix") or {}
        mirror = (fm.get("mirror") or FILMIX_DEFAULT_MIRROR).rstrip("/")
        kind = "seria" if item.get("section") == 7 else "film"
        return "%s/%s/%d-%s.html" % (mirror, kind, post_id, alt)

    def _load_video(self, settings, page_url):
        url = validate_direct_url(page_url)
        client = make_filmix_client(settings)
        text, final = client.load_post_page(url)
        post_id = extract_filmix_post_id(final) or extract_filmix_post_id(url)
        if not post_id:
            raise ValueError("Не вдалося визначити ID відео Filmix з URL")
        info = parse_filmix_page(text, final)
        video_map = client.player_data(post_id, referer=final)
        translators = _filmix_translators(video_map)
        default_id = translators[0]["id"] if translators else ""
        return {
            "provider": self.name,
            "url": final,
            "title": info["title"],
            "orig": "",
            "year": info["year"],
            "series": bool(info["series"]),
            "translators": translators,
            "default_translator": default_id,
        }

    def _load_playlist(self, settings, page_url, translator_id, translator_name=""):
        url = validate_direct_url(page_url)
        client = make_filmix_client(settings)
        text, final = client.load_post_page(url)
        post_id = extract_filmix_post_id(final) or extract_filmix_post_id(url)
        if not post_id:
            raise ValueError("Не вдалося визначити ID відео Filmix з URL")
        info = parse_filmix_page(text, final)
        video_map = client.player_data(post_id, referer=final)
        tid = str(translator_id or "")
        if not tid:
            translators = _filmix_translators(video_map)
            tid = translators[0]["id"] if translators else ""
        if tid not in video_map:
            raise RuntimeError("Озвучку «%s» не знайдено на сторінці" %
                               (translator_name or tid))
        playlist = client.fetch_playlist(video_map[tid], referer=final)
        return client, final, post_id, info, tid, playlist

    def stream(self, settings, payload):
        page_url = str(payload.get("url") or "").strip()
        if not page_url:
            raise ValueError("Немає URL відео")
        _, final, _, _, _, playlist = self._load_playlist(
            settings, page_url, payload.get("translator_id"),
            payload.get("translator_name", ""))
        formats = _filmix_formats(playlist)
        seasons_out = []
        default_season = None
        default_episode = None
        seasons = playlist.get("seasons")
        if seasons:
            for season_num in sorted(seasons):
                season = seasons[season_num]
                seasons_out.append({
                    "season": season_num,
                    "name": season.get("name") or ("Сезон %d" % season_num),
                    "episodes": len(season.get("episodes") or {}),
                })
            default_season = sorted(seasons)[0]
            eps = sorted(seasons[default_season].get("episodes") or {})
            default_episode = eps[0] if eps else None
        return {
            "formats": formats,
            "subtitles": [],
            "seasons": seasons_out,
            "default_season": default_season,
            "default_episode": default_episode,
        }

    def build_tasks(self, settings, payload):
        page_url = str(payload.get("url") or "").strip()
        if not page_url:
            raise ValueError("Немає URL відео")
        fm_settings = settings.get("filmix") or {}
        quality = str(payload.get("quality") or fm_settings.get("quality")
                      or "best").strip() or "best"
        translator_id = str(payload.get("translator_id") or "")
        if not translator_id:
            raise RuntimeError("Оберіть озвучку")
        _, final, post_id, info, tid, playlist = self._load_playlist(
            settings, page_url, translator_id)
        seasons = playlist.get("seasons")
        if seasons:
            selection = {}
            for season_num, season in seasons.items():
                selection[season_num] = {
                    "name": season.get("name") or ("Сезон %d" % season_num),
                    "episodes": {
                        ep_num: ep.get("title") or ""
                        for ep_num, ep in (season.get("episodes") or {}).items()
                    },
                }
            pairs = select_episode_pairs(
                selection, payload.get("season", "all"),
                payload.get("episodes", "all"))
            first_entry = seasons[pairs[0][0]]["episodes"][pairs[0][1]]
        else:
            pairs = [(None, None, "")]
            movie = playlist.get("movie")
            if not movie:
                raise RuntimeError("Filmix: не знайдено відео")
            first_entry = movie
        filmix_select_quality(first_entry.get("qualities") or {}, quality)
        base = info["title"]
        if info.get("year"):
            base = "%s (%s)" % (base, info["year"])
        series = bool(seasons)
        series_dir = hz.sanitize_filename(base) if series else ""
        source_url = final
        tasks = []
        for season, episode, episode_title in pairs:
            if series:
                name_base = "%s - S%02dE%02d" % (base, season, episode)
                title = name_base
                if episode_title:
                    title += " — " + episode_title
            else:
                name_base = base
                title = base
            tasks.append({
                "provider": self.name,
                "title": title,
                "name_base": name_base,
                "series_dir": series_dir,
                "source_url": source_url,
                "post_id": post_id,
                "translator_id": tid,
                "translator_name": tid,
                "quality": quality,
                "season": season,
                "episode": episode,
                "subs": [],
            })
        return tasks

    def prepare(self, settings, task):
        fm_settings = settings.get("filmix") or {}
        page_url = str(task.get("source_url") or "").strip()
        if not page_url:
            raise ValueError("Немає URL відео")
        tid = str(task.get("translator_id") or "")
        client, final, _, _, tid, playlist = self._load_playlist(
            settings, page_url, tid, task.get("translator_name", ""))
        seasons = playlist.get("seasons")
        if seasons:
            try:
                season = int(task.get("season"))
                episode = int(task.get("episode"))
            except (TypeError, ValueError):
                raise RuntimeError("Некоректний сезон або серія")
            sea = seasons.get(season)
            if not sea or episode not in (sea.get("episodes") or {}):
                raise RuntimeError("У сезоні %d немає серії %s" % (season, episode))
            entry = sea["episodes"][episode]
        else:
            entry = playlist.get("movie")
            if not entry:
                raise RuntimeError("Filmix: не знайдено відео")
        requested = task.get("quality") or fm_settings.get("quality") or "best"
        quality = filmix_select_quality(entry.get("qualities") or {}, requested)
        url = entry["qualities"][quality]
        qname = filmix_quality_name(quality)
        translator_name = task.get("translator_name") or tid
        filename = hz.sanitize_filename("%s - %s [%s].mp4" % (
            task.get("name_base") or task.get("title") or "video",
            translator_name, qname))
        folder = task.get("series_dir") or ""
        dest_rel = posixpath.join(folder, filename) if folder else filename
        return {
            "urls": [url],
            "referer": final,
            "opener": client.open,
            "dest_rel": dest_rel,
            "subtitles": [],
            "actual_quality": qname,
            "file_name": filename,
            "title": task.get("title") or filename,
        }


# --------------------------------------------------------------------------
# Прямий URL
# --------------------------------------------------------------------------

CONTENT_TYPE_EXT = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/quicktime": ".mov",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "application/zip": ".zip",
    "application/pdf": ".pdf",
}


def validate_direct_url(url):
    value = str(url or "").strip()
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL має починатися з http:// або https://")
    return value


def _filename_from_disposition(header):
    if not header:
        return ""
    match = re.search(r"filename\*\s*=\s*(?:UTF-8'')?([^;]+)", header, re.I)
    if match:
        return urllib.parse.unquote(match.group(1).strip().strip('"'))
    match = (re.search(r'filename\s*=\s*"([^"]+)"', header, re.I) or
             re.search(r"filename\s*=\s*([^;]+)", header, re.I))
    if match:
        return match.group(1).strip().strip('"')
    return ""


def _probe_direct(url):
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": hz.UA, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            size = None
            content_range = resp.headers.get("Content-Range") or ""
            if "/" in content_range:
                tail = content_range.rsplit("/", 1)[1].strip()
                if tail.isdigit():
                    size = int(tail)
            if size is None:
                length = (resp.headers.get("Content-Length") or "").strip()
                if length.isdigit():
                    size = int(length)
            return {
                "final_url": resp.geturl(),
                "content_type": (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower(),
                "disposition": resp.headers.get("Content-Disposition") or "",
                "size": size,
            }
    except Exception:
        return {}


def probe_url(url):
    value = validate_direct_url(url)
    info = _probe_direct(value)
    if not info:
        raise RuntimeError("Не вдалося отримати інформацію про файл за URL")
    filename = _direct_filename({"url": value, "filename": None}, info)
    return {
        "url": value,
        "final_url": info.get("final_url") or value,
        "filename": filename,
        "content_type": info.get("content_type") or "",
        "size": info.get("size"),
    }


def _direct_filename(task, probe):
    name = str(task.get("filename") or "").strip()
    if name:
        name = hz.sanitize_filename(os.path.basename(name.replace("\\", "/")))
    else:
        candidates = []
        cd_name = _filename_from_disposition(probe.get("disposition"))
        if cd_name:
            candidates.append(cd_name)
        final_url = probe.get("final_url") or task["url"]
        raw_path = urllib.parse.urlsplit(final_url).path
        base = urllib.parse.unquote(raw_path.rsplit("/", 1)[-1])
        if base:
            candidates.append(base)
        for candidate in candidates:
            clean = hz.sanitize_filename(
                os.path.basename(candidate.replace("\\", "/")))
            if clean:
                name = clean
                break
        if not name:
            name = "download"
    if "." not in name:
        ext = CONTENT_TYPE_EXT.get(probe.get("content_type") or "")
        if ext:
            name += ext
    return hz.sanitize_filename(name)


def _open_direct(req):
    return urllib.request.urlopen(req, timeout=30)


class DirectProvider:
    name = "direct"

    def resolve(self, settings, payload):
        raise RuntimeError("Прямий URL додається одразу")

    def stream(self, settings, payload):
        raise RuntimeError("Прямий URL не має вибору озвучки/якості")

    def build_tasks(self, settings, payload):
        url = validate_direct_url(payload.get("url"))
        filename = str(payload.get("filename") or "").strip()
        if filename:
            filename = hz.sanitize_filename(
                os.path.basename(filename.replace("\\", "/")))
        path_name = urllib.parse.unquote(
            urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
        title = filename or path_name or url
        return [{
            "provider": self.name,
            "title": title,
            "url": url,
            "filename": filename or None,
        }]

    def prepare(self, settings, task):
        url = validate_direct_url(task["url"])
        probe = _probe_direct(url)
        filename = _direct_filename(task, probe)
        parsed = urllib.parse.urlsplit(url)
        referer = "%s://%s/" % (parsed.scheme, parsed.netloc)
        return {
            "urls": [url],
            "referer": referer,
            "opener": _open_direct,
            "dest_rel": filename,
            "subtitles": [],
            "actual_quality": None,
            "file_name": filename,
            "title": filename,
        }


PROVIDERS = {
    HdrezkaProvider.name: HdrezkaProvider(),
    YoutubeProvider.name: YoutubeProvider(),
    FilmixProvider.name: FilmixProvider(),
    DirectProvider.name: DirectProvider(),
}


def get_provider(name):
    provider = PROVIDERS.get(str(name or ""))
    if provider is None:
        raise ValueError("Невідомий провайдер: %s" % name)
    return provider
