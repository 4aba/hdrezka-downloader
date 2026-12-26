/* HDrezka Downloader — мінімалістичний веб-інтерфейс без залежностей. */
(function () {
  "use strict";

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  const state = {
    tasks: [],
    lastTasksJson: "",
    filter: "all",
    video: null,
    playlist: null,
    stream: null,
    streamSeq: 0,
    results: [],
    resultsProvider: "hdrezka",
    settings: null,
    codecOrder: ["av1", "hevc", "vp9", "h264"],
    unknownValue: "",
    unknownProbe: null,
    pendingDelete: null,
    toastTimer: null,
  };

  const STATUS_LABELS = {
    queued: "У черзі",
    downloading: "Завантаження",
    paused: "Пауза",
    done: "Готово",
    error: "Помилка",
  };

  const FILTER_TITLES = {
    all: "Всі завантаження",
    active: "Активні",
    paused: "На паузі",
    done: "Завершені",
    error: "Помилки",
  };

  const CODEC_LABELS = { av1: "AV1", hevc: "HEVC", vp9: "VP9", h264: "H.264" };
  const DEFAULT_CODEC_ORDER = ["av1", "hevc", "vp9", "h264"];
  const PROVIDER_LABELS = {
    hdrezka: "HDrezka",
    youtube: "YouTube",
    filmix: "Filmix",
    direct: "URL",
  };

  function codecLabel(name) {
    return CODEC_LABELS[name] || name;
  }

  function esc(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function humanSize(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1024) return n.toFixed(0) + " Б";
    const units = ["КБ", "МБ", "ГБ", "ТБ"];
    let value = n / 1024;
    let i = 0;
    while (value >= 1024 && i < units.length - 1) {
      value /= 1024;
      i += 1;
    }
    return (value >= 100 ? value.toFixed(0) : value.toFixed(1)) + " " + units[i];
  }

  function humanSpeed(bytesPerSec) {
    return humanSize(bytesPerSec || 0) + "/с";
  }

  function humanEta(seconds) {
    if (seconds === null || seconds === undefined || !isFinite(seconds)) return "";
    const s = Math.max(0, Math.round(seconds));
    if (s < 60) return s + " с";
    const m = Math.floor(s / 60);
    const rem = s % 60;
    if (m < 60) return m + ":" + String(rem).padStart(2, "0");
    const h = Math.floor(m / 60);
    return h + ":" + String(m % 60).padStart(2, "0") + ":" + String(rem).padStart(2, "0");
  }

  function toast(message) {
    const el = $("#toast");
    el.textContent = message;
    el.classList.remove("hidden");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.add("hidden"), 2800);
  }

  async function api(path, options) {
    const opts = options || {};
    const init = { method: opts.method || "GET", headers: {} };
    if (opts.body !== undefined && opts.body !== null) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.body);
    }
    let res;
    try {
      res = await fetch(path, init);
    } catch (e) {
      throw new Error("Немає зв'язку із сервером");
    }
    let data = null;
    try {
      data = await res.json();
    } catch (e) {
      data = null;
    }
    if (!res.ok) {
      throw new Error((data && (data.error || data.message)) || ("Помилка HTTP " + res.status));
    }
    return data || {};
  }

  async function loadSettings() {
    try {
      const data = await api("/api/settings");
      state.settings = data.settings || {};
    } catch (e) {
      /* налаштування підтягнуться пізніше у вікні налаштувань */
    }
  }

  // ---- Модальні вікна ----

  function openModal(id) {
    const el = document.getElementById(id);
    if (el) el.classList.remove("hidden");
  }

  function closeModal(id) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.add("hidden");
    if (id === "delete-modal") state.pendingDelete = null;
    if (id === "add-modal") state.playlist = null;
    if (id === "player-modal") stopPlayer();
  }

  function stopPlayer() {
    const video = $("#player-video");
    if (!video) return;
    try { video.pause(); } catch (e) { /* ignore */ }
    video.removeAttribute("src");
    try { video.load(); } catch (e) { /* ignore */ }
    $("#player-status").textContent = "Потокове відтворення через HTTP Range. Якщо браузер не підтримує кодек/контейнер, завантажте файл.";
  }

  document.addEventListener("click", (ev) => {
    const closer = ev.target.closest("[data-close]");
    if (closer) {
      closeModal(closer.getAttribute("data-close"));
      return;
    }
    if (ev.target.classList && ev.target.classList.contains("modal")) {
      closeModal(ev.target.id);
    }
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    const opened = $$(".modal").filter((m) => !m.classList.contains("hidden"));
    if (opened.length) closeModal(opened[opened.length - 1].id);
  });

  // ---- Список задач ----

  function taskMatchesFilter(task, filter) {
    if (filter === "all") return true;
    if (filter === "active") return task.status === "queued" || task.status === "downloading";
    return task.status === filter;
  }

  function progressHtml(task) {
    const total = task.total || 0;
    const done = task.done || 0;
    if (task.status === "done") {
      return `<div class="progress"><div class="progress-bar" style="width:100%"></div></div>
              <div class="progress-meta">${esc(humanSize(total || done))}</div>`;
    }
    const pct = total > 0 ? Math.min(100, Math.max(0, (done / total) * 100)) : 0;
    let meta;
    if (task.status === "downloading") {
      const parts = [];
      if (total > 0) {
        parts.push(pct.toFixed(1).replace(".0", "") + "%");
        parts.push(humanSize(done) + " / " + humanSize(total));
      } else {
        parts.push(humanSize(done));
      }
      if (task.speed > 0) parts.push(humanSpeed(task.speed));
      if (task.eta !== null && task.eta !== undefined && total > 0) parts.push("залишилось " + humanEta(task.eta));
      meta = parts.join(" · ");
    } else if (task.status === "queued") {
      meta = "Очікує черги";
    } else if (task.status === "paused") {
      meta = total > 0
        ? "Зупинено на " + pct.toFixed(1).replace(".0", "") + "% · " + humanSize(done) + " / " + humanSize(total)
        : "Зупинено · " + humanSize(done);
    } else if (task.status === "error") {
      meta = humanSize(done) + (total > 0 ? " / " + humanSize(total) : "");
    } else {
      meta = "";
    }
    const barStyle = task.status === "downloading" && total <= 0
      ? "width:25%;opacity:.55"
      : "width:" + pct.toFixed(1) + "%";
    return `<div class="progress"><div class="progress-bar" style="${barStyle}"></div></div>
            <div class="progress-meta">${esc(meta)}</div>`;
  }

  function actionsHtml(task) {
    const st = task.status;
    const id = task.id;
    const btn = (action, label, extra) =>
      `<button type="button" class="btn${extra ? " " + extra : ""}" data-action="${action}">${label}</button>`;
    if (st === "downloading" || st === "queued") {
      return btn("pause", "Пауза") + btn("cancel", "Скасувати");
    }
    if (st === "paused") {
      return btn("resume", "Продовжити", "primary") + btn("delete", "Прибрати");
    }
    if (st === "error") {
      return btn("resume", "Повторити", "primary") + btn("delete", "Прибрати");
    }
    if (st === "done") {
      let html = "";
      if (task.is_video) html += btn("watch", "Дивитись", "primary");
      else html += `<a class="btn" href="/api/tasks/${esc(id)}/file" target="_blank" rel="noopener">Відкрити</a>`;
      html += btn("copy-url", "Копіювати URL");
      html += btn("delete", "Прибрати");
      return html;
    }
    return btn("delete", "Прибрати");
  }

  function taskRowHtml(task) {
    const st = task.status;
    const provider = PROVIDER_LABELS[task.provider] || task.provider || "HDrezka";
    let metaHtml;
    if (task.provider === "direct") {
      metaHtml = `<div class="meta-line"><span class="muted">Файл:</span> ${esc(task.file_name || task.title || "—")}</div>`;
    } else if (task.provider === "youtube") {
      const q = task.actual_quality || task.quality || "best";
      const codec = task.codec ? " · кодек " + codecLabel(task.codec) : "";
      metaHtml = `<div class="meta-line"><span class="muted">Канал:</span> ${esc(task.channel || "—")}</div>
                  <div class="meta-line"><span class="muted">Якість:</span> ${esc(q)}${esc(codec)}</div>`;
    } else {
      let quality;
      if (task.actual_quality) {
        quality = (task.quality && task.quality !== "best")
          ? esc(task.actual_quality)
          : "best → " + esc(task.actual_quality);
      } else {
        quality = esc(task.quality || "best");
      }
      metaHtml = `<div class="meta-line"><span class="muted">Озвучка:</span> ${esc(task.translator_name || "—")}</div>
                  <div class="meta-line"><span class="muted">Якість:</span> ${quality}</div>`;
    }
    let errHtml = "";
    if (task.error) errHtml += `<div class="task-error">${esc(task.error)}</div>`;
    if (task.warnings && task.warnings.length) {
      errHtml += `<div class="task-error">Субтитри: ${esc(task.warnings.join("; "))}</div>`;
    }
    return `<div class="task-row" data-id="${esc(task.id)}">
      <div class="col-name">
        <div class="task-title"><span class="provider-tag">${esc(provider)}</span>${esc(task.title || task.file_name || "Без назви")}</div>
        <div class="task-sub">${esc(task.file_name || task.source_url || task.url || "")}</div>
        ${errHtml}
      </div>
      <div class="col-meta">${metaHtml}</div>
      <div class="col-progress">${progressHtml(task)}</div>
      <div class="col-status"><span class="status status-${esc(st)}">${esc(STATUS_LABELS[st] || st)}</span></div>
      <div class="col-actions"><div class="actions">${actionsHtml(task)}</div></div>
    </div>`;
  }

  function renderTasks() {
    const all = state.tasks;
    const counts = { all: all.length, active: 0, paused: 0, done: 0, error: 0 };
    let speed = 0;
    for (const t of all) {
      if (t.status === "queued" || t.status === "downloading") counts.active += 1;
      else if (counts[t.status] !== undefined) counts[t.status] += 1;
      if (t.status === "downloading") speed += Number(t.speed) || 0;
    }
    $("#cnt-all").textContent = counts.all;
    $("#cnt-active").textContent = counts.active;
    $("#cnt-paused").textContent = counts.paused;
    $("#cnt-done").textContent = counts.done;
    $("#cnt-error").textContent = counts.error;

    $$("#filters .filter").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-filter") === state.filter);
    });
    $("#list-title").textContent = FILTER_TITLES[state.filter] || "Завантаження";
    const summaryParts = [];
    if (counts.active > 0) summaryParts.push("активних: " + counts.active);
    if (speed > 0) summaryParts.push(humanSpeed(speed));
    $("#summary").textContent = summaryParts.join(" · ");

    const visible = all.filter((t) => taskMatchesFilter(t, state.filter));
    const body = $("#tasks-body");
    body.innerHTML = visible.map(taskRowHtml).join("");
    const empty = $("#empty-state");
    empty.classList.toggle("hidden", visible.length > 0);
    if (!visible.length) {
      if (state.filter === "all") empty.textContent = "Тут поки нічого немає. Вставте URL відео або назву для пошуку вище.";
      else empty.textContent = "У цій категорії завантажень немає.";
    }
  }

  async function refreshTasks() {
    try {
      const data = await api("/api/tasks");
      const tasks = data.tasks || [];
      const raw = JSON.stringify(tasks);
      if (raw === state.lastTasksJson) return;
      state.lastTasksJson = raw;
      state.tasks = tasks;
      renderTasks();
    } catch (e) {
      $("#summary").textContent = "Немає зв'язку із сервером";
    }
  }

  function copyText(text) {
    const done = () => toast("URL скопійовано");
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text));
      return;
    }
    fallbackCopy(text);
  }

  function fallbackCopy(text) {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    document.body.removeChild(area);
    if (ok) toast("URL скопійовано");
    else window.prompt("Прямий URL файлу:", text);
  }

  $("#filters").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-filter]");
    if (!btn) return;
    state.filter = btn.getAttribute("data-filter");
    renderTasks();
  });

  function openDeleteModal(task) {
    state.pendingDelete = task;
    $("#delete-text").textContent = "Прибрати «" + (task.title || task.file_name || task.id) + "»?";
    if (task.status === "done") {
      $("#delete-hint").textContent = "«Видалити файл і запис» прибере готовий файл із диска. «Тільки запис» залишить файл у теці завантажень.";
    } else {
      $("#delete-hint").textContent = "Незавершене завантаження буде зупинено. «Видалити файл і запис» прибере частковий файл, «Тільки запис» залишить його на диску.";
    }
    openModal("delete-modal");
  }

  async function confirmDelete(deleteFile) {
    const task = state.pendingDelete;
    if (!task) return;
    const fileBtn = $("#delete-file");
    const recordBtn = $("#delete-record");
    fileBtn.disabled = true;
    recordBtn.disabled = true;
    try {
      const url = "/api/tasks/" + encodeURIComponent(task.id) +
        (deleteFile ? "?delete_file=1" : "");
      await api(url, { method: "DELETE" });
      closeModal("delete-modal");
      state.lastTasksJson = "";
      await refreshTasks();
    } catch (e) {
      toast(e.message);
    } finally {
      fileBtn.disabled = false;
      recordBtn.disabled = false;
    }
  }

  $("#delete-file").addEventListener("click", () => confirmDelete(true));
  $("#delete-record").addEventListener("click", () => confirmDelete(false));

  $("#tasks-body").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-action]");
    if (!btn) return;
    const row = btn.closest(".task-row");
    if (!row) return;
    const id = row.getAttribute("data-id");
    const action = btn.getAttribute("data-action");
    if (action === "copy-url") {
      copyText(window.location.origin + "/api/tasks/" + id + "/file");
      return;
    }
    if (action === "watch") {
      openPlayer(id);
      return;
    }
    if (action === "delete") {
      const task = state.tasks.find((t) => t.id === id);
      if (task) openDeleteModal(task);
      return;
    }
    btn.disabled = true;
    try {
      if (action === "pause" || action === "resume") {
        await api("/api/tasks/" + id + "/" + action, { method: "POST", body: {} });
      } else if (action === "cancel") {
        await api("/api/tasks/" + encodeURIComponent(id) + "?delete_file=1", { method: "DELETE" });
      }
      state.lastTasksJson = "";
      await refreshTasks();
    } catch (e) {
      toast(e.message);
    } finally {
      btn.disabled = false;
    }
  });

  // ---- Веб-плеєр ----

  const playerVideo = $("#player-video");
  const PLAYER_DEFAULT = "Потокове відтворення через HTTP Range. Якщо браузер не підтримує кодек/контейнер, завантажте файл.";
  playerVideo.addEventListener("error", () => {
    if (playerVideo.getAttribute("src")) {
      $("#player-status").textContent = "Браузер не зміг відтворити це відео (формат або кодек). Спробуйте завантажити файл.";
    }
  });
  playerVideo.addEventListener("loadeddata", () => {
    $("#player-status").textContent = PLAYER_DEFAULT;
  });

  function openPlayer(taskId) {
    const task = state.tasks.find((t) => t.id === taskId);
    if (!task) return;
    $("#player-title").textContent = task.title || "Перегляд";
    playerVideo.src = "/api/tasks/" + encodeURIComponent(taskId) + "/file";
    $("#player-download").href = "/api/tasks/" + encodeURIComponent(taskId) + "/file?download=1";
    $("#player-status").textContent = "Завантаження потоку...";
    openModal("player-modal");
    const attempt = playerVideo.play();
    if (attempt && attempt.catch) attempt.catch(() => { /* користувач натисне play */ });
  }

  // ---- Додавання: авто-визначення плагіна ----

  const PROVIDER_PLACEHOLDERS = {
    auto: "URL відео/сторінки або назва для пошуку",
    hdrezka: "Назва фільму/серіалу або URL сторінки HDrezka",
    youtube: "Посилання YouTube або назва відео",
    filmix: "Назва фільму/мультфільму/серіалу або URL Filmix",
    direct: "https://example.com/file.mp4",
  };

  $("#add-provider").addEventListener("change", () => {
    const provider = $("#add-provider").value;
    $("#query").placeholder = PROVIDER_PLACEHOLDERS[provider] || PROVIDER_PLACEHOLDERS.auto;
  });

  async function addDirect(value, filename) {
    const body = { provider: "direct", url: value };
    if (filename) body.filename = filename;
    await api("/api/tasks", { method: "POST", body });
    toast("Додано в чергу");
    state.lastTasksJson = "";
    await refreshTasks();
  }

  async function runLookup(provider, value, extras) {
    if (provider === "direct") {
      await addDirect(value, extras && extras.filename);
      return;
    }
    const data = await api("/api/resolve", {
      method: "POST",
      body: { provider: provider, query: value },
    });
    if (data.kind === "unknown") {
      await showUnknown(value);
      return;
    }
    const realProvider = data.provider || provider;
    if (data.kind === "results") {
      state.resultsProvider = realProvider;
      renderResults(data.items || []);
      openModal("results-modal");
    } else if (data.kind === "playlist") {
      const pl = data.playlist || {};
      openAddModal({
        provider: "youtube",
        url: "",
        title: pl.title || "Плейлист YouTube",
        channel: pl.channel || "",
        playlist: true,
      }, pl);
    } else if (data.kind === "video") {
      openAddModal(data.video);
    } else {
      toast("Немає даних для додавання");
    }
  }

  $("#add-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const queryEl = $("#query");
    const value = queryEl.value.trim();
    const provider = $("#add-provider").value;
    if (!value) {
      toast("Введіть URL або назву");
      return;
    }
    const submit = $("#add-submit");
    submit.disabled = true;
    submit.textContent = "Пошук...";
    try {
      await runLookup(provider, value);
    } catch (e) {
      toast(e.message);
    } finally {
      submit.disabled = false;
      submit.textContent = "Знайти";
    }
  });

  // ---- Плагін не визначено ----

  async function showUnknown(value) {
    state.unknownValue = value;
    state.unknownProbe = null;
    const isUrl = /^https?:\/\//i.test(value);
    $("#unknown-text").textContent = isUrl
      ? "Не вдалося визначити плагін за адресою: " + value
      : "Введене значення не схоже на URL: " + value;
    $("#unknown-probe").textContent = isUrl
      ? "Пробуємо визначити назву та розмір файлу..."
      : "Оберіть плагін вручну (наприклад, HDrezka — для пошуку за назвою).";
    const fileBtn = $("#unknown-as-file");
    fileBtn.disabled = !isUrl;
    $("#unknown-provider").value = isUrl ? "direct" : "hdrezka";
    const errEl = $("#unknown-error");
    errEl.classList.add("hidden");
    errEl.textContent = "";
    openModal("unknown-modal");
    if (!isUrl) return;
    try {
      const info = await api("/api/probe", { method: "POST", body: { url: value } });
      state.unknownProbe = info;
      const sizeText = info.size !== null && info.size !== undefined
        ? humanSize(info.size)
        : "розмір не визначено";
      $("#unknown-probe").textContent =
        "Файл: " + (info.filename || "—") + " · Розмір: " + sizeText;
    } catch (e) {
      $("#unknown-probe").textContent = "Не вдалося визначити розмір: " + e.message;
    }
  }

  $("#unknown-as-file").addEventListener("click", async () => {
    const btn = $("#unknown-as-file");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const filename = state.unknownProbe ? state.unknownProbe.filename : "";
      await addDirect(state.unknownValue, filename);
      closeModal("unknown-modal");
      $("#query").value = "";
    } catch (e) {
      const errEl = $("#unknown-error");
      errEl.textContent = e.message;
      errEl.classList.remove("hidden");
    } finally {
      btn.disabled = false;
    }
  });

  $("#unknown-continue").addEventListener("click", async () => {
    const provider = $("#unknown-provider").value;
    const value = state.unknownValue;
    const filename = provider === "direct" && state.unknownProbe
      ? state.unknownProbe.filename : "";
    closeModal("unknown-modal");
    const submit = $("#add-submit");
    submit.disabled = true;
    submit.textContent = "Пошук...";
    try {
      await runLookup(provider, value, { filename: filename });
    } catch (e) {
      toast(e.message);
    } finally {
      submit.disabled = false;
      submit.textContent = "Знайти";
    }
  });

  // ---- Результати пошуку ----

  function renderResults(items) {
    state.results = items;
    const box = $("#results-list");
    if (!items.length) {
      box.innerHTML = '<div class="hint">Нічого не знайдено.</div>';
      return;
    }
    box.innerHTML = items.map((item, i) =>
      `<button type="button" class="result-item" data-result-index="${i}">
        <div class="rtitle">${esc(item.title)}</div>
        <div class="rinfo">${esc(item.info || "")}</div>
      </button>`).join("");
  }

  $("#results-list").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-result-index]");
    if (!btn) return;
    const item = state.results[Number(btn.getAttribute("data-result-index"))];
    if (!item) return;
    btn.disabled = true;
    try {
      const data = await api("/api/resolve", {
        method: "POST",
        body: { provider: state.resultsProvider, query: item.url },
      });
      if (data.kind === "video") {
        closeModal("results-modal");
        openAddModal(data.video);
      }
    } catch (e) {
      toast(e.message);
    } finally {
      btn.disabled = false;
    }
  });

  // ---- Вікно додавання ----

  function setAddError(message) {
    const el = $("#add-error");
    if (!message) {
      el.textContent = "";
      el.classList.add("hidden");
    } else {
      el.textContent = message;
      el.classList.remove("hidden");
    }
  }

  function selectedPlaylistEntries() {
    if (!state.playlist) return [];
    return $$("#playlist-list input[type=checkbox]:checked")
      .map((el) => (state.playlist.entries || [])[Number(el.value)])
      .filter(Boolean);
  }

  function updateAddConfirm() {
    const formats = (state.stream && state.stream.formats) || [];
    const selected = state.playlist ? selectedPlaylistEntries().length : null;
    const btn = $("#add-confirm");
    btn.disabled = formats.length === 0 || (state.playlist !== null && selected === 0);
    btn.textContent = state.playlist
      ? "Додати в чергу" + (selected ? " (" + selected + ")" : "")
      : "Додати в чергу";
  }

  function updatePlaylistSummary() {
    if (!state.playlist) return;
    const total = (state.playlist.entries || []).length;
    const selected = selectedPlaylistEntries().length;
    let text = "Вибрано " + selected + " із " + total;
    if (state.playlist.truncated) {
      text += " · у плейлисті всього " +
        (state.playlist.total || "більше") + ", показано перші " + total;
    }
    $("#playlist-summary").textContent = text;
    updateAddConfirm();
  }

  function renderPlaylist(playlist) {
    const box = $("#playlist-box");
    const list = $("#playlist-list");
    if (!playlist) {
      box.classList.add("hidden");
      list.innerHTML = "";
      $("#playlist-summary").textContent = "";
      return;
    }
    box.classList.remove("hidden");
    const entries = playlist.entries || [];
    list.innerHTML = entries.map((entry, i) => {
      const meta = [entry.channel, entry.duration_text].filter(Boolean).join(" · ");
      return `<label class="playlist-item">
        <input type="checkbox" value="${i}" checked>
        <span><div class="ptitle">${esc(entry.title)}</div>${meta ? `<div class="pmeta">${esc(meta)}</div>` : ""}</span>
      </label>`;
    }).join("");
    updatePlaylistSummary();
  }

  function openAddModal(video, playlist) {
    state.video = video;
    state.playlist = playlist || null;
    state.stream = null;
    state.streamSeq += 1;
    const meta = $("#add-video-meta");
    const isYt = video.provider === "youtube";
    if (isYt) {
      const parts = ["YouTube"];
      if (video.channel) parts.push(video.channel);
      if (video.playlist) parts.push("плейлист");
      if (video.duration_text) parts.push(video.duration_text);
      meta.innerHTML = `<div class="vtitle">${esc(video.title)}</div>
        <div class="vsub">${esc(parts.join(" · "))}</div>`;
    } else {
      const year = video.year ? " (" + esc(video.year) + ")" : "";
      const orig = video.orig ? " · " + esc(video.orig) : "";
      meta.innerHTML = `<div class="vtitle">${esc(video.title)}${year}</div>
        <div class="vsub">${video.series ? "Серіал" : "Фільм"}${orig}</div>`;
    }
    const tsel = $("#add-translator");
    $("#translator-field").classList.toggle("hidden", isYt);
    $("#codec-field").classList.toggle("hidden", !isYt);
    if (isYt) {
      tsel.innerHTML = "";
      $("#add-codec").innerHTML = '<option value="">Авто</option>';
    } else {
      tsel.innerHTML = (video.translators || []).map((tr) => {
        const marks = [];
        if (tr.premium) marks.push("Premium");
        if (String(tr.director) === "1") marks.push("реж. версія");
        const label = tr.name + (marks.length ? " [" + marks.join(", ") + "]" : "");
        return `<option value="${esc(tr.id)}">${esc(label)}</option>`;
      }).join("");
      if (video.default_translator) tsel.value = String(video.default_translator);
      else if (video.translators && video.translators.length) tsel.value = String(video.translators[0].id);
    }
    $("#add-quality").innerHTML = '<option value="best">best — найкраща доступна</option>';
    $("#add-quality-note").textContent = "";
    $("#add-season").innerHTML = "";
    $("#add-episodes").value = "all";
    $("#add-subs").innerHTML = '<span class="hint">Завантаження...</span>';
    $("#series-fields").classList.add("hidden");
    renderPlaylist(state.playlist);
    setAddError("");
    $("#add-confirm").disabled = true;
    $("#add-confirm").textContent = "Додати в чергу";
    openModal("add-modal");
    loadStream();
  }

  async function loadStream() {
    const video = state.video;
    if (!video) return;
    const translatorId = $("#add-translator").value;
    const seq = ++state.streamSeq;
    state.stream = null;
    $("#add-confirm").disabled = true;
    $("#add-quality").innerHTML = '<option value="best">завантаження...</option>';
    $("#add-subs").innerHTML = '<span class="hint">Завантаження...</span>';
    setAddError("");
    const isYt = video.provider === "youtube";
    try {
      const data = await api("/api/stream", {
        method: "POST",
        body: isYt
          ? (video.playlist
            ? { provider: "youtube", playlist: true }
            : { provider: "youtube", url: video.url })
          : { provider: video.provider || "hdrezka", url: video.url, translator_id: translatorId },
      });
      if (seq !== state.streamSeq) return;
      state.stream = data;
      renderStreamOptions();
    } catch (e) {
      if (seq !== state.streamSeq) return;
      setAddError(e.message);
      $("#add-quality").innerHTML = '<option value="best">—</option>';
      $("#add-subs").innerHTML = '<span class="hint">—</span>';
    }
  }

  function configuredCodecOrder() {
    const yt = (state.settings && state.settings.youtube) || {};
    return (yt.codec_order && yt.codec_order.length) ? yt.codec_order : DEFAULT_CODEC_ORDER;
  }

  function updateQualityNote() {
    const note = $("#add-quality-note");
    if (state.video && state.video.provider === "youtube") {
      const quality = $("#add-quality").value;
      const codec = $("#add-codec").value;
      const orderText = configuredCodecOrder().map(codecLabel).join(" → ");
      const codecText = codec
        ? codecLabel(codec)
        : "за пріоритетом (" + orderText + ")";
      note.textContent = "YouTube: " + quality + ", кодек " + codecText +
        "; yt-dlp + ffmpeg об'єднують доріжки у MP4, субтитри — у VTT; SponsorBlock вирізає свої сегменти.";
      return;
    }
    const quality = $("#add-quality").value;
    const formats = (state.stream && state.stream.formats) || [];
    const fmt = formats.find((f) => f.name === quality);
    if (state.video && state.video.provider === "filmix") {
      note.textContent = quality === "best"
        ? "Filmix: best — найвища доступна якість (без Pro до 720p)."
        : "";
    } else if (quality === "best") {
      note.textContent = "best — автоматично найвища доступна якість без Premium-позначки.";
    } else if (fmt && fmt.premium) {
      note.textContent = "Ця якість позначена Premium: без підписки CDN віддає тизер. Потрібен вхід у налаштуваннях.";
    } else if (fmt && fmt.hls_only) {
      note.textContent = "Потік лише HLS — пряме MP4-завантаження може бути недоступним.";
    } else {
      note.textContent = "";
    }
  }

  function renderStreamOptions() {
    const stream = state.stream || {};
    const formats = stream.formats || [];
    const isYt = state.video && state.video.provider === "youtube";
    const qsel = $("#add-quality");
    let qualityOptions = '<option value="best">best — найкраща доступна</option>';
    for (const fmt of formats) {
      if (fmt.name === "best") continue;
      const marks = [];
      if (fmt.premium) marks.push("Premium");
      if (fmt.hls_only) marks.push("тільки HLS");
      const label = fmt.name + (marks.length ? " [" + marks.join(", ") + "]" : "");
      qualityOptions += `<option value="${esc(fmt.name)}">${esc(label)}</option>`;
    }
    qsel.innerHTML = qualityOptions;
    const providerName = (state.video && state.video.provider) || "hdrezka";
    const desiredQuality = isYt
      ? (((state.settings && state.settings.youtube) || {}).quality || "best")
      : (((state.settings && state.settings[providerName]) || {}).quality || "best");
    const hasDesired = desiredQuality === "best" ||
      formats.some((f) => f.name === desiredQuality);
    qsel.value = hasDesired ? desiredQuality : "best";

    if (isYt) {
      const codecs = stream.codecs || [];
      const orderText = configuredCodecOrder().map(codecLabel).join(" → ");
      let codecOptions = `<option value="">Авто — за пріоритетом (${esc(orderText)})</option>`;
      for (const c of codecs) {
        codecOptions += `<option value="${esc(c.name)}">${esc(c.label || codecLabel(c.name))}</option>`;
      }
      $("#add-codec").innerHTML = codecOptions;
      $("#add-codec").value = "";
    }

    const subs = stream.subtitles || [];
    $("#add-subs").innerHTML = subs.length
      ? subs.map((s) =>
        `<label><input type="checkbox" value="${esc(s.code)}"> ${esc(s.title)} (${esc(s.code)})</label>`).join("")
      : '<span class="hint">Немає субтитрів</span>';

    if (state.video && state.video.series) {
      $("#series-fields").classList.remove("hidden");
      const seasons = stream.seasons || [];
      let seasonOptions = `<option value="all">Всі сезони (${seasons.length})</option>`;
      for (const season of seasons) {
        seasonOptions += `<option value="${esc(season.season)}">${esc(season.name)} (${esc(season.episodes)} серій)</option>`;
      }
      $("#add-season").innerHTML = seasonOptions;
      $("#add-season").value = "all";
      $("#add-episodes").value = "all";
    } else {
      $("#series-fields").classList.add("hidden");
    }
    updateQualityNote();
    updateAddConfirm();
    if (!formats.length) setAddError("Немає доступних якостей для цього потоку");
  }

  $("#add-translator").addEventListener("change", () => {
    $("#add-episodes").value = "all";
    loadStream();
  });
  $("#add-quality").addEventListener("change", updateQualityNote);
  $("#add-codec").addEventListener("change", updateQualityNote);

  $("#playlist-list").addEventListener("change", updatePlaylistSummary);
  $("#playlist-all").addEventListener("click", () => {
    $$("#playlist-list input[type=checkbox]").forEach((el) => { el.checked = true; });
    updatePlaylistSummary();
  });
  $("#playlist-none").addEventListener("click", () => {
    $$("#playlist-list input[type=checkbox]").forEach((el) => { el.checked = false; });
    updatePlaylistSummary();
  });

  $("#add-confirm").addEventListener("click", async () => {
    const video = state.video;
    if (!video || !state.stream) return;
    const btn = $("#add-confirm");
    btn.disabled = true;
    setAddError("");
    let body;
    if (state.playlist) {
      const entries = selectedPlaylistEntries();
      if (!entries.length) {
        setAddError("Виберіть хоча б одне відео плейлиста");
        btn.disabled = false;
        return;
      }
      body = {
        provider: "youtube",
        entries: entries.map((e) => ({
          url: e.url,
          title: e.title,
          channel: e.channel || "",
        })),
        quality: $("#add-quality").value || "best",
        codec: $("#add-codec").value || null,
        subs: $$("#add-subs input:checked").map((c) => c.value),
      };
    } else {
      body = {
        provider: video.provider || "hdrezka",
        url: video.url,
        quality: $("#add-quality").value || "best",
        subs: $$("#add-subs input:checked").map((c) => c.value),
      };
      if (body.provider === "youtube") {
        body.codec = $("#add-codec").value || null;
      } else {
        body.translator_id = $("#add-translator").value;
      }
      if (body.provider !== "youtube" && video.series) {
        body.season = $("#add-season").value || "all";
        body.episodes = $("#add-episodes").value.trim() || "all";
      }
    }
    try {
      const data = await api("/api/tasks", { method: "POST", body });
      closeModal("add-modal");
      toast("Додано в чергу: " + ((data.tasks || []).length || 1));
      state.lastTasksJson = "";
      await refreshTasks();
    } catch (e) {
      setAddError(e.message);
    } finally {
      btn.disabled = false;
    }
  });

  // ---- Налаштування ----

  function showMsg(selector, text, kind) {
    const el = $(selector);
    el.textContent = text;
    el.className = "msg" + (kind ? " " + kind : "");
  }

  function hideMsg(selector) {
    const el = $(selector);
    el.textContent = "";
    el.className = "msg hidden";
  }

  function switchSettingsTab(name) {
    $$("#settings-modal [data-settings-tab]").forEach((btn) => {
      const active = btn.getAttribute("data-settings-tab") === name;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    $$("#settings-modal [data-panel]").forEach((panel) => {
      panel.classList.toggle("hidden", panel.getAttribute("data-panel") !== name);
    });
  }

  $("#settings-modal").addEventListener("click", (ev) => {
    const tab = ev.target.closest("[data-settings-tab]");
    if (tab) switchSettingsTab(tab.getAttribute("data-settings-tab"));
  });

  function setSelectValue(select, value) {
    const wanted = value || select.options[0].value;
    if (!Array.from(select.options).some((o) => o.value === wanted)) {
      const opt = document.createElement("option");
      opt.value = wanted;
      opt.textContent = wanted;
      select.appendChild(opt);
    }
    select.value = wanted;
  }

  function renderCodecOrder() {
    const box = $("#set-codec-order");
    box.innerHTML = state.codecOrder.map((name, i) => {
      const up = `<button type="button" class="btn codec-move" data-codec-move="${i}" data-codec-dir="-1" aria-label="Підняти ${esc(codecLabel(name))}"${i === 0 ? " disabled" : ""}>↑</button>`;
      const down = `<button type="button" class="btn codec-move" data-codec-move="${i}" data-codec-dir="1" aria-label="Опустити ${esc(codecLabel(name))}"${i === state.codecOrder.length - 1 ? " disabled" : ""}>↓</button>`;
      return `<div class="codec-row">
        <span class="codec-num">${i + 1}</span>
        <span class="codec-name">${esc(codecLabel(name))}</span>
        ${up}${down}
      </div>`;
    }).join("");
  }

  $("#set-codec-order").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-codec-move]");
    if (!btn || btn.disabled) return;
    const idx = Number(btn.getAttribute("data-codec-move"));
    const dir = Number(btn.getAttribute("data-codec-dir"));
    const target = idx + dir;
    if (target < 0 || target >= state.codecOrder.length) return;
    const item = state.codecOrder[idx];
    state.codecOrder[idx] = state.codecOrder[target];
    state.codecOrder[target] = item;
    renderCodecOrder();
  });

  function showDirStatus(text, kind) {
    const el = $("#dir-status");
    el.textContent = text;
    el.className = "msg" + (kind ? " " + kind : "");
  }

  async function checkDir() {
    const path = $("#set-download-dir").value.trim();
    const createBtn = $("#create-dir");
    createBtn.classList.add("hidden");
    if (!path) {
      showDirStatus("Вкажіть шлях до папки.", "error");
      return null;
    }
    try {
      const info = await api("/api/settings/check-dir", {
        method: "POST",
        body: { path: path },
      });
      const hasDisk = info.free_bytes !== null && info.free_bytes !== undefined;
      const free = hasDisk ? humanSize(info.free_bytes) : "?";
      const total = hasDisk && info.total_bytes !== null && info.total_bytes !== undefined
        ? humanSize(info.total_bytes) : "?";
      if (info.exists) {
        if (!info.writable) {
          showDirStatus("Папка існує, але недоступна для запису: " + info.path +
            ". Вільно: " + free + " із " + total + ".", "error");
        } else {
          showDirStatus("Папка існує: " + info.path +
            ". Вільно на диску: " + free + " із " + total + ".", "ok");
        }
      } else {
        showDirStatus("Папка не існує: " + info.path +
          (hasDisk ? ". Вільно на диску: " + free + "." : "."), "error");
        createBtn.classList.remove("hidden");
      }
      return info;
    } catch (e) {
      showDirStatus(e.message, "error");
      return null;
    }
  }

  async function openSettings() {
    try {
      const data = await api("/api/settings");
      state.settings = data.settings || {};
      const gen = state.settings.general || {};
      const hd = state.settings.hdrezka || {};
      const yt = state.settings.youtube || {};
      const fm = state.settings.filmix || {};
      $("#set-download-dir").value = gen.download_dir || "";
      $("#set-mirror").value = hd.mirror || "https://hdrezka.me";
      $("#set-login").value = hd.login || "";
      const password = $("#set-password");
      password.value = "";
      password.placeholder = hd.has_password ? "збережено — залиште порожнім" : "не задано";
      setSelectValue($("#set-hd-quality"), hd.quality || "best");
      setSelectValue($("#set-yt-quality"), yt.quality || "best");
      $("#set-filmix-mirror").value = fm.mirror || "https://filmix.gg";
      setSelectValue($("#set-filmix-quality"), fm.quality || "best");
      state.codecOrder = (yt.codec_order && yt.codec_order.length
        ? yt.codec_order.slice() : DEFAULT_CODEC_ORDER.slice());
      renderCodecOrder();
      hideMsg("#mirror-result");
      hideMsg("#filmix-mirror-result");
      hideMsg("#settings-msg");
      $("#dir-status").className = "msg hidden";
      $("#create-dir").classList.add("hidden");
      switchSettingsTab("general");
      openModal("settings-modal");
      checkDir();
    } catch (e) {
      toast(e.message);
    }
  }

  $("#btn-settings").addEventListener("click", openSettings);

  $("#check-dir").addEventListener("click", () => {
    checkDir();
  });

  $("#create-dir").addEventListener("click", async () => {
    const btn = $("#create-dir");
    btn.disabled = true;
    try {
      await api("/api/settings/create-dir", {
        method: "POST",
        body: { path: $("#set-download-dir").value.trim() },
      });
      toast("Папку створено");
      await checkDir();
    } catch (e) {
      showDirStatus(e.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  $("#test-mirror").addEventListener("click", async () => {
    const btn = $("#test-mirror");
    btn.disabled = true;
    showMsg("#mirror-result", "Перевірка...", "");
    try {
      const data = await api("/api/settings/test", {
        method: "POST",
        body: { mirror: $("#set-mirror").value.trim() },
      });
      showMsg("#mirror-result", data.message || "Дзеркало доступне", "ok");
    } catch (e) {
      showMsg("#mirror-result", e.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  $("#test-filmix-mirror").addEventListener("click", async () => {
    const btn = $("#test-filmix-mirror");
    btn.disabled = true;
    showMsg("#filmix-mirror-result", "Перевірка...", "");
    try {
      const data = await api("/api/settings/test", {
        method: "POST",
        body: { provider: "filmix", mirror: $("#set-filmix-mirror").value.trim() },
      });
      showMsg("#filmix-mirror-result", data.message || "Дзеркало Filmix доступне", "ok");
    } catch (e) {
      showMsg("#filmix-mirror-result", e.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  $("#save-settings").addEventListener("click", async () => {
    const btn = $("#save-settings");
    btn.disabled = true;
    hideMsg("#settings-msg");
    try {
      const data = await api("/api/settings", {
        method: "POST",
        body: {
          general: {
            download_dir: $("#set-download-dir").value.trim(),
          },
          hdrezka: {
            mirror: $("#set-mirror").value.trim(),
            login: $("#set-login").value.trim(),
            password: $("#set-password").value,
            quality: $("#set-hd-quality").value,
          },
          youtube: {
            quality: $("#set-yt-quality").value,
            codec_order: state.codecOrder.slice(),
          },
          filmix: {
            mirror: $("#set-filmix-mirror").value.trim(),
            quality: $("#set-filmix-quality").value,
          },
        },
      });
      state.settings = data.settings || {};
      const hd = state.settings.hdrezka || {};
      $("#set-password").value = "";
      $("#set-password").placeholder = hd.has_password ? "збережено — залиште порожнім" : "не задано";
      showMsg("#settings-msg", "Збережено", "ok");
      toast("Налаштування збережено");
      await checkDir();
    } catch (e) {
      showMsg("#settings-msg", e.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  // ---- Старт ----

  loadSettings();
  refreshTasks();
  setInterval(refreshTasks, 1000);
})();
