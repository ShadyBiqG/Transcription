from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
import threading
from dataclasses import replace

import pytest

from local_voice_transcriber.analysis.chunking import (
    assert_material_coverage,
    messages_for,
    plan_chunks,
    referenced_segments,
)
from local_voice_transcriber.analysis.local_api import LocalAnalysisClient, validate_endpoint
from local_voice_transcriber.analysis.models import (
    AnalysisConflictError,
    AnalysisDisabledError,
    AnalysisInterrupted,
    AnalysisSettings,
    AnalysisTransientError,
    AnalysisUnavailableError,
    AnalysisValidationError,
    canonical_json,
    digest,
)
from local_voice_transcriber.analysis.publisher import AnalysisPublisher
from local_voice_transcriber.analysis.repository import AnalysisRepository, now
from local_voice_transcriber.analysis.runtime import ManagedLlamaRuntime
from local_voice_transcriber.analysis.service import AnalysisService
from local_voice_transcriber.analysis.validation import parse_result, validate_result
from local_voice_transcriber.analysis.worker import AnalysisWorker
from local_voice_transcriber.database import Database
from local_voice_transcriber.editor import EditorRepository, GroupSnapshot, SourceSegmentSnapshot
from local_voice_transcriber.jobs.repository import JobRepository
from local_voice_transcriber.resources import ResourceArbiter


@pytest.fixture
def domain(tmp_path):
    database_path = tmp_path / "test.sqlite3"
    database = Database(database_path)
    database.initialize()
    owner = database.create_user(login="owner", password_hash="unused")["id"]
    jobs = JobRepository(database_path)
    jobs.migrate()
    jobs.create_job(job_id="job-a", owner_id=owner, source_name="test.webm", source_path="unused")
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "INSERT INTO next_job_runs(id,job_id,request_id,asr_pack_id,status,"
            "max_attempts,created_at) "
            "VALUES('asr-a','job-a','request-a','fake','ready',2,?)",
            (now(),),
        )
        connection.execute("UPDATE next_jobs SET status='ready',current_run_id='asr-a'")
    editor = EditorRepository(database_path)
    editor.migrate()
    revision = editor.create_baseline(
        owner_id=owner,
        job_id="job-a",
        job_run_id="asr-a",
        groups=[GroupSnapshot("g1", "Алексей"), GroupSnapshot("g2", "Ирина")],
        source_segments=[
            SourceSegmentSnapshot(
                "s1",
                0,
                "Я подготовлю инструкцию до четверга.",
                "g1",
                ("g1",),
                start_ms=0,
                end_ms=1000,
            ),
            SourceSegmentSnapshot(
                "s2",
                1,
                "Решили перенести выпуск на понедельник.",
                "g2",
                ("g2",),
                start_ms=1000,
                end_ms=2000,
            ),
            SourceSegmentSnapshot(
                "s3",
                2,
                "Проверить копию. Ответственный и срок не указаны.",
                "g2",
                ("g2",),
                start_ms=2000,
                end_ms=3000,
            ),
        ],
    )
    executable, model = tmp_path / "fake-server.exe", tmp_path / "fake.gguf"
    executable.write_bytes(b"FAKE - MUST NEVER EXECUTE")
    model.write_bytes(b"FAKE - MUST NEVER LOAD")
    settings = AnalysisSettings(
        enabled=True,
        resource_policy_acknowledged=True,
        runtime_executable=executable,
        model_path=model,
        artifact_root=tmp_path / "analysis",
        retry_backoff_seconds=0,
    )
    repository = AnalysisRepository(database_path)
    repository.migrate()
    arbiter = ResourceArbiter(database_path)
    arbiter.migrate()
    service = AnalysisService(repository, editor, settings)
    return {
        "path": database_path,
        "owner": owner,
        "revision": revision,
        "editor": editor,
        "settings": settings,
        "repository": repository,
        "arbiter": arbiter,
        "service": service,
    }


def create(domain, key="request-1"):
    return domain["service"].create_run(
        owner_id=domain["owner"],
        job_id="job-a",
        revision_id=domain["revision"].info.id,
        idempotency_key=key,
    )


def snapshot(domain):
    row = domain["repository"].get(
        owner_id=domain["owner"], job_id="job-a", analysis_id=create(domain)["id"]
    )
    return json.loads(row["snapshot_json"])


