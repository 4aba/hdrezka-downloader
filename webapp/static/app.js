/* HDrezka Downloader — мінімалістичний веб-інтерфейс без залежностей. */
(function () {
  "use strict";

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  const state = {
    tasks: [],
    lastTasksJson: "",
    filter: "all",
    mode: "hdrezka",
    video: null,
    stream: null,
    streamSeq: 0,
    results: [],
    resultsProvider: "hdrezka",
    settings: null,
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

  // ---- Модальні вікна ----

  function openModal(id) {
    const el = document.getElementById(id);
    if (el) el.classList.remove("hidden");
  }

  function closeModal(id) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.add("hidden");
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
      return btn("pause", "Пауза") + btn("delete", "Скасувати");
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
    const provider = task.provider === "direct"
      ? "URL"
      : (task.provider === "youtube" ? "YouTube" : "HDrezka");
    let metaHtml;
    if (task.provider === "direct") {
      metaHtml = `<div class="meta-line"><span class="muted">Файл:</span> ${esc(task.file_name || task.title || "—")}</div>`;
    } else if (task.provider === "youtube") {
      metaHtml = `<div class="meta-line"><span class="muted">Канал:</span> ${esc(task.channel || "—")}</div>
                  <div class="meta-line"><span class="muted">Якість:</span> ${esc(task.actual_quality || task.quality || "best")}</div>`;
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
      if (state.filter === "all") empty.textContent = "Тут поки нічого немає. Додайте фільм, серіал, відео YouTube або прямий URL вище.";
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
    btn.disabled = true;
    try {
      if (action === "pause" || action === "resume") {
        await api("/api/tasks/" + id + "/" + action, { method: "POST", body: {} });
      } else if (action === "delete") {
        await api("/api/tasks/" + id, { method: "DELETE" });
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

  // ---- Додавання ----

  function setMode(mode) {
    state.mode = mode;
    $$(".mode").forEach((b) => {
      const active = b.getAttribute("data-mode") === mode;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
    const direct = mode === "direct";
    $("#direct-filename").classList.toggle("hidden", !direct);
    if (direct) {
      $("#query").placeholder = "https://example.com/file.mp4";
    } else if (mode === "youtube") {
      $("#query").placeholder = "Посилання YouTube або назва відео";
    } else {
      $("#query").placeholder = "Назва фільму/серіалу або URL сторінки HDrezka";
    }
    $("#query").type = direct ? "url" : "search";
    $("#add-submit").textContent = direct ? "Додати" : "Знайти";
  }

  $$(".mode").forEach((btn) => {
    btn.addEventListener("click", () => setMode(btn.getAttribute("data-mode")));
  });

  $("#add-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const queryEl = $("#query");
    const value = queryEl.value.trim();
    if (!value) {
      toast("Введіть назву або URL");
      return;
    }
    const submit = $("#add-submit");
    submit.disabled = true;
    if (state.mode === "direct") {
      try {
        await api("/api/tasks", {
          method: "POST",
          body: {
            provider: "direct",
            url: value,
            filename: $("#direct-filename").value.trim(),
          },
        });
        queryEl.value = "";
        $("#direct-filename").value = "";
        toast("Додано в чергу");
        state.lastTasksJson = "";
        await refreshTasks();
      } catch (e) {
        toast(e.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }
    submit.textContent = "Пошук...";
    try {
      const data = await api("/api/resolve", {
        method: "POST",
        body: { provider: state.mode, query: value },
      });
      if (data.kind === "results") {
        state.resultsProvider = state.mode;
        renderResults(data.items || []);
        openModal("results-modal");
      } else if (data.kind === "video") {
        openAddModal(data.video);
      } else {
        toast("Немає даних для додавання");
      }
    } catch (e) {
      toast(e.message);
    } finally {
      submit.disabled = false;
      submit.textContent = state.mode === "direct" ? "Додати" : "Знайти";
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

  // ---- Вікно додавання HDrezka ----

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

  function openAddModal(video) {
    state.video = video;
    state.stream = null;
    state.streamSeq += 1;
    const meta = $("#add-video-meta");
    const isYt = video.provider === "youtube";
    if (isYt) {
      const parts = ["YouTube"];
      if (video.channel) parts.push(video.channel);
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
    if (isYt) {
      tsel.innerHTML = "";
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
    setAddError("");
    $("#add-confirm").disabled = true;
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
          ? { provider: "youtube", url: video.url }
          : { provider: "hdrezka", url: video.url, translator_id: translatorId },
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

  function updateQualityNote() {
    const note = $("#add-quality-note");
    if (state.video && state.video.provider === "youtube") {
      note.textContent = "YouTube: yt-dlp + ffmpeg; окремі відео- й аудіодоріжки об'єднуються у MP4, субтитри — у VTT.";
      return;
    }
    const quality = $("#add-quality").value;
    const formats = (state.stream && state.stream.formats) || [];
    const fmt = formats.find((f) => f.name === quality);
    if (quality === "best") {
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
    qsel.value = "best";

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
    $("#add-confirm").disabled = formats.length === 0;
    if (!formats.length) setAddError("Немає доступних якостей для цього потоку");
  }

  $("#add-translator").addEventListener("change", () => {
    $("#add-episodes").value = "all";
    loadStream();
  });
  $("#add-quality").addEventListener("change", updateQualityNote);

  $("#add-confirm").addEventListener("click", async () => {
    const video = state.video;
    if (!video || !state.stream) return;
    const btn = $("#add-confirm");
    btn.disabled = true;
    setAddError("");
    const body = {
      provider: video.provider || "hdrezka",
      url: video.url,
      quality: $("#add-quality").value || "best",
      subs: $$("#add-subs input:checked").map((c) => c.value),
    };
    if (body.provider !== "youtube") body.translator_id = $("#add-translator").value;
    if (body.provider === "hdrezka" && video.series) {
      body.season = $("#add-season").value || "all";
      body.episodes = $("#add-episodes").value.trim() || "all";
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

  async function openSettings() {
    try {
      const data = await api("/api/settings");
      state.settings = data.settings || {};
      const hd = state.settings.hdrezka || {};
      $("#set-mirror").value = hd.mirror || "https://hdrezka.me";
      $("#set-login").value = hd.login || "";
      const password = $("#set-password");
      password.value = "";
      password.placeholder = hd.has_password ? "збережено — залиште порожнім" : "не задано";
      hideMsg("#mirror-result");
      hideMsg("#settings-msg");
      openModal("settings-modal");
    } catch (e) {
      toast(e.message);
    }
  }

  $("#btn-settings").addEventListener("click", openSettings);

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

  $("#save-settings").addEventListener("click", async () => {
    const btn = $("#save-settings");
    btn.disabled = true;
    hideMsg("#settings-msg");
    try {
      const data = await api("/api/settings", {
        method: "POST",
        body: {
          hdrezka: {
            mirror: $("#set-mirror").value.trim(),
            login: $("#set-login").value.trim(),
            password: $("#set-password").value,
          },
        },
      });
      state.settings = data.settings || {};
      const hd = state.settings.hdrezka || {};
      $("#set-password").value = "";
      $("#set-password").placeholder = hd.has_password ? "збережено — залиште порожнім" : "не задано";
      showMsg("#settings-msg", "Збережено", "ok");
      toast("Налаштування збережено");
    } catch (e) {
      showMsg("#settings-msg", e.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  // ---- Старт ----

  setMode("hdrezka");
  refreshTasks();
  setInterval(refreshTasks, 1000);
})();
