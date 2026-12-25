#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hdrezka.py — консольний завантажувач з HDrezka для Synology DSM.

Лише стандартна бібліотека Python 3.8+. Скрипт можна запускати просто на NAS:
    python3 hdrezka.py search "матрица"
    python3 hdrezka.py info "матрица"
    python3 hdrezka.py download "матрица"
    python3 hdrezka.py download <url> -t 1 -q best
"""

import argparse
import base64
import getpass
import gzip
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_MIRROR = os.environ.get("HDREZKA_MIRROR", "https://hdrezka.me")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# Солі, якими сайт обфускує base64-посилання в старому форматі (як у go-hdrezka).
SALTS = [
    "IyMjI14hISMjIUBA", "QEBAQEAhIyMhXl5e",
    "JCQhIUAkJEBeIUAjJCRA", "JCQjISFAIyFAIyM=", "Xl5eIUAjIyEhIyM=",
]
SALT_FALLBACK_LEN = 16


# --------------------------------------------------------------------------
# Дрібні helpers
# --------------------------------------------------------------------------

def human_size(n):
    if n is None or n < 0:
        return "?"
    units = ["B", "KB", "MB", "GB", "TB"]
    v = float(n)
    for u in units:
        if v < 1024 or u == units[-1]:
            return ("%d %s" % (v, u)) if u == "B" else ("%.1f %s" % (v, u))
        v /= 1024.0


def strip_tags(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def sanitize_filename(name):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    # Обрізати за байтами, щоб не перевищити 255 байт на btrfs/ext4.
    while len(name.encode("utf-8")) > 200:
        name = name[:-1]
    return name or "video"


def parse_range(spec, what="значення"):
    """'1,3-5' -> [1, 3, 4, 5]."""
    out = set()
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            if not a.isdigit() or not b.isdigit():
                raise ValueError("Некоректний діапазон %s: %r" % (what, spec))
            a, b = int(a), int(b)
            if a > b:
                raise ValueError("Некоректний діапазон %s: %r" % (what, spec))
            out.update(range(a, b + 1))
        elif part.isdigit():
            out.add(int(part))
        else:
            raise ValueError("Некоректний діапазон %s: %r" % (what, spec))
    return sorted(out)


def read_text(resp):
    data = resp.read()
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    if enc == "gzip" or data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    return data.decode("utf-8", "replace")


def decode_url(s):
    """Розкодувати url із відповіді get_cdn_series (новий або старий формат)."""
    s = (s or "").strip()
    if s.startswith("[") or s.startswith("http"):
        return s
    if s.startswith("#h"):
        s = s[2:]
    while "//_//" in s:
        i = s.index("//_//")
        after = s[i + 5:]
        for salt in SALTS:
            if after.startswith(salt):
                s = s[:i] + after[len(salt):]
                break
        else:
            s = s[:i] + after[SALT_FALLBACK_LEN:]
    try:
        pad = "=" * (-len(s) % 4)
        return base64.b64decode(s + pad).decode("utf-8")
    except Exception:
        return s


def parse_streams(raw):
    """'[360p]url1 or url2,[480p]url3' -> {quality: {mp4: [], hls: [], premium: bool}}."""
    formats = {}
    tags = list(re.finditer(r"\[([^\]]+)\]", raw or ""))
    for i, m in enumerate(tags):
        end = tags[i + 1].start() if i + 1 < len(tags) else len(raw)
        label_raw = m.group(1)
        name = strip_tags(label_raw)
        if not name:
            continue
        url_part = raw[m.end():end].strip().rstrip(",").strip()
        urls = [u.strip() for u in url_part.split(" or ") if u.strip()]
        mp4, hls = [], []
        for u in urls:
            if ":hls:manifest.m3u8" in u or ":hls:" in u or u.endswith(".m3u8"):
                if u not in hls:
                    hls.append(u)
            else:
                if u not in mp4:
                    mp4.append(u)
        if not mp4 and hls:
            direct = hls[0].split(":hls:")[0]
            if direct.startswith("http"):
                mp4.append(direct)
        formats[name] = {
            "mp4": mp4,
            "hls": hls,
            "premium": "pjs-prem-quality" in label_raw or "prem-icon" in label_raw,
        }
    return formats


def parse_subtitles(sub_raw, lns):
    if not sub_raw or sub_raw in ("false", "0", "None"):
        return []
    lns = lns if isinstance(lns, dict) else {}
    out, seen = [], set()
    for m in re.finditer(r"\[([^\]]+)\]\s*([^,\[]+)", str(sub_raw)):
        title = m.group(1).strip()
        url = m.group(2).strip()
        if " or " in url:
            url = url.split(" or ")[-1].strip()
        if not url.startswith("http"):
            continue
        code = lns.get(title) or title
        code = re.sub(r"[^A-Za-z0-9_-]+", "", str(code)) or "sub"
        key = (code, url)
        if key in seen:
            continue
        seen.add(key)
        out.append({"code": code, "title": title, "url": url})
    return out


def quality_resolution(name):
    m = re.match(r"\s*(\d+)", name or "")
    return int(m.group(1)) if m else -1


def quality_sort_key(name):
    low = (name or "").lower()
    ultra = 1 if "ultra" in low else 0
    return (quality_resolution(name), ultra, low)


def sorted_qualities(formats):
    return sorted(formats.keys(), key=quality_sort_key, reverse=True)


def resolve_quality(formats, requested):
    """Повертає (quality_name, is_premium_format). Для 'best' пропускає premium."""
    names = sorted_qualities(formats)
    if not names:
        raise RuntimeError("Сайт не повернув жодної якості відео")
    req = (requested or "").strip()
    if not req or req.lower() in ("best", "max", "auto"):
        free = [n for n in names if not formats[n]["premium"]]
        if free:
            return free[0], False
        return names[0], True
    for n in names:
        if n.lower() == req.lower():
            return n, formats[n]["premium"]
    res = quality_resolution(req)
    if res >= 0:
        same = [n for n in names if quality_resolution(n) == res]
        free = [n for n in same if not formats[n]["premium"]]
        if free:
            return free[0], False
        if same:
            return same[0], True
    raise RuntimeError("Якість %r недоступна. Доступні: %s" %
                       (requested, ", ".join(names)))


# --------------------------------------------------------------------------
# HTTP-клієнт
# --------------------------------------------------------------------------

class Client:
    def __init__(self, mirror=DEFAULT_MIRROR, timeout=40):
        self.mirror = mirror.rstrip("/")
        self.timeout = timeout
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self.headers = {
            "User-Agent": UA,
            "Accept-Language": "ru-RU,ru;q=0.9,uk;q=0.8,en;q=0.7",
            "Referer": self.mirror + "/",
        }

    def normalize(self, url):
        p = urllib.parse.urlparse(url.strip())
        if p.scheme in ("http", "https") and p.netloc:
            base = urllib.parse.urlparse(self.mirror)
            return urllib.parse.urlunparse(
                (base.scheme, base.netloc, p.path, p.params, p.query, ""))
        return self.mirror + ("/" + url.lstrip("/"))

    def open(self, req, timeout=None):
        return self.opener.open(req, timeout=timeout or self.timeout)

    def get_html(self, url):
        req = urllib.request.Request(self.normalize(url), headers=self.headers)
        with self.open(req) as r:
            raw = read_text(r)
            final = r.geturl()
        low = raw[:4000].lower()
        if ("проверяем, что вы не бот" in low or
                "anubis_challenge" in low or "just a moment" in low):
            raise RuntimeError(
                "Дзеркало %s показує анти-бот перевірку. Спробуйте --mirror "
                "https://hdrezka.me (або інше робоче дзеркало)." % self.mirror)
        return raw, final

    def ajax(self, data):
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers = dict(self.headers)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["X-Requested-With"] = "XMLHttpRequest"
        req = urllib.request.Request(
            self.mirror + "/ajax/get_cdn_series/", data=body, headers=headers)
        with self.open(req) as r:
            text = read_text(r)
        try:
            return json.loads(text)
        except ValueError:
            raise RuntimeError("Сайт повернув не JSON на ajax-запит: %s" %
                               strip_tags(text)[:200])

    def login(self, login, password):
        form = urllib.parse.urlencode({
            "login_name": login,
            "login_password": password,
            "login_not_save": "1",
            "login": "submit",
        }).encode("utf-8")
        headers = dict(self.headers)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["X-Requested-With"] = "XMLHttpRequest"
        headers["Referer"] = self.mirror + "/"
        req = urllib.request.Request(
            self.mirror + "/ajax/login/", data=form, headers=headers)
        try:
            with self.open(req) as r:
                text = read_text(r)
        except urllib.error.HTTPError as e:
            text = read_text(e)
            raise RuntimeError("Помилка входу (HTTP %s): %s" %
                               (e.code, strip_tags(text)[:200]))
        try:
            j = json.loads(text)
        except ValueError:
            j = None
        if isinstance(j, dict) and not j.get("success"):
            msg = j.get("message") or "невідома помилка"
            if isinstance(msg, dict):
                msg = "; ".join(str(v) for v in msg.values())
            raise RuntimeError("Не вдалося увійти: %s" % msg)
        if not any(c.name in ("dle_user_id", "PHPSESSID") for c in self.jar):
            raise RuntimeError("Вхід виконано, але cookies сесії не збереглися")

    def set_cookies(self, cookie_str):
        host = urllib.parse.urlparse(self.mirror).hostname
        for part in cookie_str.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if not k:
                continue
            c = http.cookiejar.Cookie(
                0, k, v, None, False, host, False, False, "/", True,
                False, None, False, None, None, {"HttpOnly": None})
            self.jar.set_cookie(c)


# --------------------------------------------------------------------------
# Розбір сторінки / AJAX
# --------------------------------------------------------------------------

def parse_attrs(text):
    return {k.lower(): html.unescape(v)
            for k, v in re.findall(r'([\w:-]+)\s*=\s*"([^"]*)"', text or "")}


def parse_video(raw, page_url):
    title_m = (re.search(r'<h1[^>]*itemprop="name"[^>]*>(.*?)</h1>', raw, re.S) or
               re.search(r"<h1[^>]*>(.*?)</h1>", raw, re.S))
    title = strip_tags(title_m.group(1)) if title_m else "Без назви"
    orig_m = re.search(
        r'<div[^>]*class="[^"]*b-post__origtitle[^"]*"[^>]*>(.*?)</div>', raw, re.S)
    orig = strip_tags(orig_m.group(1)) if orig_m else ""
    year_m = (re.search(r"/year/(\d{4})", raw) or
              re.search(r"Год выхода[^0-9]{0,80}(\d{4})", raw))
    year = year_m.group(1) if year_m else ""

    og_tag = ""
    for m in re.finditer(r"<meta\b[^>]*>", raw, re.I):
        if 'property="og:type"' in m.group(0):
            og_tag = m.group(0)
            break
    is_series = "video.tv_series" in og_tag

    id_m = re.search(r"initCDN(?:Series|Movies)Events\(\s*(\d+)\s*,\s*(\d+)", raw)
    if not id_m:
        id_m = re.search(r'id="post_id"[^>]*value="(\d+)"', raw)
    if not id_m:
        raise RuntimeError("Не вдалося визначити ID відео на сторінці")
    if id_m.lastindex and id_m.lastindex >= 2:
        video_id, default_tid = id_m.group(1), id_m.group(2)
    else:
        video_id, default_tid = id_m.group(1), ""

    translators, seen = [], set()
    for m in re.finditer(
            r'<a\b([^>]*\bdata-translator_id="[^"]*"[^>]*)>(.*?)</a>', raw, re.S):
        attrs = parse_attrs(m.group(1))
        tid = attrs.get("data-translator_id", "")
        camrip = attrs.get("data-camrip") or "0"
        ads = attrs.get("data-ads") or "0"
        director = attrs.get("data-director") or "0"
        key = (tid, camrip, ads, director)
        if not tid or key in seen:
            continue
        seen.add(key)
        name = (attrs.get("title") or strip_tags(m.group(2))).strip()
        translators.append({
            "id": tid,
            "name": name,
            "camrip": camrip,
            "ads": ads,
            "director": director,
            "premium": "b-prem_translator" in attrs.get("class", ""),
            "default": False,
        })

    if not translators:
        name = ""
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", raw, re.S):
            if "переводе" in strip_tags(tr).lower():
                tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
                if tds:
                    name = strip_tags(tds[-1])
                    break
        translators.append({
            "id": default_tid,
            "name": name or "Озвучка",
            "camrip": "0", "ads": "0", "director": "0",
            "premium": False, "default": True,
        })

    for t in translators:
        if (default_tid and t["id"] == default_tid and t["camrip"] == "0"
                and t["ads"] == "0" and t["director"] == "0"):
            t["default"] = True
            break
    if not any(t["default"] for t in translators):
        translators[0]["default"] = True

    return {
        "url": page_url,
        "id": video_id,
        "title": title,
        "orig": orig,
        "year": year,
        "series": is_series,
        "translators": translators,
    }


def get_episodes(client, video, tr):
    j = client.ajax({
        "id": video["id"],
        "translator_id": tr["id"],
        "action": "get_episodes",
    })
    if not j.get("success"):
        raise RuntimeError("Не вдалося отримати список серій: %s" %
                           (j.get("message") or "невідома помилка"))
    season_names = {}
    for m in re.finditer(r'<li[^>]*data-tab_id="(\d+)"[^>]*>(.*?)</li>',
                         str(j.get("seasons") or ""), re.S):
        season_names[int(m.group(1))] = strip_tags(m.group(2))
    episodes = {}
    for m in re.finditer(r"<li\b([^>]*)>(.*?)</li>", str(j.get("episodes") or ""), re.S):
        attrs = parse_attrs(m.group(1))
        if "b-simple_episode__item" not in attrs.get("class", ""):
            continue
        try:
            season = int(attrs.get("data-season_id", "0"))
            episode = int(attrs.get("data-episode_id", "0"))
        except ValueError:
            continue
        if season <= 0 or episode <= 0:
            continue
        episodes.setdefault(season, {})[episode] = (
            strip_tags(m.group(2)) or "Серия %d" % episode)
    out = {}
    for season in sorted(episodes):
        out[season] = {
            "name": season_names.get(season, "Сезон %d" % season),
            "episodes": dict(sorted(episodes[season].items())),
        }
    return out


def get_stream(client, video, tr, season=None, episode=None):
    data = {"id": video["id"], "translator_id": tr["id"]}
    if video["series"]:
        data.update({
            "season": str(season), "episode": str(episode),
            "action": "get_stream",
        })
    else:
        data.update({
            "is_camrip": tr.get("camrip", "0"),
            "is_ads": tr.get("ads", "0"),
            "is_director": tr.get("director", "0"),
            "action": "get_movie",
        })
    j = client.ajax(data)
    if not j.get("success") or not j.get("url"):
        raise RuntimeError("Не вдалося отримати потік: %s" %
                           (j.get("message") or "невідома помилка"))
    raw = decode_url(j["url"])
    formats = parse_streams(raw)
    return {
        "formats": formats,
        "subtitles": parse_subtitles(j.get("subtitle"), j.get("subtitle_lns")),
        "default_quality": j.get("quality"),
        "premium_content": j.get("premium_content"),
    }


def quick_search(client, query):
    url = client.mirror + "/engine/ajax/search.php?" + urllib.parse.urlencode(
        {"q": query})
    raw, _ = client.get_html(url)
    out = []
    for m in re.finditer(r"<li>\s*<a\s+href=\"([^\"]+)\"[^>]*>(.*?)</a>\s*</li>",
                         raw, re.S):
        href, inner = m.group(1), m.group(2)
        inner = re.sub(r'<span class="rating">.*?</span>', "", inner, flags=re.S)
        title_m = re.search(r'<span class="enty">(.*?)</span>', inner, re.S)
        title = strip_tags(title_m.group(1)) if title_m else strip_tags(inner)
        info = strip_tags(re.sub(r'<span class="enty">.*?</span>', "", inner, flags=re.S))
        out.append({"title": title, "info": info, "url": href})
    return out


def head_size(client, urls):
    for u in urls[:4]:
        try:
            req = urllib.request.Request(u, method="HEAD", headers={
                "User-Agent": UA, "Referer": client.mirror + "/"})
            with client.open(req, timeout=15) as r:
                ct = (r.headers.get("Content-Type") or "").lower()
                cl = r.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > 0 and (
                        "video" in ct or "octet-stream" in ct or not ct):
                    return int(cl)
        except Exception:
            pass
    for u in urls[:4]:
        try:
            req = urllib.request.Request(u, headers={
                "User-Agent": UA, "Referer": client.mirror + "/",
                "Range": "bytes=0-0"})
            with client.open(req, timeout=15) as r:
                cr = r.headers.get("Content-Range") or ""
                if "/" in cr:
                    total = cr.rsplit("/", 1)[1]
                    if total.isdigit() and int(total) > 0:
                        return int(total)
        except Exception:
            pass
    return None


# --------------------------------------------------------------------------
# Завантаження
# --------------------------------------------------------------------------

def download_http(client, urls, dest, referer, retries=6):
    part = dest + ".part"
    last_err = None
    for attempt in range(retries):
        for url in urls:
            try:
                _download_once(client, url, part, dest, referer)
                return
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code == 416 and os.path.exists(part) and os.path.getsize(part) > 0:
                    os.replace(part, dest)
                    return
                if e.code in (401, 403, 404, 410):
                    continue
            except Exception as e:
                last_err = e
        if attempt + 1 < retries:
            time.sleep(min(2 ** attempt, 8))
    raise RuntimeError("Не вдалося завантажити %s: %s" % (dest, last_err))


def _download_once(client, url, part, dest, referer):
    offset = os.path.getsize(part) if os.path.exists(part) else 0
    headers = {"User-Agent": UA, "Referer": referer}
    if offset:
        headers["Range"] = "bytes=%d-" % offset
    req = urllib.request.Request(url, headers=headers)
    with client.open(req) as resp:
        if getattr(resp, "status", 200) == 200 and offset:
            offset = 0  # сервер проігнорував Range — починаємо з нуля
        total = None
        cr = resp.headers.get("Content-Range") or ""
        if "/" in cr:
            t = cr.rsplit("/", 1)[1]
            if t.isdigit():
                total = int(t)
        if total is None:
            cl = resp.headers.get("Content-Length") or ""
            if cl.isdigit():
                total = offset + int(cl)
        done = offset
        mode = "ab" if offset else "wb"
        t0 = time.time()
        last_t = t0
        last_done = offset
        last_print = 0.0
        with open(part, mode) as f:
            while True:
                chunk = resp.read(1024 * 512)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - last_print >= 1.0:
                    last_print = now
                    speed = (done - last_done) / max(now - last_t, 0.001)
                    last_t, last_done = now, done
                    if total:
                        pct = 100.0 * done / total
                        eta = (total - done) / speed if speed > 0 else 0
                        msg = "\r  %5.1f%%  %s / %s  %s/s  залишилось %s" % (
                            pct, human_size(done), human_size(total),
                            human_size(int(speed)), _fmt_eta(eta))
                    else:
                        msg = "\r  %s  %s/s" % (human_size(done), human_size(int(speed)))
                    sys.stderr.write(msg + "\033[K")
                    sys.stderr.flush()
        sys.stderr.write("\r" + " " * 70 + "\r")
        sys.stderr.flush()
        if total is not None and done < total:
            raise IOError("з'єднання обірвалось на %s з %s" %
                          (human_size(done), human_size(total)))
        if done == 0:
            raise IOError("отримано 0 байт")
        os.replace(part, dest)


def _fmt_eta(sec):
    sec = int(sec)
    if sec >= 3600:
        return "%d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)
    return "%d:%02d" % (sec // 60, sec % 60)


def download_subtitle(client, url, dest):
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return False
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Referer": client.mirror + "/"})
    with client.open(req, timeout=30) as r:
        data = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip" or data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
    if not data:
        raise RuntimeError("порожній файл субтитрів")
    with open(dest, "wb") as f:
        f.write(data)
    return True


def select_subtitles(subs, spec):
    if not spec or not subs:
        return []
    tokens = [t.strip().lower() for t in spec.split(",") if t.strip()]
    if "all" in tokens or "*" in tokens:
        return subs
    out = []
    for s in subs:
        for tok in tokens:
            if tok == s["code"].lower() or tok in s["title"].lower():
                out.append(s)
                break
    return out


def subtitle_ext(url):
    path = urllib.parse.urlparse(url).path.lower()
    for ext in (".vtt", ".srt", ".ass", ".ssa"):
        if path.endswith(ext):
            return ext
    return ".vtt"


# --------------------------------------------------------------------------
# Інтерактивний вибір
# --------------------------------------------------------------------------

def is_tty():
    return sys.stdin.isatty() and sys.stdout.isatty()


def ask(prompt, default=""):
    try:
        val = input(prompt).strip()
    except EOFError:
        return default
    return val or default


def choose_from_list(title, items, default_index):
    """items: список рядків. Повертає 0-based індекс."""
    print(title)
    for i, text in enumerate(items, 1):
        mark = " (за замовчуванням)" if i - 1 == default_index else ""
        print("  %d) %s%s" % (i, text, mark))
    while True:
        val = ask("Вибір [%d]: " % (default_index + 1), str(default_index + 1))
        if val.isdigit() and 1 <= int(val) <= len(items):
            return int(val) - 1
        print("  Введіть число від 1 до %d" % len(items))


def choose_translator(video, requested):
    trs = video["translators"]
    default_idx = next((i for i, t in enumerate(trs) if t["default"]), 0)
    if requested:
        req = requested.strip()
        if req.isdigit() and 1 <= int(req) <= len(trs):
            return trs[int(req) - 1]
        exact = [t for t in trs if t["name"].lower() == req.lower()]
        if exact:
            return exact[0]
        sub = [t for t in trs if req.lower() in t["name"].lower()]
        if len(sub) == 1:
            return sub[0]
        if len(sub) > 1:
            raise RuntimeError("Озвучка %r неоднозначна: %s" %
                               (requested, ", ".join(t["name"] for t in sub)))
        id_match = [t for t in trs if t["id"] == req]
        if id_match:
            return id_match[0]
        raise RuntimeError("Озвучку %r не знайдено. Доступні: %s" %
                           (requested, ", ".join(
                               "%d) %s" % (i, t["name"])
                               for i, t in enumerate(trs, 1))))
    if is_tty():
        labels = []
        for t in trs:
            extra = []
            if t["premium"]:
                extra.append("premium")
            if t["director"] == "1":
                extra.append("реж. версія")
            if t["camrip"] == "1":
                extra.append("camrip")
            labels.append(t["name"] + (" [" + ", ".join(extra) + "]" if extra else ""))
        idx = choose_from_list("Озвучки:", labels, default_idx)
        return trs[idx]
    return trs[default_idx]


def choose_quality(formats, requested, interactive):
    names = sorted_qualities(formats)
    if not names:
        raise RuntimeError("Немає доступних якостей")
    if requested:
        return resolve_quality(formats, requested)
    best_name, best_premium = resolve_quality(formats, "best")
    if not interactive:
        return best_name, best_premium
    labels = []
    for n in names:
        flags = []
        if formats[n]["premium"]:
            flags.append("Premium — без підписки буде тизер")
        labels.append(n + (" [" + "; ".join(flags) + "]" if flags else ""))
    default_idx = names.index(best_name)
    idx = choose_from_list("Якості:", labels, default_idx)
    return names[idx], formats[names[idx]]["premium"]


def choose_tasks(client, video, tr, args, interactive):
    if not video["series"]:
        return [(None, None, video["title"])]
    seasons = get_episodes(client, video, tr)
    if not seasons:
        raise RuntimeError("У цієї озвучки немає серій")
    return choose_episodes(seasons, args, interactive)


def choose_episodes(seasons, args, interactive):
    all_seasons = sorted(seasons)
    if args.all:
        selected_seasons = all_seasons
        ep_nums = None
    else:
        season_spec = args.season
        ep_spec = args.episodes
        if interactive and not season_spec:
            labels = ["%d: %s (%d серій)" % (
                s, seasons[s]["name"], len(seasons[s]["episodes"]))
                for s in all_seasons]
            print("Сезони:")
            for i, text in enumerate(labels, 1):
                print("  %d) %s" % (i, text))
            val = ask("Які сезони? (напр. 1 або 1-3; a = всі) [1]: ", "1")
            season_spec = "all" if val.lower() in ("a", "all", "всі") else val
        if not season_spec:
            raise RuntimeError(
                "Це серіал: вкажіть --season (напр. 1 або 1-3) чи --all. "
                "Доступні сезони: %s" % ", ".join(str(s) for s in all_seasons))
        if season_spec.lower() in ("a", "all", "всі"):
            selected_seasons = all_seasons
        else:
            wanted = parse_range(season_spec, "сезонів")
            missing = [s for s in wanted if s not in seasons]
            if missing:
                raise RuntimeError("Немає сезонів %s. Доступні: %s" % (
                    ", ".join(map(str, missing)),
                    ", ".join(map(str, all_seasons))))
            selected_seasons = wanted
        ep_nums = None
        if ep_spec:
            ep_nums = parse_range(ep_spec, "серій")
        elif interactive and not args.all:
            if len(selected_seasons) == 1:
                s = selected_seasons[0]
                eps = sorted(seasons[s]["episodes"])
                val = ask(
                    "Серії сезону %d (%d шт.): напр. 1-5 або a = всі [a]: " %
                    (s, len(eps)), "a")
                if val.lower() not in ("a", "all", "всі"):
                    ep_nums = parse_range(val, "серій")

    tasks = []
    for s in selected_seasons:
        eps = sorted(seasons[s]["episodes"])
        if ep_nums is not None:
            missing = [e for e in ep_nums if e not in seasons[s]["episodes"]]
            if missing:
                raise RuntimeError("У сезоні %d немає серій %s. Доступні: %s" % (
                    s, ", ".join(map(str, missing)),
                    ", ".join(map(str, eps))))
            chosen = [e for e in eps if e in ep_nums]
        else:
            chosen = eps
        for e in chosen:
            tasks.append((s, e, seasons[s]["episodes"][e]))
    return tasks


# --------------------------------------------------------------------------
# Команди
# --------------------------------------------------------------------------

def make_client(args, need_auth=True):
    client = Client(args.mirror, timeout=args.timeout)
    if not need_auth:
        return client
    login = args.login or os.environ.get("HDREZKA_LOGIN")
    password = args.password or os.environ.get("HDREZKA_PASSWORD")
    cookies = args.cookies or os.environ.get("HDREZKA_COOKIES")
    if login:
        if not password:
            if is_tty():
                password = getpass.getpass("Пароль HDrezka: ")
            else:
                raise RuntimeError("Вкажіть --password або HDREZKA_PASSWORD")
        client.login(login, password)
    elif cookies:
        client.set_cookies(cookies)
    return client


def resolve_target(client, target, interactive):
    if re.match(r"https?://", target, re.I):
        return target
    results = quick_search(client, target)
    if not results:
        raise RuntimeError("Нічого не знайдено за запитом %r" % target)
    for i, r in enumerate(results, 1):
        print("%2d) %s — %s\n    %s" % (i, r["title"], r["info"], r["url"]))
    if len(results) == 1:
        return results[0]["url"]
    if interactive:
        idx = choose_from_list("Знайдено кілька результатів:", [
            "%s — %s" % (r["title"], r["info"]) for r in results], 0)
        return results[idx]["url"]
    raise RuntimeError("Знайдено кілька результатів — уточніть запит або "
                       "передайте URL сторінки")


def cmd_search(args):
    client = make_client(args, need_auth=False)
    results = quick_search(client, args.query)
    if not results:
        print("Нічого не знайдено.")
        return 1
    for i, r in enumerate(results, 1):
        print("%2d) %s — %s" % (i, r["title"], r["info"]))
        print("    %s" % r["url"])
    return 0


def cmd_info(args):
    client = make_client(args)
    target = resolve_target(client, args.target, is_tty())
    raw, page_url = client.get_html(target)
    video = parse_video(raw, page_url)
    title = video["title"]
    if video["orig"]:
        title += " / " + video["orig"]
    if video["year"]:
        title += " (%s)" % video["year"]
    print("%s [%s]" % (title, "серіал" if video["series"] else "фільм"))
    print("Озвучки:")
    tr = choose_translator(video, args.translation) if args.translation else None
    if tr is None:
        default_idx = next((i for i, t in enumerate(video["translators"])
                            if t["default"]), 0)
        for i, t in enumerate(video["translators"], 1):
            flags = []
            if t["premium"]:
                flags.append("premium")
            if t["director"] == "1":
                flags.append("реж. версія")
            print("  %d) %s%s%s" % (
                i, t["name"], " (за замовчуванням)" if i - 1 == default_idx else "",
                " [" + ", ".join(flags) + "]" if flags else ""))
        tr = video["translators"][default_idx]
    else:
        print("  вибрано: %s" % tr["name"])

    def show_stream(stream, prefix=""):
        print(prefix + "  Якості:")
        for q in sorted_qualities(stream["formats"]):
            f = stream["formats"][q]
            urls = f["mp4"] or f["hls"]
            size = head_size(client, urls) if urls else None
            marks = []
            if f["premium"]:
                marks.append("Premium — лише з підпискою (інакше тизер)")
            if not f["mp4"] and f["hls"]:
                marks.append("тільки HLS")
            print("    - %s: %s%s" % (
                q, human_size(size) if size else "розмір невідомий",
                (" [" + "; ".join(marks) + "]") if marks else ""))
        if stream["subtitles"]:
            print(prefix + "  Субтитри: " + ", ".join(
                "%s (%s)" % (s["title"], s["code"]) for s in stream["subtitles"]))
        else:
            print(prefix + "  Субтитри: немає")

    if video["series"]:
        seasons = get_episodes(client, video, tr)
        if not seasons:
            print("Серій не знайдено")
            return 1
        for s in sorted(seasons):
            eps = seasons[s]["episodes"]
            nums = sorted(eps)
            print("  %s: %d серій (%s)" % (
                seasons[s]["name"], len(nums),
                _compact_ranges(nums)))
        first_s = sorted(seasons)[0]
        first_e = sorted(seasons[first_s]["episodes"])[0]
        print("Приклад потоку (%s, S%02dE%02d):" % (tr["name"], first_s, first_e))
        stream = get_stream(client, video, tr, first_s, first_e)
        show_stream(stream, "  ")
    else:
        print("Потік (%s):" % tr["name"])
        stream = get_stream(client, video, tr)
        show_stream(stream, "  ")
    return 0


def _compact_ranges(nums):
    if not nums:
        return ""
    parts, start, prev = [], nums[0], nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        parts.append(str(start) if start == prev else "%d-%d" % (start, prev))
        start = prev = n
    parts.append(str(start) if start == prev else "%d-%d" % (start, prev))
    return ", ".join(parts)


def cmd_download(args):
    client = make_client(args)
    target = resolve_target(client, args.target, is_tty())
    raw, page_url = client.get_html(target)
    video = parse_video(raw, page_url)
    tr = choose_translator(video, args.translation)

    def log(*a, **k):
        if args.url_only:
            k["file"] = sys.stderr
        print(*a, **k)

    log("Фільм: %s%s [%s]" % (
        video["title"],
        " (%s)" % video["year"] if video["year"] else "",
        "серіал" if video["series"] else "фільм"))
    log("Озвучка: %s%s" % (
        tr["name"], " [premium]" if tr["premium"] else ""))

    interactive = is_tty() and not args.url_only
    tasks = choose_tasks(client, video, tr, args, interactive)

    out_dir = args.dir or default_download_dir()
    if not args.url_only:
        os.makedirs(out_dir, exist_ok=True)
    base = sanitize_filename("%s (%s)" % (
        video["title"], video["year"]) if video["year"] else video["title"])
    series_dir = os.path.join(out_dir, base) if video["series"] else out_dir

    # Перший потік визначає доступні якості/субтитри; далі питаємо один раз.
    first_stream = get_stream(client, video, tr, tasks[0][0], tasks[0][1])
    qname, qpremium = choose_quality(first_stream["formats"], args.quality,
                                     is_tty() and not args.url_only)
    if qpremium:
        raise RuntimeError(
            "Якість %s доступна лише з HDrezka Premium (без підписки CDN "
            "віддає короткий тизер). Увійдіть через --login/--password або "
            "виберіть іншу якість." % qname)
    log("Якість: %s" % qname)

    referer = page_url
    selected_subs = select_subtitles(first_stream["subtitles"], args.subs)
    if args.subs and not selected_subs:
        avail = ", ".join("%s (%s)" % (s["title"], s["code"])
                          for s in first_stream["subtitles"]) or "немає"
        print("Попередження: субтитри %r не знайдено. Доступні: %s" %
              (args.subs, avail), file=sys.stderr)

    if not args.url_only:
        os.makedirs(series_dir, exist_ok=True)

    n_tasks = len(tasks)
    for num, (season, episode, ep_title) in enumerate(tasks, 1):
        if num == 1:
            stream = first_stream
        else:
            stream = get_stream(client, video, tr, season, episode)
        # Якщо в іншому епізоді якість відрізняється — беремо найближчу.
        if qname not in stream["formats"]:
            alt_q, _ = resolve_quality(stream["formats"], qname)
            print("  У цьому епізоді немає %s, беру %s" % (qname, alt_q),
                  file=sys.stderr)
            fmt = stream["formats"][alt_q]
        else:
            fmt = stream["formats"][qname]

        if video["series"]:
            label = "%s - S%02dE%02d" % (base, season, episode)
        else:
            label = base
        fname_base = sanitize_filename("%s - %s [%s]" % (
            label, tr["name"], qname))
        dest = os.path.join(series_dir, fname_base + ".mp4")

        if args.url_only:
            urls = fmt["mp4"] or fmt["hls"]
            for u in urls:
                print(u)
            continue

        if n_tasks > 1:
            print("\n[%d/%d] S%02dE%02d — %s" %
                  (num, n_tasks, season, episode, ep_title))
        else:
            print("Файл: %s" % dest)

        if os.path.exists(dest) and os.path.getsize(dest) > 0 and not args.overwrite:
            print("  вже існує, пропускаю (--overwrite щоб перезавантажити)")
        else:
            if os.path.exists(dest) and args.overwrite:
                os.remove(dest)
            if args.overwrite and os.path.exists(dest + ".part"):
                os.remove(dest + ".part")
            print("  завантаження (%s, %s)..." % (
                qname, human_size(head_size(client, fmt["mp4"] or fmt["hls"]))))
            if not fmt["mp4"]:
                raise RuntimeError("Немає прямого MP4 для якості %s (лише HLS; "
                                   "перегляньте посилання через --url-only)" % qname)
            download_http(client, fmt["mp4"], dest, referer)
            print("  готово: %s (%s)" % (dest, human_size(os.path.getsize(dest))))

        # Субтитри для кожного епізоду (у кожного свій URL).
        if selected_subs:
            wanted_codes = {s["code"] for s in selected_subs}
            ep_subs = [s for s in stream["subtitles"] if s["code"] in wanted_codes]
            for sub in ep_subs:
                sub_path = os.path.splitext(dest)[0] + "." + sub["code"] + subtitle_ext(sub["url"])
                try:
                    created = download_subtitle(client, sub["url"], sub_path)
                    print("  субтитри %s: %s%s" % (
                        sub["code"], sub_path,
                        "" if created else " (вже існують)"))
                except Exception as e:
                    print("  ПОПЕРЕДЖЕННЯ: не вдалося завантажити субтитри %s: %s" %
                          (sub["code"], e), file=sys.stderr)
    return 0


def default_download_dir():
    if os.path.isdir("/volume1/Download") and os.access("/volume1/Download", os.W_OK):
        return "/volume1/Download"
    return os.path.join(os.path.expanduser("~"), "Downloads")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(
        description="Інтерактивний консольний завантажувач фільмів/серіалів "
                    "з HDrezka (Synology DSM, лише stdlib Python).",
        epilog="Приклади:\n"
               "  hdrezka.py\n"
               "  hdrezka.py search \"матрица\"\n"
               "  hdrezka.py info \"матрица\"\n"
               "  hdrezka.py download <url> -t \"Дубляж\" -q 1080p --subs ru,ua\n"
               "  hdrezka.py download <url> --all --subs all\n"
               "  hdrezka.py download <url> --url-only",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--mirror", default=DEFAULT_MIRROR,
                   help="дзеркало HDrezka (за замовчуванням %(default)s)")
    p.add_argument("--login", help="логін/email HDrezka (або HDREZKA_LOGIN)")
    p.add_argument("--password", help="пароль HDrezka (або HDREZKA_PASSWORD)")
    p.add_argument("--cookies", help="cookies рядком 'name=value; ...' "
                                     "(або HDREZKA_COOKIES)")
    p.add_argument("--timeout", type=int, default=40, help=argparse.SUPPRESS)

    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="пошук назви")
    s.add_argument("query", nargs="+", help="назва фільму/серіалу")
    s.set_defaults(func=cmd_search)

    i = sub.add_parser("info", help="показати озвучки, якості, розміри, серії")
    i.add_argument("target", nargs="+", help="URL сторінки або назва")
    i.add_argument("-t", "--translation", help="озвучка (номер зі списку або назва)")
    i.set_defaults(func=cmd_info)

    d = sub.add_parser("download", help="завантажити фільм/серіал")
    d.add_argument("target", nargs="+", help="URL сторінки або назва")
    d.add_argument("-t", "--translation", help="озвучка (номер або назва)")
    d.add_argument("-q", "--quality", help="якість: best (типово), 1080p, 720p...")
    d.add_argument("-s", "--season", help="сезон/сезони: 1, 1-3")
    d.add_argument("-e", "--episodes", help="серії: 1-10, 1,3,5")
    d.add_argument("--all", action="store_true", help="усі сезони й серії")
    d.add_argument("--subs", default="",
                   help="субтитри: ru,ua,en або all (зберігаються .vtt поруч)")
    d.add_argument("-o", "--dir", help="тека для збереження (типово /volume1/Download)")
    d.add_argument("--overwrite", action="store_true", help="перезавантажувати існуючі")
    d.add_argument("--url-only", action="store_true",
                   help="лише надрукувати прямі MP4-URL")
    d.set_defaults(func=cmd_download)
    return p


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    if not argv and is_tty():
        q = ask("Назва фільму/серіалу або URL: ")
        if not q:
            return 1
        argv = ["download", q]
    args = build_parser().parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)
        except Exception:
            pass
    if hasattr(args, "target") and isinstance(args.target, list):
        args.target = " ".join(args.target)
    if hasattr(args, "query") and isinstance(args.query, list):
        args.query = " ".join(args.query)
    try:
        rc = args.func(args)
    except KeyboardInterrupt:
        print("\nПерервано користувачем. .part-файл залишено для докачування.",
              file=sys.stderr)
        return 130
    except RuntimeError as e:
        print("ПОМИЛКА: %s" % e, file=sys.stderr)
        return 1
    except urllib.error.URLError as e:
        print("ПОМИЛКА мережі: %s" % e, file=sys.stderr)
        return 2
    return rc if rc is not None else 0


if __name__ == "__main__":
    sys.exit(main())