def empty_result():
    return {
        "summary": {"text": "", "evidence": []},
        "topics": [],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
        "key_moments": [],
        "warnings": [],
    }


def result_for(segments):
    result = empty_result()
    for segment in segments:
        evidence = [{"source_segment_id": segment["source_segment_id"], "quote": segment["text"]}]
        if segment["source_segment_id"] == "s1":
            result["action_items"].append(
                {
                    "description": "Подготовить инструкцию",
                    "assignee_group_id": "g1",
                    "assignee_text": "Я",
                    "due_text": "до четверга",
                    "due_date": None,
                    "status": "active",
                    "supersedes": [],
                    "evidence": evidence,
                }
            )
        elif segment["source_segment_id"] == "s2":
            result["decisions"].append(
                {
                    "text": "Перенести выпуск",
                    "status": "active",
                    "supersedes": [],
                    "evidence": evidence,
                }
            )
        else:
            result["open_questions"].append({"text": segment["text"], "evidence": evidence})
    return result


class FakeRuntime:
    instances = []

    def __init__(self, settings, arbiter, owner_id):
        self.endpoint = settings.endpoint
        self.arbiter, self.owner_id = arbiter, owner_id
        self.stopped, self.started = False, False
        self.instances.append(self)

    def start(self, cancellation_requested):
        if cancellation_requested():
            raise AnalysisInterrupted()
        self.started = True

    def stop(self):
        assert self.arbiter.owns(self.owner_id), "lease released before runtime stop"
        self.stopped = True


class FakeClient:
    def __init__(self, *, failure=None, callback=None, per_segment_tokens=100):
        self.failure, self.callback = failure, callback
        self.calls, self.probes = 0, 0
        self.per_segment_tokens = per_segment_tokens

    def probe_schema(self, *, max_tokens):
        self.probes += 1

    def count_tokens(self, messages):
        payload = json.loads(messages[-1]["content"].removesuffix("\n/no_think"))
        return 100 + self.per_segment_tokens * len(payload["segments"])

    def complete(self, messages, *, max_tokens):
        assert self.probes, "user text sent before synthetic capability probe"
        self.calls += 1
        if self.failure:
            raise self.failure
        payload = json.loads(messages[-1]["content"].removesuffix("\n/no_think"))
        if self.callback:
            self.callback()
        if payload["mode"] == "reconcile":
            output = empty_result()
            for document in payload["candidate_results"]:
                for category in output:
                    if category == "summary":
                        continue
                    for item in document[category]:
                        if item not in output[category]:
                            output[category].append(item)
        else:
            output = result_for(payload["segments"])
        return {
            "document": output,
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            "timings": {"prompt_per_second": 10},
        }


def worker(domain, client, *, settings=None, runtime_factory=FakeRuntime):
    return AnalysisWorker(
        domain["repository"],
        settings or domain["settings"],
        domain["arbiter"],
        runtime_factory=runtime_factory,
        client_factory=lambda *args, **kwargs: client,
    )


def test_owner_scope_idempotency_and_snapshot_immutability(domain):
    original = create(domain)
    assert create(domain)["id"] == original["id"]
    with pytest.raises(KeyError):
        domain["service"].get_run(owner_id="other", job_id="job-a", analysis_id=original["id"])
    with pytest.raises(KeyError):
        domain["service"].list_runs(owner_id="other", job_id="job-a")
    domain["editor"].create_manual_revision(
        owner_id=domain["owner"],
        job_id="job-a",
        expected_current_revision=1,
        segment_texts={"s1": "Исправленный текст"},
    )
    stored = domain["repository"].get(
        owner_id=domain["owner"], job_id="job-a", analysis_id=original["id"]
    )
    assert json.loads(stored["snapshot_json"])["segments"][0]["text"].startswith("Я подготовлю")
    assert domain["service"].get_run(
        owner_id=domain["owner"], job_id="job-a", analysis_id=original["id"]
    )["is_stale"]
    changed = AnalysisService(
        domain["repository"],
        domain["editor"],
        replace(domain["settings"], system_prompt="Другой prompt"),
    )
    with pytest.raises(AnalysisConflictError):
        changed.create_run(
            owner_id=domain["owner"],
            job_id="job-a",
            revision_id=domain["revision"].info.id,
            idempotency_key="request-1",
        )


