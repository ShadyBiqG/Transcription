const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { webcrypto } = require("node:crypto");

class Element {
  constructor(tag) { this.tagName = tag; this.children = []; this.listeners = {}; this.value = ""; }
  set innerHTML(_) { throw new Error("Untrusted HTML must not be inserted"); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) {
    this.children = children;
    if (this.tagName === "select") this.value = children[0]?.value || "";
  }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  remove() { this.removed = true; }
}
function all(element) { return [element, ...element.children.flatMap(all)]; }
function harness(request, options = {}) {
  const window = {};
  const context = { window, document: {
    createElement: (tag) => new Element(tag),
    createTextNode: (text) => { const e = new Element("#text"); e.textContent = text; return e; },
  }, crypto: webcrypto, Headers, setTimeout: () => 1, clearTimeout() {} };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,
    "../../src/local_voice_transcriber/static/analysis.js"), "utf8"), context);
  const parent = new Element("div");
  const controller = window.NextMeetingAnalysis.mount(parent, {
    jobId: "job-1", revisionId: "revision-old", revisionNumber: 3, request, ...options,
  });
  return { parent, controller };
}
const settle = () => new Promise((resolve) => setImmediate(resolve));

test("disabled feature remains hidden and never polls jobs", async () => {
  const calls = [];
  const { parent } = harness(async (url) => { calls.push(url); return { enabled: false, items: [] }; });
  await settle();
  assert.equal(parent.children[0].hidden, true);
  assert.deepEqual(calls, ["/analysis/profiles"]);
});

test("Kimi run is an explicit choice for the displayed revision and old results stay visible", async () => {
  const payloads = [];
  let configured = true;
  const { parent, controller } = harness(async (url, init = {}) => {
    if (url === "/analysis/profiles") return configured ? { enabled: true, items: [
      { id: "kimi-cloud", external: true, available: true },
    ] } : { enabled: false, history_available: true, items: [] };
    if (init.method === "POST") payloads.push(JSON.parse(init.body));
    return { items: [{ id: "old", revision_id: "revision-old", status: "completed" }] };
  });
  await settle();
  const start = all(parent).find((element) => element.textContent === "Анализировать с Kimi");
  assert.ok(all(parent).some((element) =>
    !element.hidden && element.textContent?.includes("Kimi получит текст этой ревизии")));
  await start.listeners.click();
  assert.equal(payloads[0].profile_id, "kimi-cloud");
  assert.equal(payloads[0].revision_id, "revision-old");
  assert.equal(payloads[0].allow_external, true);
  configured = false;
  controller.update({ revisionId: "revision-old" });
  await settle();
  assert.equal(parent.children[0].hidden, false);
  assert.ok(all(parent).some((element) => element.textContent === "Результат"));
  assert.equal(start.disabled, true);
});

test("old recording offers setup and defaults to Kimi once both providers are available", async () => {
  let configured = false;
  let settingsOpened = 0;
  const local = { id: "default", label: "Локальный анализ встречи", available: true };
  const cloud = { id: "kimi-cloud", label: "Kimi", external: true, available: true };
  const { parent, controller } = harness(async (url) => {
    if (url === "/analysis/profiles") return { enabled: true, items: configured ? [local, cloud] : [local] };
    return { items: [{ id: "old", revision_id: "revision-old", profile_id: "default",
      status: "failed", error_message: "Старая ошибка" }] };
  }, { showAvailability: true, onConfigureKimi: () => { settingsOpened++; } });
  await settle();
  const start = all(parent).find((element) => element.textContent === "Сформировать итоги");
  const select = all(parent).find((element) => element.tagName === "select");
  const setup = all(parent).find((element) => element.textContent === "Настроить Kimi");
  assert.equal(select.value, "");
  assert.equal(start.disabled, true);
  setup.listeners.click();
  assert.equal(settingsOpened, 1);
  select.value = "default";
  select.listeners.change();
  assert.equal(start.textContent, "Анализировать локально");
  assert.equal(start.disabled, false);
  configured = true;
  await controller.reloadProfiles({ preferKimi: true });
  assert.equal(select.value, "kimi-cloud");
  assert.equal(start.textContent, "Анализировать с Kimi");
  assert.ok(all(parent).some((element) => element.textContent?.startsWith("Локальный анализ · Ошибка")));
  assert.equal(all(parent).find((element) => element.role === "status").textContent, "");
});

test("old backend without optional profiles endpoint stays hidden and never polls jobs", async () => {
  const calls = [];
  const { parent } = harness(async (url) => {
    calls.push(url);
    const error = new Error("Not Found");
    error.status = 404;
    throw error;
  });
  await settle();
  assert.equal(parent.children[0].hidden, true);
  assert.deepEqual(calls, ["/analysis/profiles"]);
});

