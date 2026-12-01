// Execute the real application functions with the optional panel replaced at its boundary.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { webcrypto } = require("node:crypto");

class Element {
  constructor(tag = "div") {
    this.tagName = tag; this.children = []; this.dataset = {}; this.style = {};
    this.listeners = {}; this.files = []; this.value = "";
    this.classList = { add() {}, remove() {}, toggle() {} };
  }
  append(...children) { this.children.push(...children); }
  before(...children) { this.beforeElements = children; }
  replaceChildren(...children) { this.children = children; }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  setAttribute(name, value) { this[name] = value; }
  removeAttribute(name) { delete this[name]; }
  pause() { this.paused = true; }
  load() {}
  reset() {}
  showModal() { this.open = true; }
  close() { this.open = false; this.listeners.close?.(); }
  remove() { this.removed = true; }
  set innerHTML(_) { throw new Error("HTML injection is forbidden"); }
}
function harness(fetch = async () => ({ status: 200, ok: true, json: async () => ({}) })) {
  const elements = new Map();
  const byId = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const body = new Element("body");
  const mounts = [];
  const updates = [];
  let destroyed = 0;
  const context = vm.createContext({
    document: { getElementById: byId, body, createElement: (tag) => new Element(tag),
      createTextNode: (textContent) => ({ textContent }), querySelectorAll: () => [],
      querySelector: () => new Element() },
    fetch, Headers, console, Intl, Map, Set, crypto: webcrypto, clearTimeout() {},
    NextMeetingAnalysis: { mount(parent, options) {
      mounts.push({ parent, options });
      return { update(value) { updates.push(value); }, destroy() { destroyed++; } };
    } },
  });
  const source = fs.readFileSync(path.join(__dirname,
    "../../src/local_voice_transcriber/static/app.js"), "utf8");
  const wiring = source.indexOf('  byId("login-form").addEventListener');
  assert.ok(wiring > 0);
  vm.runInContext(source.slice(0, wiring) + `
    globalThis.app = { state, synchronizeAnalysisPanel, applyEditorRevision,
      showAnalysisEvidence, clearEditor, clearSession };
  })();`, context);
  return { ...context.app, mounts, updates, body, byId, destroyed: () => destroyed };
}
function editor() {
  return { jobId: "job-1", revision: { revision: { id: "revision-3", number: 3 },
    groups: [], segments: [] }, decisions: new Map(), timingBySegment: new Map(),
    segmentDrafts: new Map([["segment-x", "Несохранённая правка"]]), mode: "edit" };
}

test("application mounts saved revision, updates it and destroys panel on preview/clear/logout", () => {
  const app = harness();
  const current = editor();
  app.state.editor = current;
  app.synchronizeAnalysisPanel(current);
  assert.equal(app.mounts.length, 1);
  assert.equal(app.mounts[0].options.revisionId, "revision-3");
  assert.equal(app.mounts[0].options.revisionNumber, 3);
  app.synchronizeAnalysisPanel(current);
  assert.equal(app.mounts.length, 1, "unchanged revision must not remount");
  app.applyEditorRevision(current, { revision: { id: "revision-4", number: 4 }, groups: [], segments: [] });
  assert.equal(app.updates.length, 1);
  assert.equal(app.updates[0].revisionId, "revision-4");
  current.revision.preview = true;
  app.synchronizeAnalysisPanel(current);
  assert.equal(app.destroyed(), 1);
  current.revision.preview = false;
  app.synchronizeAnalysisPanel(current);
  app.clearEditor();
  assert.equal(app.destroyed(), 2);
  assert.equal(app.state.editor, null);
  const another = editor();
  app.state.editor = another;
  app.synchronizeAnalysisPanel(another);
  app.clearSession();
  assert.equal(app.destroyed(), 3);
  assert.equal(app.state.editor, null);
});

test("panel bridge sends real JSON Content-Type, CSRF and same-origin session", async () => {
  const calls = [];
  const app = harness(async (url, options) => {
    calls.push({ url, options });
    return { status: 202, ok: true, json: async () => ({ analysis: { id: "analysis-1" } }) };
  });
  const current = editor();
  app.state.csrf = "csrf-value";
  app.state.editor = current;
  app.synchronizeAnalysisPanel(current);
  const request = app.mounts[0].options.request;
  await request("/jobs/job-1/analyses", { method: "POST", body: JSON.stringify({ revision_id: "revision-3" }) });
  assert.equal(calls[0].url, "/api/v1/jobs/job-1/analyses");
  assert.equal(calls[0].options.headers.get("Content-Type"), "application/json");
  assert.equal(calls[0].options.headers.get("X-CSRF-Token"), "csrf-value");
  assert.equal(calls[0].options.credentials, "same-origin");
});

test("historical evidence opens escaped separate dialog without replacing unsaved draft", async () => {
  const calls = [];
  const app = harness(async (url) => {
    calls.push(url);
    return { status: 200, ok: true, json: async () => ({
      revision: { id: "revision-1", number: 1, job_run_id: "asr-1" },
      segments: [{ source_segment_id: "segment-x", text: "<script>bad()</script>" }],
    }) };
  });
  const current = editor();
  app.state.editor = current;
  const revision = current.revision;
  await app.showAnalysisEvidence(current, { revisionId: "revision-1", segmentId: "segment-x", startMs: 1200 });
  assert.equal(current.revision, revision);
  assert.equal(current.mode, "edit");
  assert.equal(current.segmentDrafts.get("segment-x"), "Несохранённая правка");
  assert.equal(calls[0], "/api/v1/jobs/job-1/transcript/revisions/revision-1");
  const dialog = app.body.children[0];
  assert.equal(dialog.open, true);
  assert.equal(dialog.children.find((e) => e.tagName === "blockquote").textContent, "<script>bad()</script>");
  const audio = dialog.children.find((e) => e.tagName === "audio");
  assert.equal(audio.src, "/api/v1/jobs/job-1/audio?run_id=asr-1");
  audio.listeners.loadedmetadata();
  assert.equal(audio.currentTime, 1.2);
  dialog.close();
  assert.equal(audio.paused, true);
  assert.equal(dialog.removed, true);
});

test("logout removes historical quotation dialogs and stops their audio", async () => {
  const app = harness(async () => ({ status: 200, ok: true, json: async () => ({
    revision: { id: "revision-1", number: 1, job_run_id: "asr-1" },
    segments: [{ source_segment_id: "segment-x", text: "Приватная цитата" }],
  }) }));
  const current = editor();
  app.state.editor = current;
  await app.showAnalysisEvidence(current, {
    revisionId: "revision-1", segmentId: "segment-x", startMs: null,
  });
  const dialog = app.body.children[0];
  const audio = dialog.children.find((e) => e.tagName === "audio");
  assert.equal(current.analysisDialogs.size, 1);
  app.clearSession();
  assert.equal(app.state.editor, null);
  assert.equal(dialog.open, false);
  assert.equal(dialog.removed, true);
  assert.equal(audio.paused, true);
  assert.equal(current.analysisDialogs.size, 0);
});