def test_feature_off_cannot_enqueue_or_spawn(domain):
    settings = replace(domain["settings"], enabled=False)
    service = AnalysisService(domain["repository"], domain["editor"], settings)
    assert service.available_profiles() == []
    with pytest.raises(AnalysisDisabledError):
        service.create_run(
            owner_id=domain["owner"],
            job_id="job-a",
            revision_id=domain["revision"].info.id,
            idempotency_key="off",
        )
    assert not asyncio.run(worker(domain, FakeClient(), settings=settings).run_once())


@pytest.mark.parametrize("status", ["queued", "running", "waiting_resources"])
def test_another_active_run_blocks_new_key_revision_and_profile(domain, status):
    original = create(domain)
    with sqlite3.connect(domain["path"]) as connection:
        connection.execute(
            "UPDATE next_analysis_runs SET status=?,cancel_requested=1 WHERE id=?",
            (status, original["id"]),
        )
    newer = domain["editor"].create_manual_revision(
        owner_id=domain["owner"], job_id="job-a", expected_current_revision=1,
        segment_texts={"s1": "Новый текст"},
    )
    changed = AnalysisService(
        domain["repository"], domain["editor"],
        replace(domain["settings"], profile_id="other-profile"),
    )
    with pytest.raises(AnalysisConflictError, match="уже в очереди"):
        changed.create_run(
            owner_id=domain["owner"], job_id="job-a", revision_id=newer.info.id,
            idempotency_key="different-key", profile_id="other-profile",
        )
    assert create(domain)["id"] == original["id"]
    assert len(domain["service"].list_runs(owner_id=domain["owner"], job_id="job-a")) == 1


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_terminal_run_allows_explicit_new_analysis(domain, status):
    original = create(domain)
    with sqlite3.connect(domain["path"]) as connection:
        connection.execute(
            "UPDATE next_analysis_runs SET status=? WHERE id=?", (status, original["id"])
        )
    assert create(domain, "new-request")["id"] != original["id"]


def test_concurrent_different_keys_enqueue_only_one_run(domain):
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def submit(key):
        barrier.wait(timeout=5)
        try:
            results.append(create(domain, key))
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=submit, args=(f"tab-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert len(results) == 1
    assert len(errors) == 1 and isinstance(errors[0], AnalysisConflictError)
    assert len(domain["service"].list_runs(owner_id=domain["owner"], job_id="job-a")) == 1


def test_worker_completes_after_owned_runtime_stop_with_literal_evidence(domain):
    created = create(domain)
    client = FakeClient()
    assert asyncio.run(worker(domain, client).run_once())
    result = domain["service"].get_result(
        owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
    )
    assert result["review_status"] == "unreviewed"
    assert result["semantic_acceptance"] == "manual_required"
    assert result["action_items"][0]["due_text"] == "до четверга"
    assert result["action_items"][0]["evidence"][0]["start_ms"] == 0
    assert FakeRuntime.instances[-1].stopped
    assert client.calls == 1 and client.probes == 1
    assert domain["arbiter"].try_acquire("asr", "asr-after")
    assert domain["arbiter"].release("asr-after")


def test_cancellation_never_publishes_partial_result(domain):
    created = create(domain)

    def cancel():
        domain["service"].cancel_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )

    asyncio.run(worker(domain, FakeClient(callback=cancel)).run_once())
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )["status"]
        == "cancelled"
    )
    with pytest.raises(AnalysisConflictError):
        domain["service"].get_result(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )
    assert FakeRuntime.instances[-1].stopped


def test_queued_cancel_is_idempotent_and_never_claimed(domain):
    created = create(domain)
    for _ in range(2):
        assert (
            domain["service"].cancel_run(
                owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
            )["status"]
            == "cancelled"
        )
    assert not asyncio.run(worker(domain, FakeClient()).run_once())


def test_transient_retries_are_bounded_and_invalid_json_regenerates_once(domain):
    created = create(domain)
    failing = worker(domain, FakeClient(failure=AnalysisTransientError()))
    assert asyncio.run(failing.run_once())
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )["status"]
        == "queued"
    )
    assert asyncio.run(failing.run_once())
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )["status"]
        == "failed"
    )
    second = create(domain, "bad-json")
    invalid = FakeClient(failure=AnalysisValidationError())
    asyncio.run(worker(domain, invalid).run_once())
    assert invalid.calls == 2
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=second["id"]
        )["status"]
        == "failed"
    )