test("ambiguous retry keeps idempotency key, explicit repeat gets a new key", async () => {
  const payloads = [];
  let fail = true;
  const { parent } = harness(async (url, init = {}) => {
    if (url === "/analysis/profiles") return { enabled: true, items: [{ id: "default" }] };
    if (init.method === "POST") {
      payloads.push(JSON.parse(init.body));
      if (fail) { fail = false; throw new Error("transport uncertain"); }
      return { analysis: { id: "new" } };
    }
    return { items: [] };
  });
  await settle();
  const button = all(parent).find((e) => e.tagName === "button");
  await button.listeners.click();
  await button.listeners.click();
  await button.listeners.click();
  assert.equal(payloads.length, 3);
  assert.equal(payloads[0].revision_id, "revision-old");
  assert.equal(payloads[0].idempotency_key, payloads[1].idempotency_key);
  assert.notEqual(payloads[1].idempotency_key, payloads[2].idempotency_key);
});

test("renders model content as text and evidence targets its pinned revision", async () => {
  let evidence;
  const run = { id: "run-1", status: "completed", revision_id: "revision-old", revision_number: 3 };
  const { parent, controller } = harness(async (url) => {
    if (url === "/analysis/profiles") return { enabled: true, items: [{ id: "default" }] };
    if (url.endsWith("/result")) return { analysis: run, result: {
      summary: { text: "<script>bad()</script>", evidence: [{
        quote: '<img src=x onerror="bad()">', source_segment_id: "seg/<bad>", start_ms: 5000,
      }] }, topics: [], decisions: [], action_items: [], open_questions: [], key_moments: [],
    } };
    return { items: [run] };
  }, { onEvidence: (value) => { evidence = value; } });
  await settle();
  const view = all(parent).find((e) => e.tagName === "button" && e.textContent === "Результат");
  view.listeners.click();
  await settle();
  assert.ok(all(parent).some((e) => e.textContent === "<script>bad()</script>"));
  assert.ok(!all(parent).some((e) => e.tagName === "script" || e.tagName === "img"));
  const link = all(parent).find((e) => e.tagName === "a" && e.href.startsWith("#segment-"));
  link.listeners.click({ preventDefault() {} });
  assert.equal(evidence.revisionId, "revision-old");
  assert.equal(evidence.segmentId, "seg/<bad>");
  assert.equal(evidence.startMs, 5000);
  controller.destroy();
  assert.equal(parent.children[0].removed, true);
});

test("launch waits for queue lookup and remains blocked across revision changes while a run is active", async () => {
  let resolveQueue;
  let posts = 0;
  let runs = [{ id: "running-1", revision_id: "another-revision", status: "queued" }];
  let first = true;
  const { parent, controller } = harness(async (url, init = {}) => {
    if (url === "/analysis/profiles") return { enabled: true, items: [{ id: "default" }] };
    if (init.method === "POST") { posts++; return {}; }
    if (first) {
      first = false;
      return new Promise((resolve) => { resolveQueue = resolve; });
    }
    return { items: runs };
  });
  await settle();
  const start = all(parent).find((e) => e.tagName === "button");
  assert.equal(start.disabled, true);
  await start.listeners.click();
  assert.equal(posts, 0);
  resolveQueue({ items: runs });
  await settle();
  assert.equal(start.disabled, true);
  controller.update({ revisionId: "revision-new", revisionNumber: 4 });
  await settle();
  assert.equal(start.disabled, true);
  await start.listeners.click();
  assert.equal(posts, 0);
  runs = [{ ...runs[0], status: "failed", error_message: "Модель не вернула проверяемый результат." }];
  await controller.refresh();
  assert.equal(start.disabled, false);
  assert.ok(all(parent).some((e) => e.textContent === "Модель не вернула проверяемый результат."));
});

test("accepted queued run blocks another click and queue lookup failure keeps launch disabled", async () => {
  let posts = 0;
  let failLookup = false;
  const { parent, controller } = harness(async (url, init = {}) => {
    if (url === "/analysis/profiles") return { enabled: true, items: [{ id: "default" }] };
    if (init.method === "POST") { posts++; return { analysis: { id: "new", status: "queued" } }; }
    if (failLookup) throw new Error("offline");
    return { items: posts ? [{ id: "new", status: "queued" }] : [] };
  });
  await settle();
  const start = all(parent).find((e) => e.tagName === "button");
  await start.listeners.click();
  assert.equal(start.disabled, true);
  await start.listeners.click();
  assert.equal(posts, 1);
  failLookup = true;
  await controller.refresh();
  assert.equal(start.disabled, true);
});

test("another tab winning the launch race refreshes the queue and blocks a second submission", async () => {
  let posts = 0;
  let lookups = 0;
  const { parent } = harness(async (url, init = {}) => {
    if (url === "/analysis/profiles") return { enabled: true, items: [{ id: "default" }] };
    if (init.method === "POST") {
      posts++;
      const error = new Error("already active");
      error.status = 409;
      error.code = "analysis_conflict";
      throw error;
    }
    lookups++;
    return { items: posts ? [{ id: "other-tab", status: "running" }] : [] };
  });
  await settle();
  const start = all(parent).find((e) => e.tagName === "button");
  assert.equal(start.disabled, false);
  await start.listeners.click();
  assert.equal(lookups, 2);
  assert.equal(start.disabled, true);
  assert.ok(all(parent).some((e) => e.textContent === "Анализ этой встречи уже запущен. Дождитесь завершения."));
  await start.listeners.click();
  assert.equal(posts, 1);
});
