/* Optional meeting analysis UI. All model/source values enter the DOM as text. */
(() => {
  "use strict";
  const labels = {
    queued: "В очереди", waiting_resources: "Ожидание завершения распознавания",
    running: "Анализируется", completed: "Готово", failed: "Ошибка анализа",
    cancelled: "Отменено", cancelling: "Отменяется", paused: "Приостановлено",
  };
  const terminal = new Set(["completed", "failed", "cancelled"]);
  function node(tag, content, className) {
    const element = document.createElement(tag);
    if (content !== undefined) element.textContent = String(content);
    if (className) element.className = className;
    return element;
  }
  function time(ms) {
    if (!Number.isFinite(ms)) return "время не указано";
    const s = Math.floor(ms / 1000);
    return [Math.floor(s / 3600), Math.floor(s % 3600 / 60), s % 60]
      .map((v) => String(v).padStart(2, "0")).join(":");
  }
  function mount(parent, initialOptions) {
    let options = { ...initialOptions };
    let alive = true;
    let version = 0;
    let discovery = 0;
    let timer = null;
    let busy = false;
    let pending = false;
    let queueLoaded = false;
    let profiles = [];
    let activeResult = null;
    let pendingKey = null;
    let launchedRunId = null;
    const section = node("section", undefined, "meeting-analysis");
    section.hidden = true;
    const heading = node("h3", "Итоги встречи");
    const revision = node("p", undefined, "analysis-revision");
    const status = node("p");
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    const select = node("select");
    select.setAttribute("aria-label", "Профиль анализа встречи");
    const start = node("button", "Сформировать итоги");
    start.type = "button";
    const toolbar = node("div", undefined, "analysis-toolbar");
    const actions = node("div", undefined, "analysis-actions");
    const cloudNotice = node("p", "Kimi получит текст этой ревизии, подписи говорящих и таймкоды.", "analysis-notice");
    cloudNotice.hidden = true;
    const availability = node("div", undefined, "analysis-availability");
    availability.hidden = true;
    const unavailableText = node("p");
    const configure = node("button", "Настроить Kimi", "secondary");
    configure.type = "button";
    configure.addEventListener("click", () => options.onConfigureKimi?.());
    availability.append(unavailableText, configure);
    const latestResult = node("button", "Открыть результат");
    latestResult.type = "button";
    latestResult.className = "secondary";
    latestResult.hidden = true;
    let latestCompleted = null;
    latestResult.addEventListener("click", () => { if (latestCompleted) openResult(latestCompleted); });
    const title = node("div");
    title.append(heading, revision);
    actions.append(start, latestResult);
    toolbar.append(title, actions);
    const profileLabel = node("label", "Способ анализа", "analysis-provider");
    profileLabel.append(select);
    const currentRuns = node("div", undefined, "analysis-current");
    const history = node("details", undefined, "analysis-history");
    const historyTitle = node("summary", "История анализов");
    const list = node("div");
    history.append(historyTitle, list);
    const output = node("div");
    section.append(toolbar, availability, profileLabel, cloudNotice, status, currentRuns, output, history);
    parent.append(section);

    async function request(path, init = {}) {
      // A supplied host request receives paths relative to /api/v1, matching app.js.
      if (options.request) return options.request(path, init);
      const headers = new Headers(init.headers || {});
      if (init.body) headers.set("Content-Type", "application/json");
      if (init.method && init.method !== "GET") {
        const csrf = typeof options.csrf === "function" ? options.csrf() :
          (options.csrfToken || options.csrf || "");
        headers.set("X-CSRF-Token", csrf);
      }
      const response = await fetch("/api/v1" + path, { ...init, headers, credentials: "same-origin" });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) {
        const error = new Error(body.message || "Анализ временно недоступен");
        error.code = body.code;
        error.status = response.status;
        throw error;
      }
      return body;
    }
    function base() { return "/jobs/" + encodeURIComponent(options.jobId) + "/analyses"; }
    function showError(error) {
      if (!alive) return;
      if (error.code === "analysis_disabled") section.hidden = true;
      status.textContent = error.status === 401 ? "Войдите снова для просмотра анализа." :
        error.code === "analysis_disabled" ? "Анализ встреч отключён." :
        error.code === "analysis_conflict" ? "Анализ этой встречи уже запущен. Дождитесь завершения." :
          "Не удалось выполнить анализ. Попробуйте позже.";
    }
    function updateRevision() {
      revision.textContent = "Сохранённая транскрипция · ревизия " +
        (options.revisionNumber || options.revisionId || "—");
      const selected = profiles.find((profile) => profile.id === select.value);
      const external = selected?.external === true;
      const available = profiles.some((profile) => profile.available !== false);
      const kimiAvailable = profiles.some((profile) => profile.external && profile.available !== false);
      availability.hidden = !options.showAvailability || kimiAvailable;
      configure.hidden = !options.onConfigureKimi;
      unavailableText.textContent = options.onConfigureKimi ? "Kimi ещё не подключена." :
        "Kimi недоступна для вашей учётной записи. Доступ настраивает администратор.";
      cloudNotice.hidden = !external;
      start.hidden = !available;
      profileLabel.hidden = !available;
      start.disabled = busy || pending || !queueLoaded || !options.revisionId || !selected ||
        selected.available === false;
      select.disabled = busy || pending || !queueLoaded;
      start.textContent = busy ? "Отправляем…" : pending ? "Анализ уже запущен" :
        external ? "Анализировать с Kimi" : selected ? "Анализировать локально" : "Сформировать итоги";
    }
    function renderEvidence(container, evidence, run) {
      for (const item of evidence || []) {
        const line = node("p", undefined, "analysis-evidence");
        const link = node("a", (item.speaker_label ? item.speaker_label + " · " : "") +
          time(item.start_ms) + " · фрагмент " + item.source_segment_id);
        link.href = "#segment-" + encodeURIComponent(item.source_segment_id);
        link.addEventListener("click", (event) => {
          if (options.onEvidence) {
            event.preventDefault();
            options.onEvidence({ revisionId: run.revision_id,
              segmentId: item.source_segment_id, startMs: item.start_ms });
          }
        });
        line.append(link, node("blockquote", item.quote));
        container.append(line);
      }
    }
    function renderResult(run, result) {
      output.replaceChildren();
      output.append(node("h4", "Результат · ревизия " + (run.revision_number || run.revision_id)),
        node("p", "Не проверено человеком. Ссылки на фрагменты не гарантируют верность вывода."));
      const sections = [["Краткое резюме", [result.summary]], ["Темы", result.topics],
        ["Решения", result.decisions], ["Поручения", result.action_items],
        ["Открытые вопросы", result.open_questions], ["Ключевые моменты", result.key_moments]];
      for (const [title, items] of sections) {
        output.append(node("h4", title));
        if (!items?.length) output.append(node("p", "Не указаны"));
        for (const item of items || []) {
          const article = node("article");
          article.append(node("p", item.text || item.description || ""));
          const decisionStatuses = { active: "Действует", cancelled: "Отменено",
            superseded: "Заменено поздним решением", conflict: "Есть противоречие" };
          if (item.status) article.append(node("p", decisionStatuses[item.status] || "Требует проверки"));
          if (item.supersedes?.length) {
            article.append(node("p", "Изменяет ранее обсуждённое: " + item.supersedes.join(", ")));
          }
          if (Object.hasOwn(item, "description")) {
            article.append(node("p", "Ответственный: " + (item.assignee_text || "не указан") +
              "; срок: " + (item.due_text || "не указан")));
          }
          renderEvidence(article, item.evidence, run);
          output.append(article);
        }
      }
      for (const warning of result.warnings || []) output.append(node("p", warning));
      const downloads = node("p");
      for (const [title, format] of [["Скачать JSON", "json"], ["Открыть HTML", "html"]]) {
        const link = node("a", title);
        link.href = "/api/v1" + base() + "/" + encodeURIComponent(run.id) + "/result?format=" + format;
        link.target = "_blank";
        link.rel = "noopener";
        downloads.append(link, document.createTextNode(" "));
      }
      output.append(downloads);
    }
    async function openResult(run) {
      const current = version;
      try {
        const response = await request(base() + "/" + encodeURIComponent(run.id) + "/result");
        if (!alive || current !== version) return;
        activeResult = run.id;
        renderResult(response.analysis || run, response.result);
      } catch (error) { if (current === version) showError(error); }
    }
    async function refresh() {
      const current = version;
      clearTimeout(timer);
      queueLoaded = false;
      updateRevision();
      try {
        const response = await request(base());
        if (!alive || current !== version) return;
        list.replaceChildren();
        currentRuns.replaceChildren();
        latestCompleted = (response.items || []).find((run) =>
          run.status === "completed" && run.revision_id === options.revisionId) || null;
        latestResult.hidden = !latestCompleted;
        pending = false;
        let historical = 0;
        for (const run of response.items || []) {
          const row = node("div", undefined, "analysis-run");
          const provider = run.profile_id === "kimi-cloud" ? "Kimi · " :
            run.profile_id ? "Локальный анализ · " : "";
          row.append(node("span", provider + (labels[run.status] || "Ожидание") + " · ревизия " +
            (run.revision_number || run.revision_id) +
            (run.total_chunks ? " · блоки " + (run.completed_chunks || 0) + "/" + run.total_chunks : "") + " "));
          if (run.status === "completed") {
            const view = node("button", "Результат");
            view.type = "button";
            view.addEventListener("click", () => openResult(run));
            row.append(view);
          } else if (!terminal.has(run.status)) {
            pending = true;
            const cancel = node("button", run.cancel_requested ? "Отмена запрошена" : "Отменить");
            cancel.type = "button";
            cancel.disabled = !!run.cancel_requested;
            cancel.addEventListener("click", async () => {
              cancel.disabled = true;
              try {
                await request(base() + "/" + encodeURIComponent(run.id) + "/cancel", { method: "POST" });
                if (alive && current === version) await refresh();
              } catch (error) { if (current === version) showError(error); }
            });
            row.append(cancel);
          }
          if (terminal.has(run.status)) {
            historical++;
            if (run.status === "failed") row.append(node("p",
              run.error_message || "Анализ не завершён. Можно повторить запуск; исходный текст сохранён.", "analysis-run-error"));
            list.append(row);
          } else currentRuns.append(row);
        }
        history.hidden = historical === 0;
        historyTitle.textContent = "История анализов · " + historical;
        queueLoaded = true;
        status.textContent = pending ? "По этой записи уже выполняется анализ." : "";
        const launchedRun = (response.items || []).find((run) => run.id === launchedRunId);
        if (!pending && launchedRun?.status === "failed") {
          status.textContent = launchedRun.error_message || "Анализ не завершён. Повторите запуск.";
        }
        updateRevision();
        if (pending) timer = setTimeout(refresh, 3000);
      } catch (error) {
        if (current === version) { showError(error); updateRevision(); timer = setTimeout(refresh, 3000); }
      }
    }
    start.addEventListener("click", async () => {
      if (start.disabled || busy || pending || !queueLoaded || !options.revisionId) return;
      busy = true;
      updateRevision();
      const current = version;
      // Preserve a key after an ambiguous transport error so retry cannot duplicate a run.
      pendingKey ||= crypto.randomUUID();
      try {
        const created = await request(base(), { method: "POST", body: JSON.stringify({
          revision_id: options.revisionId, profile_id: select.value, idempotency_key: pendingKey,
          ...(profiles.some((profile) => profile.id === select.value && profile.external) ?
            { allow_external: true } : {}),
        }) });
        if (!alive || current !== version) return;
        launchedRunId = created?.analysis?.id || null;
        pendingKey = null;
        pending = true;
        status.textContent = "Анализ поставлен в очередь. Исходный текст сохранён.";
        await refresh();
      } catch (error) {
        if (alive && current === version) {
          if (error.code === "analysis_conflict") {
            pending = true;
            queueLoaded = false;
            await refresh();
          }
          if (alive && current === version) showError(error);
        }
      }
      finally { if (alive && current === version) { busy = false; updateRevision(); } }
    });
    select.addEventListener("change", () => { pendingKey = null; updateRevision(); });
    async function initialize({ preferKimi = false } = {}) {
      const current = version;
      const attempt = ++discovery;
      try {
        const response = await request("/analysis/profiles");
        if (!alive || current !== version || discovery !== attempt) return;
        profiles = response.items || [];
        section.hidden = !response.enabled && !response.history_available && !options.showAvailability;
        const previous = preferKimi ? "" : select.value;
        const choose = node("option", "Выберите способ анализа");
        choose.value = "";
        choose.disabled = true;
        select.replaceChildren(choose, ...profiles.map((profile) => {
          const option = node("option", profile.label || profile.id);
          option.value = profile.id;
          option.disabled = profile.available === false;
          return option;
        }));
        if (profiles.some((profile) => profile.id === previous && profile.available !== false)) {
          select.value = previous;
        } else {
          const preferred = profiles.find((profile) => profile.external && profile.available !== false) ||
            (!options.showAvailability && profiles.find((profile) => profile.available !== false));
          select.value = preferred?.id || "";
        }
        if (select.value !== previous) pendingKey = null;
        updateRevision();
        if (response.enabled || response.history_available) await refresh();
      } catch (error) {
        if (alive && current === version && discovery === attempt &&
            (error.status === 404 || error.code === "analysis_disabled")) {
          section.hidden = true;
          return;
        }
        if (alive && current === version && discovery === attempt) {
          section.hidden = false;
          showError(error);
        }
      }
    }
    updateRevision();
    initialize();
    return {
      destroy() { alive = false; version++; clearTimeout(timer); section.remove(); },
      update(next) {
        version++; clearTimeout(timer); busy = false; pending = false; queueLoaded = false;
        pendingKey = null; activeResult = null; launchedRunId = null;
        latestCompleted = null; latestResult.hidden = true;
        options = { ...options, ...next }; output.replaceChildren(); list.replaceChildren();
        currentRuns.replaceChildren();
        status.textContent = ""; updateRevision(); initialize();
      },
      refresh,
      reloadProfiles: initialize,
      get activeResult() { return activeResult; },
    };
  }
  window.NextMeetingAnalysis = Object.freeze({ mount });
})();