def test_asr_admission_preempts_analysis_and_preserves_checkpoint(domain, monkeypatch):
    created = create(domain)

    save_checkpoint = domain["repository"].save_checkpoint

    def save_then_preempt(*args, **kwargs):
        save_checkpoint(*args, **kwargs)
        if args[2].startswith("map-"):
            assert not domain["arbiter"].try_acquire("asr", "waiting-asr")

    monkeypatch.setattr(domain["repository"], "save_checkpoint", save_then_preempt)
    instance = worker(domain, FakeClient())
    asyncio.run(instance.run_once())
    row = domain["repository"].get(
        owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
    )
    assert row["status"] == "waiting_resources"
    assert row["attempt"] == 0
    client = FakeClient()
    asyncio.run(worker(domain, client).run_once())
    assert client.calls == 0  # Completed immutable map checkpoint reused.
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )["status"]
        == "completed"
    )


def test_replaced_profile_cannot_reuse_checkpoint_or_send_user_text(domain):
    created = create(domain)
    domain["settings"].model_path.write_bytes(b"replacement weights")
    client = FakeClient()
    asyncio.run(worker(domain, client).run_once())
    assert client.calls == 0
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )["status"]
        == "failed"
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost:80",
        "https://127.0.0.1:80",
        "http://example.org:80",
        "http://127.0.0.1@evil.test:80",
        "http://127.0.0.1:80/v1",
        "http://127.0.0.1:80?next=https://evil.test",
    ],
)
def test_local_api_rejects_dns_remote_redirect_base(endpoint):
    with pytest.raises(AnalysisUnavailableError):
        validate_endpoint(endpoint)


