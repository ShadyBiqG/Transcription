"""Analysis HTTP boundaries with real sessions/revisions and an isolated fake runtime."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from copy import deepcopy
from uuid import uuid4

import pytest
from conftest import login, register
from fastapi.testclient import TestClient

from local_voice_transcriber.analysis.models import (
    AnalysisConflictError,
    AnalysisDisabledError,
    AnalysisSettings,
    AnalysisUnavailableError,
)
from local_voice_transcriber.analysis.repository import AnalysisRepository
from local_voice_transcriber.analysis.service import AnalysisService
from local_voice_transcriber.analysis.worker import AnalysisWorker
from local_voice_transcriber.editor import GroupSnapshot, SourceSegmentSnapshot
from local_voice_transcriber.resources import ResourceArbiter
from local_voice_transcriber.routes.analysis import router


def _headers(client):
    return {"X-CSRF-Token": client.cookies.get("local_voice_transcriber_csrf") or ""}


class FakeAnalysis:
    def __init__(self, editor):
        self.editor = editor
        self.runs = {}
        self.keys = {}
        self.failure = None
        self.result = {
            "schema_version": 1,
            "summary": {
                "text": "<script>alert(1)</script>",
                "evidence": [
                    {
                        "source_segment_id": "segment-1",
                        "quote": '<img src=x onerror="bad()">',
                        "start_ms": 1000,
                        "end_ms": 2000,
                        "speaker_label": "Анна",
                    }
                ],
            },
            "topics": [],
            "decisions": [],
            "action_items": [],
            "open_questions": [],
            "key_moments": [],
            "warnings": [],
            "private_prompt": "hidden-prompt",
        }

    def available_profiles(self):
        if self.failure:
            raise self.failure
        return [{"id": "default", "label": "Локальный анализ", "path": "hidden-path"}]

    def create_run(self, *, owner_id, job_id, revision_id, profile_id, idempotency_key):
        if self.failure:
            raise self.failure
        revision = self.editor.get_revision(
            owner_id=owner_id, job_id=job_id, revision_id=revision_id
        )
        key = (owner_id, idempotency_key)
        if key in self.keys:
            run = self.runs[self.keys[key]]
            if (run["revision_id"], run["profile_id"]) != (revision_id, profile_id):
                raise AnalysisConflictError("hidden-path")
            return run
        identifier = str(uuid4())
        run = {
            "id": identifier,
            "owner_id": owner_id,
            "job_id": job_id,
            "revision_id": revision_id,
            "revision_number": revision.info.number,
            "profile_id": profile_id,
            "status": "queued",
            "stage": "queued",
            "attempt": 0,
            "completed_chunks": 0,
            "total_chunks": 1,
            "created_at": "2026-10-29T14:00:00Z",
            "cancel_requested": False,
            "private_prompt": "hidden-prompt",
            "artifact_path": "hidden-path",
        }
        self.runs[identifier] = run
        self.keys[key] = identifier
        return run

    def list_runs(self, *, owner_id, job_id):
        if self.failure:
            raise self.failure
        return [
            r for r in self.runs.values() if r["owner_id"] == owner_id and r["job_id"] == job_id
        ]

    def get_run(self, *, owner_id, job_id, analysis_id):
        run = self.runs.get(analysis_id)
        if not run or run["owner_id"] != owner_id or run["job_id"] != job_id:
            raise KeyError("hidden-path")
        if self.failure:
            raise self.failure
        return run

    def get_result(self, **kwargs):
        if self.get_run(**kwargs)["status"] != "completed":
            raise AnalysisConflictError("result is not ready hidden-path")
        return deepcopy(self.result)

    def cancel_run(self, **kwargs):
        run = self.get_run(**kwargs)
        run.update(status="cancelled", cancel_requested=True)
        return run


@pytest.fixture
def analysis_client(client: TestClient):
    if not any(getattr(r, "path", "") == "/api/v1/analysis/profiles" for r in client.app.routes):
        client.app.include_router(router)
    register(client, "analysis-owner")
    login(client, "analysis-owner")
    owner = client.get("/api/v1/auth/me").json()["user"]["id"]
    media = (
        b"\x1a\x45\xdf\xa3\x9f"
        b"\x42\x86\x81\x01\x42\xf7\x81\x01\x42\xf2\x81\x04\x42\xf3\x81\x08"
        b"\x42\x82\x84webm\x42\x87\x81\x04\x42\x85\x81\x02\x18\x53\x80\x67\xff"
    )
    response = client.post(
        "/api/v1/jobs",
        headers=_headers(client),
        files={"media": ("sample.webm", media, "video/webm")},
    )
    assert response.status_code == 201, response.text
    job_id = response.json()["job"]["id"]
    editor = client.app.state.editor_repository
    editor.create_baseline(
        owner_id=owner,
        job_id=job_id,
        job_run_id="test-asr",
        groups=(GroupSnapshot("group-1", "Анна"),),
        source_segments=(
            SourceSegmentSnapshot(
                source_segment_id="segment-1",
                ordinal=0,
                text="Договорились проверить отчёт",
                primary_group_id="group-1",
                speaker_group_ids=("group-1",),
                start_ms=1000,
                end_ms=2000,
            ),
        ),
    )
    revision_id = editor.get_current_revision(owner_id=owner, job_id=job_id).info.id
    service = FakeAnalysis(editor)
    client.app.state.analysis_service = service
    return client, service, job_id, revision_id


def _create(fixture, key="request-1", **changes):
    client, _, job_id, revision_id = fixture
    return client.post(
        f"/api/v1/jobs/{job_id}/analyses",
        headers=_headers(client),
        json={
            "revision_id": revision_id,
            "profile_id": "default",
            "idempotency_key": key,
            **changes,
        },
    )


def test_analysis_is_explicit_revision_bound_and_idempotent(analysis_client):
    client, service, job_id, revision_id = analysis_client
    first = _create(analysis_client)
    assert first.status_code == 202, first.text
    identifier = first.json()["analysis"]["id"]
    assert _create(analysis_client).json()["analysis"]["id"] == identifier
    assert _create(analysis_client, "explicit-repeat").json()["analysis"]["id"] != identifier
    assert first.json()["analysis"]["revision_id"] == revision_id
    assert first.json()["analysis"]["review_status"] == "unreviewed"
    assert "hidden-" not in first.text
    listing = client.get(f"/api/v1/jobs/{job_id}/analyses")
    assert len(listing.json()["items"]) == 2
    assert "hidden-" not in listing.text
    assert len(service.runs) == 2
    assert _create(analysis_client, "request-1", profile_id="other").status_code == 409
    assert _create(analysis_client, "missing", revision_id="missing").status_code == 404


def test_analysis_mutations_require_csrf_and_owner(analysis_client):
    client, _, job_id, revision_id = analysis_client
    path = f"/api/v1/jobs/{job_id}/analyses"
    payload = {"revision_id": revision_id, "idempotency_key": "csrf"}
    assert client.post(path, json=payload).status_code == 403
    identifier = _create(analysis_client).json()["analysis"]["id"]
    assert client.post(f"{path}/{identifier}/cancel").status_code == 403
    other = TestClient(client.app)
    register(other, "analysis-other")
    login(other, "analysis-other")
    for suffix in ("", f"/{identifier}", f"/{identifier}/result"):
        assert other.get(path + suffix).status_code == 404
    assert other.post(path, headers=_headers(other), json=payload).status_code == 404
    assert other.post(f"{path}/{identifier}/cancel", headers=_headers(other)).status_code == 404
    assert client.post(f"{path}/{identifier}/cancel", headers=_headers(client)).status_code == 200
    assert client.get(f"{path}/{identifier}").json()["analysis"]["status"] == "cancelled"


def test_analysis_disabled_and_offline_do_not_change_asr_readiness(analysis_client):
    client, service, job_id, _ = analysis_client
    readiness_before = client.get("/ready").json()
    service.failure = AnalysisDisabledError("hidden-path hidden-prompt")
    assert client.get("/api/v1/analysis/profiles").json() == {"enabled": False, "items": []}
    disabled = _create(analysis_client)
    assert disabled.status_code == 503
    assert disabled.json()["code"] == "analysis_disabled"
    for failure in (AnalysisUnavailableError("hidden-path"), RuntimeError("hidden-prompt")):
        service.failure = failure
        response = client.get(f"/api/v1/jobs/{job_id}/analyses")
        assert response.status_code == 503
        assert "hidden-" not in response.text
    assert client.get("/ready").json() == readiness_before
    client.app.state.analysis_service = None
    assert client.get("/api/v1/analysis/profiles").json()["enabled"] is False
    assert _create(analysis_client).status_code == 503


def test_analysis_result_projection_escapes_html_and_rejects_malformed(analysis_client):
    client, service, job_id, _ = analysis_client
    identifier = _create(analysis_client).json()["analysis"]["id"]
    path = f"/api/v1/jobs/{job_id}/analyses/{identifier}/result"
    assert client.get(path).status_code == 409
    service.runs[identifier]["status"] = "completed"
    service.result.update(
        coverage={
            "completed_chunks": 2,
            "total_chunks": 2,
            "source_segment_ids": ["segment-1"],
            "private_path": "hidden-path",
        },
        model_id="local-qwen",
        profile_hash="f" * 64,
    )
    service.result["decisions"] = [
        {
            "text": "Запуск отменён",
            "status": "cancelled",
            "supersedes": ["segment-1"],
            "evidence": service.result["summary"]["evidence"],
        }
    ]
    result = client.get(path)
    assert result.status_code == 200, result.text
    assert "hidden-" not in result.text
    assert result.json()["result"]["coverage"] == {
        "completed_chunks": 2,
        "total_chunks": 2,
        "source_segment_ids": ["segment-1"],
    }
    assert result.json()["result"]["model_id"] == "local-qwen"
    assert result.json()["result"]["profile_hash"] == "f" * 64
    assert result.json()["result"]["summary"]["evidence"][0]["start_ms"] == 1000
    exported = client.get(path + "?format=html")
    assert exported.status_code == 200
    assert "<script>" not in exported.text and "<img " not in exported.text
    assert "&lt;script&gt;" in exported.text
    assert "Отменено" in exported.text
    assert "Изменяет ранее обсуждённое: segment-1" in exported.text
    assert "default-src 'none'" in exported.headers["content-security-policy"]
    service.result = {"summary": "malformed hidden-prompt"}
    malformed = client.get(path)
    assert malformed.status_code == 503
    assert malformed.json()["code"] == "analysis_invalid_result"
    assert "hidden-" not in malformed.text


def test_analysis_discovery_and_validation_do_not_expose_configuration(analysis_client):
    client, _, job_id, revision_id = analysis_client
    profiles = client.get("/api/v1/analysis/profiles")
    assert profiles.json() == {
        "enabled": True,
        "items": [{"id": "default", "label": "Локальный анализ", "available": True}],
    }
    assert _create(analysis_client, endpoint="https://example.com").status_code == 422
    assert _create(analysis_client, idempotency_key="bad/key").status_code == 422
    mismatch = client.post(
        f"/api/v1/jobs/{job_id}/analyses",
        headers={**_headers(client), "Idempotency-Key": "different"},
        json={"revision_id": revision_id, "idempotency_key": "body-key"},
    )
    assert mismatch.status_code == 422
    assert client.get(f"/api/v1/jobs/{job_id}/analyses/missing").status_code == 404


def _real_analysis_service(analysis_client, *, artifact_root=None):
    client, fake, job_id, revision_id = analysis_client
    database_path = client.app.state.settings.database_path
    # Seed a ready ASR run in this test's temporary DB; no recognizer or model runs.
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "INSERT INTO next_job_runs(id,job_id,request_id,asr_pack_id,status,max_attempts,"
            "created_at) VALUES(?,?,?,?,?,?,?)",
            ("test-asr", job_id, "ready-test", "fake-asr", "ready", 1, "2026-10-29"),
        )
    repository = AnalysisRepository(database_path)
    repository.migrate()

    runtime = database_path.parent / "test-runtime.exe"
    model = database_path.parent / "test-model.gguf"
    runtime.write_bytes(b"fake runtime: never executed")
    model.write_bytes(b"fake model: never loaded")
    analysis_settings = AnalysisSettings(
        enabled=True,
        resource_policy_acknowledged=True,
        runtime_executable=runtime,
        model_path=model,
        artifact_root=artifact_root or database_path.parent / "test-analysis-artifacts",
    )
    client.app.state.analysis_service = AnalysisService(repository, fake.editor, analysis_settings)
    return client, client.app.state.analysis_service, job_id, revision_id


def test_http_idempotency_and_cancel_persist_with_real_analysis_repository(analysis_client):
    client, _, job_id, revision_id = _real_analysis_service(analysis_client)
    first = _create(analysis_client)
    assert first.status_code == 202, first.text
    identifier = first.json()["analysis"]["id"]
    assert _create(analysis_client).json()["analysis"]["id"] == identifier
    assert first.json()["analysis"]["revision_id"] == revision_id
    path = f"/api/v1/jobs/{job_id}/analyses/{identifier}"
    assert client.post(path + "/cancel", headers=_headers(client)).status_code == 200
    assert client.get(path).json()["analysis"]["status"] == "cancelled"
    assert len(client.get(f"/api/v1/jobs/{job_id}/analyses").json()["items"]) == 1


def test_http_worker_publishes_real_artifacts_and_repeat_preserves_previous_result(
    analysis_client,
    tmp_path_factory,
):
    # Keep generated UUID artifact paths below Windows legacy MAX_PATH in this test.
    client, service, job_id, revision_id = _real_analysis_service(
        analysis_client,
        artifact_root=tmp_path_factory.mktemp("analysis"),
    )
    owner_id = client.get("/api/v1/auth/me").json()["user"]["id"]
    original_revision = service.editor_repository.get_current_revision(
        owner_id=owner_id,
        job_id=job_id,
    )
    runtime_events = []

    class FakeRuntime:
        endpoint = "http://127.0.0.1:18084"

        def __init__(self, settings, arbiter, execution):
            pass

        def start(self, cancellation_requested):
            assert not cancellation_requested()
            runtime_events.append("start")

        def stop(self):
            runtime_events.append("stop")

    class FakeClient:
        def __init__(self, endpoint, *, timeout_seconds, model_id):
            assert endpoint == FakeRuntime.endpoint

        def probe_schema(self, *, max_tokens):
            return None

        def count_tokens(self, messages):
            return 64

        def complete(self, messages, *, max_tokens):
            payload = json.loads(messages[-1]["content"].removesuffix("\n/no_think"))
            segment = payload["segments"][0]
            return {
                "document": {
                    "summary": {"text": "", "evidence": []},
                    "topics": [
                        {
                            "text": "Проверка отчёта",
                            "evidence": [
                                {
                                    "source_segment_id": segment["source_segment_id"],
                                    "quote": segment["text"],
                                }
                            ],
                        }
                    ],
                    "decisions": [],
                    "action_items": [],
                    "open_questions": [],
                    "key_moments": [],
                    "warnings": [],
                }
            }

    arbiter = ResourceArbiter(service.repository.database_path)
    arbiter.migrate()
    worker = AnalysisWorker(
        service.repository,
        service.settings,
        arbiter,
        runtime_factory=FakeRuntime,
        client_factory=FakeClient,
    )
    created = _create(analysis_client, "publish-first")
    assert created.status_code == 202, created.text
    first_id = created.json()["analysis"]["id"]
    assert asyncio.run(worker.run_once()) is True
    path = f"/api/v1/jobs/{job_id}/analyses/{first_id}/result"
    published = client.get(path)
    assert published.status_code == 200, published.text
    document = published.json()["result"]
    assert document["revision_id"] == revision_id
    assert document["review_status"] == "unreviewed"
    assert document["coverage"] == {
        "completed_chunks": 1,
        "total_chunks": 1,
        "source_segment_ids": ["segment-1"],
    }
    evidence = document["topics"][0]["evidence"][0]
    assert evidence == {
        "source_segment_id": "segment-1",
        "quote": "Договорились проверить отчёт",
        "start_ms": 1000,
        "end_ms": 2000,
        "speaker_label": "Анна",
    }
    exported = client.get(path + "?format=html")
    assert exported.status_code == 200
    assert "Договорились проверить отчёт" in exported.text
    publication = service.repository.artifact(
        owner_id=owner_id,
        job_id=job_id,
        analysis_id=first_id,
    )
    # Read real publication files through the production publisher and checksum checks.
    assert service.publisher.load_result(publication)["revision_id"] == revision_id
    assert b"<html" in service.publisher.read(publication, "result.html")
    assert service.publisher.read(publication, "input.json")

    repeated = _create(analysis_client, "publish-repeat")
    assert repeated.status_code == 202
    repeat_id = repeated.json()["analysis"]["id"]
    assert repeat_id != first_id
    assert asyncio.run(worker.run_once()) is True
    assert client.get(f"/api/v1/jobs/{job_id}/analyses/{repeat_id}/result").status_code == 200
    assert client.get(path).json() == published.json()
    assert client.get(path + "?format=html").text == exported.text
    assert runtime_events == ["start", "stop", "start", "stop"]
    assert (
        service.editor_repository.get_current_revision(
            owner_id=owner_id,
            job_id=job_id,
        )
        == original_revision
    )
