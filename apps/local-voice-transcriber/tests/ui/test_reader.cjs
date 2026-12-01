// Exercise the actual UI functions in Node's VM with a small DOM and HTTP fixture.
// No application code is duplicated and no test hooks are shipped to browsers.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { webcrypto } = require("node:crypto");

class Element {
  constructor(tag = "div") {
    this.tagName = tag;
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.classList = { add() {}, remove() {}, toggle() {} };
    this.listeners = {};
    this.attributes = {};
    this.open = false;
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  showModal() { this.open = true; }
  close() { this.open = false; }
}

function harness(fetch = () => { throw Error("Unexpected HTTP call"); }) {
  let selection = { isCollapsed: true };
  const elements = new Map();
  const byId = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const document = {
    getElementById: byId,
    createElement: (tag) => new Element(tag),
    createTextNode: (textContent) => ({ textContent }),
    querySelectorAll: () => [],
    getSelection: () => selection,
  };
  const source = fs.readFileSync(path.join(__dirname, "../../src/local_voice_transcriber/static/app.js"), "utf8");
  // Run definitions, but omit page event wiring and the initial authentication request.
  const wiring = source.indexOf('  byId("login-form").addEventListener');
  assert.ok(wiring > 0, "page event wiring entry must exist");
  const Option = function (label, value) { const option = new Element("option"); option.textContent = label; option.value = value; return option; };
  const context = vm.createContext({ document, fetch, Headers, console, Intl, Map, Set, Option,
    crypto: webcrypto, clearTimeout() {}, setTimeout: () => 1 });
  vm.runInContext(source.slice(0, wiring) + `
    globalThis.app = { state, renderTranscript, renderSubtitle, refreshEditor, enterTranscriptEditor,
      saveEditor, downloadTranscriptText, setDraftMode, loadProcessingProfiles,
      fillProcessingProfiles, enqueueRun, renderProcessing, renderJobDiagnostics,
      openSegmentSpeaker, updateSegmentSpeakerSelection, updateSegmentSpeakerSave,
      saveSegmentSpeaker, renderSpeakerTimeline, renderSpeakerPanel, groupNumber,
      groupSegments, effectiveGroupId, applyRevisionTimings, renderJobs, submitReprocess,
      updateReprocessAction };
  })();`, context);
  return { ...context.app, byId, setSelection: (value) => { selection = value; } };
}

function editor(segments, timings) {
  return {
    jobId: "job", job: { status: "processing" },
    revision: { revision: { number: 1 }, groups: [], segments },
    timingBySegment: new Map(timings.map((item) => [item.id, item])),
    groupById: new Map(), segmentDrafts: new Map(), speakerDrafts: new Map(),
    turnBoundaryDrafts: new Map(),
    identityDrafts: new Map(), decisions: new Map(), suggestions: [],
    mode: "read", draftMode: "clean", loading: false, saving: false,
  };
}

const segment = (id, group = "a", requires_review = false) => ({
  source_segment_id: id, text: "Текст " + id, primary_group_id: group,
  speaker_group_ids: group ? [group] : [], requires_review,
});

test("ready recording has a visible repeat action which enqueues the chosen ASR profile", async () => {
  const job = { id: "job", source_name: "Первая встреча", status: "ready" };
  const profile = { id: "whisperx", label: "WhisperX", ready: true, default: true };
  const requests = [];
  const app = harness(async (url, options) => {
    let data;
    if (url.endsWith("/runs")) {
      requests.push(JSON.parse(options.body));
      data = {};
    } else if (url.endsWith("/processing-profiles")) {
      data = { items: [profile], default_profile_id: profile.id };
    } else if (url.includes("/jobs?")) {
      data = { items: [{ ...job, status: "queued" }] };
    } else throw new Error("Unexpected request: " + url);
    return { status: 200, ok: true, json: async () => data };
  });
  app.state.user = { id: "u1" };
  app.state.jobs = [job];
  app.state.processingProfiles = [profile];
  app.state.editor = { ...editor([], []), job };
  app.updateReprocessAction();
  assert.equal(app.byId("editor-reprocess-button").hidden, false);
  app.renderJobs([job]);
  const action = app.byId("jobs-list").children[0].children[2].children[0];
  assert.equal(action.tagName, "button");
  assert.equal(action.textContent, "Повторно обработать");
  action.listeners.click();
  assert.equal(app.byId("reprocess-dialog").open, true);
  assert.equal(app.byId("reprocess-profile").value, "whisperx");
  await app.submitReprocess({ preventDefault() {} });
  assert.deepEqual(requests, [{ profile_id: "whisperx" }]);
  assert.equal(app.byId("reprocess-dialog").open, false);
  assert.equal(app.byId("editor-reprocess-button").hidden, true);
});

test("reader groups adjacent known speakers; editor keeps original rows and timestamps", () => {
  const app = harness();
  const segments = [segment("1"), segment("2"), segment("3", null), segment("4", null), segment("5", "a", true)];
  const timings = segments.map((item, index) => ({ id: item.source_segment_id, start_ms: index * 1000, end_ms: index * 1000 + 900 }));
  const current = editor(segments, timings);
  app.state.editor = current;
  const original = JSON.stringify(current.revision);
  app.renderTranscript();
  const rows = app.byId("transcript-list").children;
  assert.equal(rows.length, 4, "known adjacent speaker merges, unknown speakers stay separate");
  assert.equal(rows[0].children[0].textContent, "00:00–00:01");
  current.mode = "edit";
  app.renderTranscript();
  assert.equal(app.byId("transcript-list").children.length, 5);
  assert.equal(JSON.stringify(current.revision), original, "reader must not mutate source snapshot");
  assert.equal(current.timingBySegment.get("2").start_ms, 1000);
});

test("canonical turn stays whole in the editor and subtitles stop in a speech gap", () => {
  const app = harness();
  const first = { ...segment("one"), speech_spans: [[100, 400], [800, 1100]] };
  const second = { ...segment("two"), speech_spans: [[1200, 1700]] };
  const cleared = { ...segment("cleared"), text: "", speech_spans: [[1700, 1900]] };
  const current = editor([first, second, cleared], [
    { id: "one", start_ms: 100, end_ms: 1100 },
    { id: "two", start_ms: 1200, end_ms: 1700 },
    { id: "cleared", start_ms: 1700, end_ms: 1900 },
  ]);
  current.revision.turns = [{
    source_segment_ids: ["one", "two"], speaker_group_id: "a", label: "Спикер 1",
    start_ms: 100, end_ms: 1700, requires_review: false,
  }];
  app.state.editor = current;
  app.renderTranscript();
  assert.equal(app.byId("transcript-list").children.length, 1);
  app.renderSubtitle(300);
  assert.equal(app.byId("subtitle-line").textContent, "Текст one");
  app.renderSubtitle(500);
  assert.equal(app.byId("subtitle-line").textContent, "");
  current.mode = "edit";
  app.renderTranscript();
  const [turn, details] = app.byId("transcript-list").children;
  assert.equal(turn.tagName, "article");
  const paragraph = turn.children[1].children.find((child) => child.className === "transcript-text");
  assert.deepEqual(paragraph.children.filter((child) => child.tagName === "textarea")
    .map((child) => child.dataset.segmentId), ["one", "two"]);
  const split = paragraph.children.find((child) => child.textContent === "Разделить здесь");
  split.listeners.click();
  assert.equal(current.turnBoundaryDrafts.get("two"), "split");
  assert.equal(details.tagName, "details");
  const recovered = details.children.find((child) => child.tagName === "textarea");
  recovered.value = "Возвращённый текст";
  recovered.listeners.input();
  assert.equal(current.segmentDrafts.get("cleared"), "Возвращённый текст");
});

test("ASR preview is read-only and replaced by a final revision after diarization", async () => {
  let published = false;
  const calls = [];
  const app = harness(async (url, options) => {
    calls.push({ url, method: options.method || "GET" });
    let status = 200;
    let body;
    if (url.endsWith("/source")) body = { status: "processing", run_id: "run", segments: [{ id: "1", start_ms: 0, end_ms: 900, text: "Вопрос?" }] };
    else if (url.endsWith("/view-preference")) body = { preference: "raw", selected_view: "raw" };
    else if (url.includes("/transcript?")) {
      status = published ? 200 : 404;
      body = published ? { revision: { number: 1, job_run_id: "run" }, groups: [], segments: [segment("1")], view: { resolved: "raw" } } : { code: "not_found", message: "Not published" };
    } else if (url.includes("/vocabulary/suggestions")) body = { items: [] };
    else throw Error("Unexpected request: " + url);
    return { status, ok: status === 200, json: async () => body };
  });
  const current = editor([], []);
  current.revision = null;
  app.state.editor = current;
  await app.refreshEditor(current);
  assert.equal(current.revision.preview, true);
  assert.equal(current.revision.segments[0].text, "Вопрос?");
  assert.equal(app.byId("edit-transcript-button").disabled, true);
  assert.equal(app.byId("download-text-button").hidden, true);
  assert.equal(app.byId("draft-mode-switch").hidden, true);
  assert.match(app.byId("editor-help").textContent, /Текст уже доступен/);
  await app.enterTranscriptEditor();
  await app.setDraftMode("clean");
  await app.saveEditor();
  await app.downloadTranscriptText();
  assert.equal(current.mode, "read");
  assert.ok(calls.every((call) => call.method === "GET"), "preview actions cannot create revisions");
  published = true;
  await app.refreshEditor(current);
  assert.equal(current.revision.preview, undefined);
  assert.equal(current.revision.revision.number, 1);
  assert.equal(app.byId("edit-transcript-button").disabled, false);
  assert.equal(app.byId("draft-mode-switch").hidden, false);
});

test("a published revision uses its own run timings when the current run changed", async () => {
  const calls = [];
  const app = harness(async (url) => {
    calls.push(url);
    let body;
    if (url.endsWith("/source")) body = { run_id: "new-run", status: "processing", segments: [{ id: "new", start_ms: 0, end_ms: 1000, text: "Новый запуск" }] };
    else if (url.endsWith("/source?run_id=old-run")) body = { run_id: "old-run", status: "ready", segments: [{ id: "old", start_ms: 1234, end_ms: 2000, text: "Ручная ревизия" }] };
    else if (url.endsWith("/view-preference")) body = { preference: "clean", selected_view: "clean" };
    else if (url.includes("/transcript?")) body = { revision: { number: 3, job_run_id: "old-run" }, groups: [], segments: [segment("old")], view: { resolved: "clean" } };
    else if (url.includes("/vocabulary/suggestions")) body = { items: [] };
    else throw Error("Unexpected request: " + url);
    return { status: 200, ok: true, json: async () => body };
  });
  const current = editor([], []);
  app.state.editor = current;
  await app.refreshEditor(current);
  assert.equal(current.revision.revision.number, 3);
  assert.ok(calls.some((url) => url.endsWith("/source?run_id=old-run")));
  assert.equal(current.timingBySegment.get("old").start_ms, 1234);
  assert.equal(current.timingBySegment.has("new"), false);
});

test("profile controls show only server-ready choices and enqueue an allowed profile", async () => {
  const calls = [];
  const app = harness(async (url, options) => {
    calls.push({ url, options });
    const body = url.endsWith("/processing-profiles") ? {
      default_profile_id: "gigaam",
      items: [
        { id: "gigaam", label: "GigaAM", ready: true, default: true },
        { id: "whisperx-turbo", label: "WhisperX Turbo", ready: true },
        { id: "unavailable", label: "Missing model", ready: false },
        { id: "https://arbitrary.example/model", label: "Not an identifier", ready: true },
      ],
    } : {};
    return { status: 200, ok: true, json: async () => body };
  });
  await app.loadProcessingProfiles();
  const upload = app.byId("upload-processing-profile");
  assert.deepEqual(upload.children.map((option) => option.value), ["gigaam", "whisperx-turbo"]);
  assert.equal(upload.value, "gigaam", "configured server default is preserved");
  const retry = new Element("select");
  app.fillProcessingProfiles(retry, "whisperx-turbo");
  assert.equal(retry.value, "whisperx-turbo", "retry can choose a different ready profile");
  await app.enqueueRun({ id: "job" }, retry.value);
  assert.equal(calls.at(-1).url, "/api/v1/jobs/job/runs");
  assert.equal(JSON.parse(calls.at(-1).options.body).profile_id, "whisperx-turbo");
  assert.equal(calls.at(-1).options.headers.get("Content-Type"), "application/json");
  const count = calls.length;
  await assert.rejects(app.enqueueRun({ id: "job" }, "unavailable"), /профиль больше недоступен/);
  await assert.rejects(app.enqueueRun({ id: "job" }, "https://arbitrary.example/model"), /профиль больше недоступен/);
  assert.equal(calls.length, count, "unavailable or arbitrary identifiers never leave the UI");
  await app.enqueueRun({ id: "job" });
  assert.equal(calls.at(-1).options.body, undefined, "missing selection preserves legacy server default");
});

function renderedText(element) {
  return [element.textContent || "", ...(element.children || []).map(renderedText)].join(" ");
}

test("admin inventories include optional profile VAD, runtime versions and hashes", () => {
  const app = harness();
  app.renderProcessing({
    active_profile: "gigaam", default_profile_id: "gigaam", ready: true,
    packages: { "onnx-asr": "0.12.0" }, runtime: { effective_device: "cpu" },
    profiles: [{ id: "gigaam", label: "GigaAM", ready: true }, { id: "whisperx-turbo", label: "WhisperX Turbo", ready: true }],
    profile_inventories: { "whisperx-turbo": {
      runtime: { effective_device: "cuda", batch_size: 4, threads: 6 },
      vad: { model: "pyannote", parameters: { chunk_size: 30, vad_onset: 0.5 } },
      packages: { whisperx: "3.8.4" },
      packs: [{ role: "asr", pack_id: "turbo-pinned", verified_at_startup: true, files: [{ name: "model.bin", sha256: "abc123" }] }],
    } },
  });
  const output = renderedText(app.byId("admin-models"));
  for (const expected of ["WhisperX Turbo", "cuda", "pyannote", "chunk_size", "whisperx: 3.8.4", "turbo-pinned", "SHA-256 abc123"]) {
    assert.ok(output.includes(expected), expected);
  }
});

test("run diagnostics display saved numeric settings without rendering arbitrary configuration", () => {
  const app = harness();
  const panel = app.renderJobDiagnostics({ diagnostics: {
    profile_id: "whisperx-turbo", diarization_engine: "nemotron-3",
    diarization_pack_id: "nemotron-pinned", diarization_device: "cpu",
    diarization_preset: "v3-offline", processing_config: {
      batch_size: 4, threads: 6, chunk_size: 30, vad_onset: 0.5, vad_offset: 0.363,
      path: "private/path", malicious: "<script>",
    },
  } }, null);
  const output = renderedText(panel);
  for (const expected of ["Размер пакета ASR", "Потоки ASR", "VAD onset", "0.5", "0.363"]) assert.ok(output.includes(expected), expected);
  for (const expected of ["nemotron-3", "nemotron-pinned", "cpu", "v3-offline"]) assert.ok(output.includes(expected), expected);
  assert.equal(output.includes("private/path"), false);
  assert.equal(output.includes("<script>"), false);
});

function speakerEditor() {
  const current = editor([
    segment("1", "a"), { ...segment("2", null), speaker_group_ids: ["a"] }, segment("3", "b"),
  ], [
    { id: "1", start_ms: 1000, end_ms: 1900 }, { id: "2", start_ms: 2000, end_ms: 2900 },
    { id: "3", start_ms: 3000, end_ms: 3900 },
  ]);
  current.revision.revision.number = 7;
  current.revision.groups = [
    { speaker_group_id: "a", label: "Марина" },
    { speaker_group_id: "b", label: "Олег", merged_into_group_id: "a" },
    { speaker_group_id: "c", label: "Денис" },
  ];
  current.groupById = new Map(current.revision.groups.map((group) => [group.speaker_group_id, group]));
  return current;
}

test("unknown primary assignments do not fall back to evidence and original group numbers stay stable", () => {
  const app = harness();
  const current = speakerEditor();
  app.state.editor = current;
  assert.equal(app.effectiveGroupId(current, current.revision.segments[1]), null);
  assert.equal(app.groupSegments(current, "a").length, 2);
  assert.equal(app.groupSegments(current, null).length, 1);
  assert.equal(app.groupNumber(current, "c"), 3, "merging original group 2 must not renumber group 3");
  app.renderSpeakerPanel();
  const panel = renderedText(app.byId("speaker-panel"));
  assert.match(panel, /1 реплик без назначения/);
  assert.match(panel, /Спикер 3 · Денис/);
  assert.match(panel, /Пока нет назначенных реплик/);
});

test("merged reader blocks require an explicit single segment and allow a zero-turn local speaker", async () => {
  const calls = [];
  let current;
  const app = harness(async (url, options) => {
    calls.push({ url, options });
    const payload = JSON.parse(options.body);
    assert.equal(payload.expected_revision_number, 7);
    assert.equal(payload.speaker_group_id, "c");
    const result = {
      ...current.revision, revision: { number: 8 },
      segments: current.revision.segments.map((item) => item.source_segment_id === "3"
        ? { ...item, primary_group_id: "c", speaker_group_ids: ["c"] } : item),
    };
    return { status: 200, ok: true, json: async () => result };
  });
  current = speakerEditor();
  current.revision.segments = current.revision.segments.filter((item) => item.source_segment_id !== "2");
  app.state.editor = current;
  app.renderTranscript();
  assert.equal(app.byId("transcript-list").children.length, 1);
  await app.byId("transcript-list").children[0].children[1].children[0].listeners.click();
  assert.equal(app.byId("segment-speaker-dialog").open, true);
  assert.equal(app.byId("segment-speaker-source").value, "", "merged block never silently selects all or first");
  assert.equal(app.byId("save-segment-speaker").disabled, true);
  const targets = app.byId("segment-speaker-target").children;
  assert.ok(targets.some((option) => option.value === "c" && option.textContent.includes("реплик: 0")));
  assert.ok(targets.some((option) => option.value === ""));
  assert.ok(!targets.some((option) => option.value === "b"), "merged groups cannot be assignment targets");
  app.byId("segment-speaker-source").value = "3";
  app.updateSegmentSpeakerSelection();
  app.byId("segment-speaker-target").value = "c";
  app.updateSegmentSpeakerSave();
  await app.saveSegmentSpeaker();
  assert.equal(calls.length, 1);
  assert.ok(calls[0].url.endsWith("/segments/3/speaker"));
  assert.equal(current.revision.segments[0].primary_group_id, "a");
  assert.equal(current.revision.segments[1].primary_group_id, "c");
  assert.equal(current.revision.revision.number, 8);
  assert.equal(app.byId("segment-speaker-dialog").open, false);
});

test("timeline speaker label opens exact unknown segment; conflict preserves the choice", async () => {
  const app = harness(async () => ({ status: 409, ok: false, json: async () => ({ message: "Новая ревизия", code: "revision_conflict" }) }));
  const current = speakerEditor();
  app.state.editor = current;
  current.timelineGroupId = "__unassigned__";
  app.renderSpeakerTimeline();
  const rows = app.byId("speaker-timeline-list").children;
  assert.equal(rows.length, 1);
  const chooseSpeaker = rows[0].children[1].children[0];
  await chooseSpeaker.listeners.click();
  assert.equal(app.byId("segment-speaker-source").value, "2");
  app.byId("segment-speaker-target").value = "c";
  app.updateSegmentSpeakerSave();
  await app.saveSegmentSpeaker();
  assert.equal(current.revision.revision.number, 7);
  assert.equal(app.byId("segment-speaker-dialog").open, true);
  assert.equal(app.byId("segment-speaker-target").value, "c");
  assert.equal(app.byId("segment-speaker-reload").hidden, false);
  assert.equal(app.byId("segment-speaker-error").textContent, "Новая ревизия");
});

test("choosing unknown sends null for one source segment and leaves its neighbors untouched", async () => {
  const calls = [];
  let current;
  const app = harness(async (url, options) => {
    calls.push({ url, payload: JSON.parse(options.body) });
    return { status: 200, ok: true, json: async () => ({
      ...current.revision, revision: { number: 8 },
      segments: current.revision.segments.map((item) => item.source_segment_id === "1"
        ? { ...item, primary_group_id: null, speaker_group_ids: [] } : item),
    }) };
  });
  current = speakerEditor();
  app.state.editor = current;
  await app.openSegmentSpeaker(["1"]);
  app.byId("segment-speaker-target").value = "";
  app.updateSegmentSpeakerSave();
  await app.saveSegmentSpeaker();
  assert.equal(calls.length, 1);
  assert.ok(calls[0].url.endsWith("/segments/1/speaker"));
  assert.equal(calls[0].payload.speaker_group_id, null);
  assert.equal(calls[0].payload.expected_revision_number, 7);
  assert.equal(current.revision.segments[0].primary_group_id, null);
  assert.equal(current.revision.segments[2].primary_group_id, "b");
});

test("clicking or using Enter/Space on exact merged text opens that segment and preserves text selection", async () => {
  const app = harness();
  const current = speakerEditor();
  current.revision.segments = current.revision.segments.filter((item) => item.source_segment_id !== "2");
  app.state.editor = current;
  app.renderTranscript();
  const body = app.byId("transcript-list").children[0].children[1];
  const paragraph = body.children[1];
  const first = paragraph.children[0];
  const second = paragraph.children[2];
  assert.equal(second.attributes.role, "button");
  assert.equal(second.tabIndex, 0);
  assert.match(second.attributes["aria-label"], /00:03/);
  await second.listeners.click();
  assert.equal(app.byId("segment-speaker-source").value, "3", "text click targets its own source, not first merged source");
  app.byId("segment-speaker-dialog").close();
  app.setSelection({ isCollapsed: false });
  await first.listeners.click();
  assert.equal(app.byId("segment-speaker-dialog").open, false, "copy selection must not open the modal");
  app.setSelection({ isCollapsed: true });
  let prevented = 0;
  await first.listeners.keydown({ key: "Enter", preventDefault: () => { prevented += 1; } });
  assert.equal(app.byId("segment-speaker-source").value, "1");
  app.byId("segment-speaker-dialog").close();
  await second.listeners.keydown({ key: " ", preventDefault: () => { prevented += 1; } });
  assert.equal(app.byId("segment-speaker-source").value, "3");
  assert.equal(prevented, 2);
});

test("derived timing projection overrides raw time, leaves unknown untimed and retains legacy fallback", () => {
  const app = harness();
  const current = editor([], []);
  const projection = { segments: [
    { source_segment_id: "4:u:0", raw_asr_segment_id: "4", start_ms: 1200, end_ms: 1800, timing_source: "word_alignment" },
    { source_segment_id: "4:u:1", raw_asr_segment_id: "4", start_ms: null, end_ms: null, timing_source: "unavailable" },
    { source_segment_id: "legacy", raw_asr_segment_id: null, start_ms: null, end_ms: null },
  ] };
  app.applyRevisionTimings(current, projection, [
    { id: "4:u:0", start_ms: 0, end_ms: 10000 },
    { id: "4:u:1", start_ms: 0, end_ms: 10000 },
    { id: "legacy", start_ms: 2000, end_ms: 4000 },
  ]);
  assert.equal(current.timingBySegment.get("4:u:0").start_ms, 1200);
  assert.equal(current.timingBySegment.get("4:u:0").timing_source, "word_alignment");
  assert.equal(current.timingBySegment.has("4:u:1"), false, "unaligned words must not borrow paragraph time");
  assert.equal(current.timingBySegment.get("legacy").start_ms, 2000);
});