def test_loopback_client_disables_environment_proxy_and_redirects(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://evil.test:1234")
    client = LocalAnalysisClient("http://127.0.0.1:18084")
    redirect = next(
        handler for handler in client._opener.handlers if hasattr(handler, "redirect_request")
    )
    with pytest.raises(AnalysisUnavailableError):
        redirect.redirect_request(None, None, 302, "", {}, "http://evil.test")
    assert not any(getattr(handler, "proxies", {}) for handler in client._opener.handlers)


@pytest.mark.parametrize(
    "mutation",
    [
        "unknown_source",
        "invented_quote",
        "unknown_owner",
        "wrong_known_owner",
        "missing_owner_quote",
        "invented_due",
        "normalised_date",
        "corruption",
    ],
)
def test_validator_rejects_untrusted_evidence_assignments_and_dates(domain, mutation):
    source = snapshot(domain)
    result = result_for(source["segments"])
    item = result["action_items"][0]
    if mutation == "unknown_source":
        item["evidence"][0]["source_segment_id"] = "missing"
    elif mutation == "invented_quote":
        item["evidence"][0]["quote"] = "Несуществующая цитата"
    elif mutation == "unknown_owner":
        item["assignee_group_id"] = "missing"
    elif mutation == "wrong_known_owner":
        item["assignee_group_id"] = "g2"
    elif mutation == "missing_owner_quote":
        item["assignee_text"] = None
    elif mutation == "invented_due":
        item["due_text"] = "завтра"
    elif mutation == "normalised_date":
        item["due_date"] = "2026-10-30"
    else:
        item["description"] = "Повреждённ\ufffd"
    with pytest.raises(AnalysisValidationError):
        validate_result(result, source)


def test_named_non_speaker_is_literal_text_not_invented_voice_profile(domain):
    source = snapshot(domain)
    source["segments"][0]["text"] = "Пётр подготовит инструкцию к пятнице."
    result = result_for(source["segments"])
    result["action_items"][0].update(
        assignee_group_id=None, assignee_text="Пётр", due_text="к пятнице"
    )
    assert validate_result(result, source)["action_items"][0]["assignee_text"] == "Пётр"


def test_parse_rejects_markdown_thinking_and_escaped_replacement(domain):
    with pytest.raises(AnalysisValidationError):
        parse_result("```json\n{}\n```")
    with pytest.raises(AnalysisValidationError):
        parse_result("<think>reasoning</think>{}")
    result = empty_result()
    result["warnings"] = ["bad\ufffd"]
    with pytest.raises(AnalysisValidationError):
        validate_result(parse_result(json.dumps(result)), snapshot(domain))


def test_exact_token_chunking_covers_long_single_source_and_overlap(domain):
    source = snapshot(domain)
    source["segments"] = [{**source["segments"][0], "text": "абвгд " * 1000}]

    class ExactFakeTokenizer:
        def count_tokens(self, messages):
            payload = json.loads(messages[-1]["content"].removesuffix("\n/no_think"))
            return 100 + sum(len(item["text"]) for item in payload["segments"])

    settings = replace(
        domain["settings"], input_tokens=1000, output_tokens=100, context_tokens=2000
    )
    chunks = plan_chunks(source, settings, ExactFakeTokenizer())
    ranges = [item for chunk in chunks for item in chunk["coverage"]]
    assert ranges[0]["char_start"] == 0
    assert ranges[-1]["char_end"] == len(source["segments"][0]["text"])
    assert all(
        left["char_end"] == right["char_start"]
        for left, right in zip(ranges, ranges[1:], strict=False)
    )
    assert all(
        ExactFakeTokenizer().count_tokens(messages_for(source, chunk["segments"], settings))
        <= settings.input_tokens
        for chunk in chunks
    )
    quote = source["segments"][0]["text"][:8]
    candidates = empty_result()
    candidates["open_questions"] = [
        {"text": "Тема", "evidence": [{"source_segment_id": "s1", "quote": quote}]}
    ]
    assert referenced_segments(source, [candidates])[0]["text"] == quote


def test_reduce_cannot_drop_evidence_or_reactivate_cancelled_claim(domain):
    source = snapshot(domain)
    candidate = result_for(source["segments"])
    with pytest.raises(AnalysisValidationError):
        assert_material_coverage([candidate], empty_result())
    cancelled = copy.deepcopy(candidate)
    cancelled["decisions"][0]["status"] = "cancelled"
    with pytest.raises(AnalysisValidationError):
        assert_material_coverage([cancelled], candidate)


@pytest.mark.parametrize("changed_field", ["assignee_group_id", "due_text"])
def test_reduce_same_source_cannot_collapse_different_assignees_or_due_dates(domain, changed_field):
    source = snapshot(domain)
    candidate = result_for(source["segments"])
    second = copy.deepcopy(candidate["action_items"][0])
    if changed_field == "assignee_group_id":
        second["assignee_group_id"] = "g2"
    else:
        second["due_text"] = "до пятницы"
    candidate["action_items"].append(second)
    collapsed = copy.deepcopy(candidate)
    collapsed["action_items"].pop()
    with pytest.raises(AnalysisValidationError):
        assert_material_coverage([candidate], collapsed)
    # Reconciliation may mark a previously active task superseded, retaining its identity.
    superseded = copy.deepcopy(candidate)
    superseded["action_items"][0]["status"] = "superseded"
    assert_material_coverage([candidate], superseded)


def test_publisher_unique_attempts_digest_verification_and_html_escape(domain):
    source = snapshot(domain)
    created = create(domain)
    run = domain["repository"].get(
        owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
    )
    publisher = AnalysisPublisher(domain["settings"].artifact_root)
    result = validate_result(result_for(source["segments"]), source, enrich=True)
    result["summary"]["text"] = "<script>alert(1)</script>"
    winner = publisher.publish(run, source, result)
    late = publisher.publish(run, source, {**result, "warnings": ["late old writer"]})
    assert winner["publication_id"] != late["publication_id"]
    assert publisher.load_result(winner)["warnings"] == []
    rendered = publisher.read(winner, "result.html").decode()
    assert "<script>" not in rendered and "&lt;script&gt;" in rendered
    (publisher.root / winner["files"]["result.json"]["path"]).write_text("{}")
    with pytest.raises(AnalysisConflictError):
        publisher.load_result(winner)


def test_checkpoint_hash_fencing_and_periodic_expiry_recovery(domain):
    created = create(domain)
    repository, arbiter = domain["repository"], domain["arbiter"]
    run = repository.claim_next("analysis:test-expiry", arbiter, 30)
    repository.save_checkpoint(run["id"], "analysis:test-expiry", "one", "input-a", {"x": 1})
    assert repository.checkpoint(run["id"], "one", run["profile_hash"], "input-a") == {"x": 1}
    assert repository.checkpoint(run["id"], "one", "wrong-profile", "input-a") is None
    with pytest.raises(AnalysisConflictError):
        repository.save_checkpoint(run["id"], "wrong-owner", "two", "input-a", {})
    assert arbiter.release("analysis:test-expiry")
    with sqlite3.connect(domain["path"]) as connection:
        connection.execute(
            "UPDATE next_analysis_runs SET lease_expires_at='2000-01-01' WHERE id=?",
            (created["id"],),
        )
    asyncio.run(worker(domain, FakeClient()).run_once())
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )["status"]
        == "completed"
    )


