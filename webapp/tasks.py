# -*- coding: utf-8 -*-
"""Черга завантажень, стан і HTTP-файли."""
import copy
import json
import os
import posixpath
import queue
import shutil
import threading
import time
import uuid

from . import downloader, providers


def safe_join(base_dir, rel_path):
    rel = str(rel_path or "").replace("\\", "/").lstrip("/")
    parts = [part for part in rel.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError("Небезпечний шлях файлу")
    base_abs = os.path.abspath(base_dir)
    full = os.path.abspath(os.path.join(base_abs, *parts))
    if os.path.commonpath([base_abs, full]) != base_abs:
        raise ValueError("Шлях поза текою завантажень")
    return full


class TaskManager:
    def __init__(self, downloads_dir, data_dir, settings_store):
        self.downloads_dir = os.path.abspath(downloads_dir)
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.downloads_dir, exist_ok=True)
        os.makedirs(self.data_dir, exist_ok=True)
        self.tasks_file = os.path.join(self.data_dir, "tasks.json")
        self.settings_store = settings_store
        self.lock = threading.RLock()
        self.tasks = {}
        self.controls = {}
        self.queue = queue.Queue()
        self.stop_event = threading.Event()
        self._last_progress_save = 0.0
        self._load_locked()
        self.worker = threading.Thread(
            target=self._worker_loop, name="download-worker", daemon=True)
        self.worker.start()

    def _load_locked(self):
        if not os.path.exists(self.tasks_file):
            return
        try:
            with open(self.tasks_file, encoding="utf-8") as f:
                raw = json.load(f)
            items = raw.get("tasks") if isinstance(raw, dict) else raw
            if not isinstance(items, list):
                return
        except (OSError, ValueError):
            return
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            task = item
            task.setdefault("status", "queued")
            task.setdefault("provider", "hdrezka")
            task.setdefault("done", 0)
            task.setdefault("total", None)
            task.setdefault("speed", 0)
            task.setdefault("eta", None)
            task.setdefault("error", None)
            task.setdefault("warnings", [])
            if task["status"] in ("downloading", "queued"):
                task["status"] = "queued"
                task["speed"] = 0
                task["eta"] = None
            self.tasks[task["id"]] = task
            if task["status"] == "queued":
                self.queue.put(task["id"])

    def _save_locked(self):
        tmp = self.tasks_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"tasks": list(self.tasks.values())}, f, ensure_ascii=False)
        os.replace(tmp, self.tasks_file)

    def _new_id(self):
        while True:
            tid = uuid.uuid4().hex[:12]
            if tid not in self.tasks:
                return tid

    def _task_dir(self, task):
        return task.get("download_dir") or self.downloads_dir

    def _configured_download_dir(self):
        try:
            settings = self.settings_store.get() if self.settings_store else {}
        except Exception:
            settings = {}
        value = str(((settings.get("general") or {}).get("download_dir"))
                    or "").strip()
        if value and os.path.isabs(value):
            return os.path.abspath(value)
        return self.downloads_dir

    def add_tasks(self, task_metas):
        created = []
        with self.lock:
            now = time.time()
            base_dir = self._configured_download_dir()
            for meta in task_metas:
                task = {
                    "id": self._new_id(),
                    "provider": meta.get("provider") or "hdrezka",
                    "title": meta.get("title") or "",
                    "status": "queued",
                    "created_at": now,
                    "started_at": None,
                    "finished_at": None,
                    "done": 0,
                    "total": None,
                    "speed": 0,
                    "eta": None,
                    "error": None,
                    "dest_rel": None,
                    "file_name": None,
                    "actual_quality": None,
                    "warnings": [],
                }
                task.update(meta)
                task["id"] = self._new_id()
                task["status"] = "queued"
                task["download_dir"] = os.path.abspath(
                    task.get("download_dir") or base_dir)
                self.tasks[task["id"]] = task
                created.append(copy.deepcopy(task))
            self._save_locked()
            for task in created:
                self.queue.put(task["id"])
        return created

    def list_tasks(self):
        with self.lock:
            return [copy.deepcopy(t) for t in reversed(list(self.tasks.values()))]

    def get_task(self, task_id):
        with self.lock:
            task = self.tasks.get(task_id)
            return copy.deepcopy(task) if task else None

    def pause_task(self, task_id):
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError("Задачу не знайдено")
            status = task.get("status")
            if status == "queued":
                task["status"] = "paused"
                self._save_locked()
            elif status == "downloading":
                ctrl = self.controls.get(task_id)
                if ctrl:
                    ctrl["pause"].set()
            elif status == "paused":
                pass
            else:
                raise RuntimeError("Задача вже завершена")
            return copy.deepcopy(task)

    def resume_task(self, task_id):
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError("Задачу не знайдено")
            if task.get("status") not in ("paused", "error"):
                raise RuntimeError("Продовжити можна лише зупинену/помилкову задачу")
            task["status"] = "queued"
            task["error"] = None
            task["speed"] = 0
            task["eta"] = None
            self._save_locked()
            self.queue.put(task_id)
            return copy.deepcopy(task)

    def remove_task(self, task_id, delete_file=False):
        with self.lock:
            task = self.tasks.pop(task_id, None)
            if task is None:
                raise KeyError("Задачу не знайдено")
            ctrl = self.controls.get(task_id)
            rel = task.get("dest_rel")
            base_dir = self._task_dir(task)
            delete_final = bool(delete_file and task.get("status") == "done")
            do_remove = bool(delete_file and rel)
            if ctrl:
                if do_remove and ctrl.get("delete_rel") is None:
                    ctrl["delete_rel"] = rel
                    ctrl["delete_dir"] = base_dir
                    ctrl["delete_final"] = delete_final
                    ctrl["delete_subs"] = task.get("subs") or []
                ctrl["cancel"].set()
            self._save_locked()
        if do_remove and not ctrl:
            if delete_final:
                self._remove_output(base_dir, rel, task)
            else:
                self._remove_part(base_dir, rel)

    def file_path(self, task_id):
        with self.lock:
            task = self.tasks.get(task_id)
            if not task or task.get("status") != "done":
                return None
            rel = task.get("dest_rel")
            if not rel:
                return None
            base_dir = self._task_dir(task)
        try:
            path = safe_join(base_dir, rel)
        except ValueError:
            return None
        return path if os.path.isfile(path) else None

    def _remove_output(self, base_dir, rel, task):
        try:
            path = safe_join(base_dir, rel)
        except ValueError:
            return
        targets = [path]
        stem = os.path.splitext(path)[0]
        for sub in task.get("subs") or []:
            if isinstance(sub, dict) and sub.get("code"):
                targets.append(stem + "." + str(sub["code"]) + ".vtt")
        for target in targets:
            try:
                os.remove(target)
            except OSError:
                pass
        self._remove_part(base_dir, rel)
        parent = os.path.dirname(path)
        if os.path.abspath(parent) != os.path.abspath(base_dir):
            try:
                os.rmdir(parent)
            except OSError:
                pass

    def _remove_part(self, base_dir, rel):
        try:
            path = safe_join(base_dir, rel + ".part")
            work_dir = safe_join(base_dir, rel + ".ytdlp")
        except ValueError:
            return
        try:
            os.remove(path)
        except OSError:
            pass
        if os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)

    def _claim_rel_locked(self, desired, base_dir):
        candidate = str(desired or "").replace("\\", "/").lstrip("/")
        parts = [p for p in candidate.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            raise RuntimeError("Небезпечний шлях файлу")
        candidate = "/".join(parts)
        folder, base = posixpath.split(candidate)
        root, ext = os.path.splitext(base)
        taken = {t.get("dest_rel") for t in self.tasks.values() if t.get("dest_rel")}
        n = 1
        while True:
            rel = candidate if n == 1 else posixpath.join(
                folder, "%s (%d)%s" % (root, n, ext))
            abs_path = safe_join(base_dir, rel)
            if (rel not in taken and not os.path.exists(abs_path)
                    and not os.path.exists(abs_path + ".part")):
                return rel
            n += 1

    def _progress(self, task_id, done, total, speed):
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                return
            task["done"] = int(done)
            if total:
                task["total"] = int(total)
            task["speed"] = float(speed or 0)
            if total and speed and speed > 0:
                task["eta"] = max(0.0, (total - done) / speed)
            elif not total or (done and done >= total):
                task["eta"] = 0 if total else None
            now = time.monotonic()
            if now - self._last_progress_save >= 1.0:
                self._last_progress_save = now
                self._save_locked()

    def _worker_loop(self):
        while not self.stop_event.is_set():
            try:
                task_id = self.queue.get(timeout=0.4)
            except queue.Empty:
                continue
            ctrl = None
            base_dir = self.downloads_dir
            with self.lock:
                task = self.tasks.get(task_id)
                if not task or task.get("status") != "queued":
                    continue
                task["status"] = "downloading"
                task["started_at"] = task.get("started_at") or time.time()
                task["error"] = None
                task["speed"] = 0
                task["eta"] = None
                base_dir = self._task_dir(task)
                ctrl = {"pause": threading.Event(), "cancel": threading.Event(),
                        "delete_rel": None, "delete_dir": base_dir}
                self.controls[task_id] = ctrl
                self._save_locked()
            try:
                settings = self.settings_store.get()
                provider = providers.get_provider(task["provider"])
                job = provider.prepare(settings, task)
                with self.lock:
                    current = self.tasks.get(task_id)
                    if current is None or ctrl["cancel"].is_set():
                        raise downloader.DownloadCanceled()
                    if ctrl["pause"].is_set():
                        raise downloader.DownloadPaused()
                    dest_rel = current.get("dest_rel")
                    if not dest_rel:
                        dest_rel = self._claim_rel_locked(
                            job["dest_rel"], base_dir)
                    current["dest_rel"] = dest_rel
                    current["file_name"] = posixpath.basename(dest_rel)
                    if job.get("actual_quality"):
                        current["actual_quality"] = job["actual_quality"]
                    if job.get("title"):
                        current["title"] = job["title"]
                    self._save_locked()
                dest_path = safe_join(base_dir, dest_rel)
                parent = os.path.dirname(dest_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                actual_path = downloader.run_job(
                    job, dest_path,
                    lambda done, total, speed: self._progress(
                        task_id, done, total, speed),
                    ctrl["pause"], ctrl["cancel"])
                if (actual_path
                        and os.path.abspath(actual_path) != os.path.abspath(dest_path)):
                    dest_path = actual_path
                    rel = os.path.relpath(dest_path, base_dir).replace(
                        os.sep, "/")
                    with self.lock:
                        current = self.tasks.get(task_id)
                        if current is not None:
                            current["dest_rel"] = rel
                            current["file_name"] = posixpath.basename(rel)
                            self._save_locked()
                warnings = []
                for sub in job.get("subtitles") or []:
                    sub_path = os.path.splitext(dest_path)[0] + "." + sub["code"] + ".vtt"
                    try:
                        downloader.download_subtitle_file(
                            job["opener"], sub["url"],
                            job.get("referer") or "", sub_path)
                    except downloader.DownloadCanceled:
                        raise
                    except downloader.DownloadPaused:
                        raise
                    except Exception as e:
                        warnings.append("%s: %s" % (sub["code"], e))
                with self.lock:
                    current = self.tasks.get(task_id)
                    if current is not None:
                        size = os.path.getsize(dest_path)
                        current["status"] = "done"
                        current["done"] = size
                        current["total"] = size
                        current["speed"] = 0
                        current["eta"] = 0
                        current["error"] = None
                        current["finished_at"] = time.time()
                        current["warnings"] = warnings
                        self._save_locked()
            except downloader.DownloadPaused:
                with self.lock:
                    current = self.tasks.get(task_id)
                    if current:
                        current["status"] = "paused"
                        current["speed"] = 0
                        current["eta"] = None
                        self._save_locked()
            except downloader.DownloadCanceled:
                pass
            except Exception as e:
                with self.lock:
                    current = self.tasks.get(task_id)
                    if current is not None:
                        current["status"] = "error"
                        current["error"] = str(e)
                        current["speed"] = 0
                        current["eta"] = None
                        self._save_locked()
            finally:
                with self.lock:
                    self.controls.pop(task_id, None)
                if ctrl and ctrl.get("cancel").is_set() and ctrl.get("delete_rel"):
                    delete_dir = ctrl.get("delete_dir") or base_dir
                    if ctrl.get("delete_final"):
                        self._remove_output(
                            delete_dir, ctrl["delete_rel"],
                            {"subs": ctrl.get("delete_subs") or []})
                    else:
                        self._remove_part(delete_dir, ctrl["delete_rel"])

    def stop(self):
        self.stop_event.set()
        self.worker.join(timeout=2)
