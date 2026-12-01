(() => {
  "use strict";
  const path = "/admin/analysis/kimi";
  const form = document.getElementById("kimi-settings-form");
  const key = document.getElementById("kimi-api-key");
  const model = document.getElementById("kimi-model");
  const allow = document.getElementById("kimi-allow-users");
  const save = document.getElementById("kimi-save");
  const check = document.getElementById("kimi-check");
  const remove = document.getElementById("kimi-delete");
  const status = document.getElementById("kimi-settings-status");
  const secure = location.protocol === "https:" ||
    ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
  let version = 0;
  let request = null;
  let onChange = null;
  let configured = false;

  function setButtons(busy) {
    save.disabled = key.disabled = model.disabled = allow.disabled = busy || !secure;
    check.disabled = remove.disabled = save.disabled || !configured;
  }

  function render(data) {
    configured = data.configured;
    model.value = data.model_id;
    allow.checked = data.allow_users;
    key.placeholder = configured ? "Оставьте пустым, чтобы сохранить текущий ключ" : "";
    status.textContent = !secure ? "Для ввода ключа откройте приложение по HTTPS или на localhost." :
      configured ? "Ключ сохранён на сервере." : "Ключ не настроен.";
  }

  async function submit(method, url, body) {
    if (!request || !secure) return;
    const active = version;
    setButtons(true);
    status.textContent = method === "POST" ? "Проверяем соединение с Kimi…" : "Сохраняем настройки…";
    try {
      const result = await request(url, { method, ...(body === undefined ? {} : {
        body: JSON.stringify(body), headers: { "Content-Type": "application/json" },
      }) });
      if (active !== version) return;
      render(result);
      if (result.connected) status.textContent = "Kimi принял ключ и вернул тестовый ответ.";
      if (method !== "POST") onChange?.();
    } catch (error) {
      if (active === version) status.textContent = error.message || "Не удалось обновить настройки Kimi.";
    } finally {
      if (active === version) setButtons(false);
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (save.disabled) return;
    const data = { model_id: model.value, allow_users: allow.checked };
    if (key.value.trim()) data.api_key = key.value.trim();
    key.value = "";
    void submit("PUT", path, data);
  });
  check.addEventListener("click", () => { if (!check.disabled) void submit("POST", path + "/check"); });
  remove.addEventListener("click", () => {
    if (remove.disabled) return;
    key.value = "";
    void submit("DELETE", path);
  });

  window.NextKimiSettings = {
    async load(fetchSettings, onSaved) {
      const active = ++version;
      request = fetchSettings;
      onChange = onSaved;
      setButtons(true);
      try {
        const data = await request(path);
        if (version !== active) return;
        render(data);
        setButtons(false);
      } catch (error) {
        if (version === active) status.textContent = error.message || "Настройки Kimi недоступны.";
      }
    },
    clearKey() { key.value = ""; },
    reset() {
      version++;
      request = null;
      onChange = null;
      configured = false;
      form.reset();
      key.value = "";
      key.placeholder = "";
      status.textContent = "";
      setButtons(true);
    },
  };
})();