def test_synthetic_capability_probe_fails_before_any_user_generation(domain):
    created = create(domain)

    class Unsupported(FakeClient):
        def probe_schema(self, *, max_tokens):
            raise AnalysisUnavailableError("unsupported schema")

    client = Unsupported()
    asyncio.run(worker(domain, client).run_once())
    assert client.calls == 0
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )["status"]
        == "failed"
    )


def test_delayed_registration_and_concurrent_stop_are_fail_closed(domain, monkeypatch):
    entered, proceed, cancelled = threading.Event(), threading.Event(), threading.Event()

    class Process:
        pid, returncode = 1234, None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0

        kill = terminate

        def wait(self, timeout):
            return self.returncode

    process = Process()

    class Registry:
        pending, registered = False, False

        def begin_runtime_launch(self, owner):
            self.pending = True

        def register_runtime(self, owner, pid):
            entered.set()
            assert proceed.wait(3)
            self.registered, self.pending = True, False

        def abort_runtime_launch(self, owner):
            self.pending = False

        def unregister_runtime(self, owner, pid):
            assert process.poll() is not None
            self.registered = False
            return True

        def release(self):
            return not self.pending and not self.registered

    registry = Registry()
    monkeypatch.setattr(
        "local_voice_transcriber.analysis.runtime.subprocess.Popen", lambda *args, **kwargs: process
    )
    runtime = ManagedLlamaRuntime(domain["settings"], registry, "analysis:delayed")
    errors = []

    def start():
        try:
            runtime.start(cancelled.is_set)
        except AnalysisInterrupted:
            errors.append("cancelled")

    starting = threading.Thread(target=start)
    starting.start()
    assert entered.wait(3)
    cancelled.set()
    stopping = threading.Thread(target=runtime.stop)
    stopping.start()
    assert not registry.release()
    proceed.set()
    starting.join(3)
    stopping.join(3)
    assert not starting.is_alive() and not stopping.is_alive()
    assert errors == ["cancelled"]
    assert process.poll() is not None and registry.release()


def test_profile_hash_includes_prompt_weights_and_schema_identity(domain):
    settings = domain["settings"]
    assert settings.profile_hash != replace(settings, system_prompt="new prompt").profile_hash
    assert digest(settings.profile()) == settings.profile_hash
    assert "snapshot_json" not in canonical_json(create(domain))


def test_multichunk_worker_covers_all_sources_and_reconciles_without_dropping(domain):
    settings = replace(domain["settings"], input_tokens=400, overlap_segments=0)
    domain["settings"] = settings
    domain["service"] = AnalysisService(domain["repository"], domain["editor"], settings)
    created = create(domain)

    class CompactReduceClient(FakeClient):
        def count_tokens(self, messages):
            payload = json.loads(messages[-1]["content"].removesuffix("\n/no_think"))
            cost = 30 if payload["mode"] == "reconcile" else 150
            return 100 + cost * len(payload["segments"])

    client = CompactReduceClient()
    asyncio.run(worker(domain, client).run_once())
    result = domain["service"].get_result(
        owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
    )
    assert result["coverage"]["total_chunks"] == result["coverage"]["completed_chunks"] == 2
    assert result["coverage"]["source_segment_ids"] == ["s1", "s2", "s3"]
    assert client.calls == 3
    assert result["decisions"][0]["evidence"][0]["source_segment_id"] == "s2"
    assert result["action_items"][0]["assignee_group_id"] == "g1"


def test_noncontracting_reduce_fails_before_any_reduction_inference(domain):
    settings = replace(domain["settings"], input_tokens=250, overlap_segments=0)
    domain["settings"] = settings
    domain["service"] = AnalysisService(domain["repository"], domain["editor"], settings)
    created = create(domain)
    client = FakeClient()
    asyncio.run(worker(domain, client).run_once())
    assert client.calls == 3  # Three map calls; no pointless single-candidate reduce loops.
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )["status"]
        == "failed"
    )


def test_runtime_unload_failure_never_releases_lease_or_completes(domain):
    created = create(domain)

    class CannotStop(FakeRuntime):
        def stop(self):
            raise AnalysisUnavailableError("unconfirmed stop")

    asyncio.run(worker(domain, FakeClient(), runtime_factory=CannotStop).run_once())
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )["status"]
        == "failed"
    )
    assert not domain["arbiter"].try_acquire("asr", "asr-must-not-overlap")


def test_exact_template_tokenizer_is_required_and_never_estimated(monkeypatch):
    client = LocalAnalysisClient("http://127.0.0.1:18084")
    calls = []

    def request(path, payload):
        calls.append((path, payload))
        return {"prompt": "ACTUAL TEMPLATE"} if path == "/apply-template" else {"tokens": [1, 2, 3]}

    monkeypatch.setattr(client, "_request", request)
    assert client.count_tokens([{"role": "user", "content": "данные"}]) == 3
    assert calls[-1][1]["content"] == "ACTUAL TEMPLATE"
    monkeypatch.setattr(client, "_request", lambda *args: {"count": 999})
    with pytest.raises(AnalysisUnavailableError):
        client.count_tokens([{"role": "user", "content": "данные"}])


def test_wall_timeout_stops_owned_runtime_before_resource_release(domain):
    settings = replace(domain["settings"], request_timeout_seconds=0.05)
    domain["settings"] = settings
    domain["service"] = AnalysisService(domain["repository"], domain["editor"], settings)
    created = create(domain)
    unblock = threading.Event()

    class HangingClient(FakeClient):
        def complete(self, messages, *, max_tokens):
            assert unblock.wait(2)
            raise AnalysisTransientError()

    class StopUnblocks(FakeRuntime):
        def stop(self):
            super().stop()
            unblock.set()

    asyncio.run(worker(domain, HangingClient(), runtime_factory=StopUnblocks).run_once())
    assert unblock.is_set()
    assert (
        domain["service"].get_run(
            owner_id=domain["owner"], job_id="job-a", analysis_id=created["id"]
        )["status"]
        == "queued"
    )
    assert domain["arbiter"].try_acquire("asr", "after-timeout")
    assert domain["arbiter"].release("after-timeout")


def test_dispatcher_recovers_initial_sqlite_failure_without_affecting_other_services(
    domain, monkeypatch
):
    recover = domain["repository"].recover_expired
    calls = []

    def transient_recovery():
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("temporary lock")
        return recover()

    monkeypatch.setattr(domain["repository"], "recover_expired", transient_recovery)
    settings = replace(domain["settings"], poll_seconds=0.01)
    instance = worker(domain, FakeClient(), settings=settings)

    async def scenario():
        instance.start()
        for _ in range(100):
            if len(calls) >= 2 and instance.state == "running":
                break
            await asyncio.sleep(0.01)
        assert instance.running and len(calls) >= 2
        assert instance.state == "running"
        await instance.stop()
        assert not instance.running

    asyncio.run(scenario())


def test_expected_model_checksum_mismatch_fails_before_spawn_and_releases_safely(
    domain, monkeypatch
):
    def forbidden_spawn(*args, **kwargs):
        raise AssertionError("Mismatched weights must never be loaded")

    monkeypatch.setattr(
        "local_voice_transcriber.analysis.runtime.subprocess.Popen", forbidden_spawn
    )
    execution = "analysis:hash-mismatch"
    assert domain["arbiter"].try_acquire("analysis", execution)
    runtime = ManagedLlamaRuntime(
        replace(domain["settings"], model_sha256="0" * 64), domain["arbiter"], execution
    )
    with pytest.raises(AnalysisUnavailableError):
        runtime.start()
    assert runtime.pid is None
    runtime.stop()
    assert domain["arbiter"].release(execution)
