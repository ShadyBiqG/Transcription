from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from conftest import login, register
from fastapi.testclient import TestClient

from local_voice_transcriber.analysis import kimi
from local_voice_transcriber.analysis.kimi import (
    KIMI_ENDPOINT,
    KIMI_MODELS_ENDPOINT,
    KIMI_PROFILE_ID,
    KimiAnalysisClient,
)
from local_voice_transcriber.analysis.models import AnalysisUnavailableError
from local_voice_transcriber.analysis.repository import now
from local_voice_transcriber.api import create_app
from local_voice_transcriber.editor import GroupSnapshot, SourceSegmentSnapshot

ADMIN_PATH = "/api/v1/admin/analysis/kimi"
PROFILES = "/api/v1/analysis/profiles"
FAKE_TOKEN = "test-only-kimi-key-never-used-outside-mock"


def _headers(client: TestClient, name="administrator"):
    register(client, name)
    database = client.app.state.database
    if name == "administrator":
        database.update_user(user_id=database.get_user_by_login(name)["id"], role="admin")
    return {"X-CSRF-Token": login(client, name)}


@pytest.fixture
def protected_key(monkeypatch):
    # Fail independently of the ability to use DPAPI inside an isolated test runner.
    encrypted = b"opaque-windows-credential-blob"

    def protect(token):
        assert token == FAKE_TOKEN
        return encrypted

    def unprotect(value):
        assert value == encrypted
        return FAKE_TOKEN

    monkeypatch.setattr(kimi, "protect_secret", protect)
    monkeypatch.setattr(kimi, "unprotect_secret", unprotect)
    return encrypted


def _simulate_kimi(monkeypatch, handler):
    async_client = httpx.AsyncClient

    def client_factory(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return async_client(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(kimi.httpx, "AsyncClient", client_factory)


def _kimi_json(content):
    return httpx.Response(200, json={
        "choices": [{
            "finish_reason": "stop",
            "message": {"content": json.dumps(content), "reasoning_content": "discard this"},
        }],
        "usage": {"total_tokens": 200, "untrusted_extra": "discard this"},
    })


def test_kimi_settings_require_admin_csrf_and_private_transport(settings, protected_key):
    with TestClient(create_app(settings), base_url="https://transcription.test") as client:
        assert client.get(ADMIN_PATH).status_code == 401
        headers = _headers(client)
        assert client.put(ADMIN_PATH, json={"api_key": FAKE_TOKEN}).status_code == 403
        stored = client.put(ADMIN_PATH, headers=headers, json={"api_key": FAKE_TOKEN})
        assert stored.status_code == 200
        assert stored.headers["Cache-Control"] == "no-store"
        assert stored.json() == {
            "configured": True, "model_id": "kimi-k3.1-pro", "allow_users": False,
        }
        with client.app.state.database.connection() as db:
            secret = db.execute("SELECT encrypted_key FROM next_kimi_connection").fetchone()[0]
        assert secret == protected_key and FAKE_TOKEN.encode() not in secret
        stored = client.get(ADMIN_PATH)
        assert "api_key" not in stored.text and FAKE_TOKEN not in stored.text
        assert client.get(PROFILES).json()["items"][0]["id"] == KIMI_PROFILE_ID

        outsider = TestClient(client.app, base_url="https://transcription.test")
        outsider_headers = _headers(outsider, "outsider")
        assert outsider.get(ADMIN_PATH).status_code == 403
        denied = outsider.put(ADMIN_PATH, headers=outsider_headers, json={"api_key": FAKE_TOKEN})
        assert denied.status_code == 403
        assert outsider.get(PROFILES).json() == {"enabled": False, "items": []}

        insecure = TestClient(client.app, base_url="http://transcription.test")
        insecure.cookies.update(client.cookies)
        result = insecure.put(ADMIN_PATH, headers=headers, json={"api_key": FAKE_TOKEN})
        assert result.status_code == 403 and result.json()["code"] == "https_required"
        deleted = client.delete(ADMIN_PATH, headers=headers)
        assert deleted.status_code == 200 and not deleted.json()["configured"]


def test_prefixed_validation_never_echoes_a_malformed_secret(settings):
    secret = FAKE_TOKEN * 30
    with TestClient(create_app(settings), base_url="https://transcription.test",
                    root_path="/next") as client:
        headers = _headers(client)
        response = client.put("/next" + ADMIN_PATH, headers=headers, json={"api_key": secret})
        assert response.status_code == 422
        assert FAKE_TOKEN not in response.text
        assert response.headers["Cache-Control"] == "no-store"


def _save_recording(client):
    owner = client.get("/api/v1/auth/me").json()["user"]["id"]
    state = client.app.state
    state.jobs_repository.create_job(
        job_id="kimi-job", owner_id=owner, source_name="private.webm", source_path="private/path",
    )
    with state.database.connection() as connection:
        connection.execute(
            "INSERT INTO next_job_runs(id,job_id,request_id,asr_pack_id,status,"
            "max_attempts,created_at) VALUES('asr','kimi-job','asr-1','fake','ready',2,?)",
            (now(),),
        )
        connection.execute("UPDATE next_jobs SET status='ready',current_run_id='asr'")
    revision = state.editor_repository.create_baseline(
        owner_id=owner, job_id="kimi-job", job_run_id="asr",
        groups=(GroupSnapshot("g1", "Ирина", profile_id="voice-profile-global-id"),),
        source_segments=(SourceSegmentSnapshot(
            "s1", 0, "Решили подготовить отчёт.", "g1", ("g1",),
            start_ms=100, end_ms=1000,
        ),),
    )
    return owner, revision.info.id


def test_kimi_synthetic_check_and_saved_revision_run(settings, protected_key, monkeypatch):
    calls = []

    def upstream(request):
        assert request.headers["Authorization"] == "Bearer " + FAKE_TOKEN
        if request.method == "GET":
            assert str(request.url) == KIMI_MODELS_ENDPOINT
            return httpx.Response(200, json={"data": [{"id": "kimi-k3.1-pro"}]})
        assert str(request.url) == KIMI_ENDPOINT
        payload = json.loads(request.content)
        assert payload["model"] == "kimi-k3.1-pro"
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["reasoning_effort"] == "low"
        assert "voice-profile-global-id" not in request.content.decode()
        assert "private.webm" not in request.content.decode()
        calls.append(payload)
        if len(calls) == 1:
            assert "Проверка подключения" in payload["messages"][0]["content"]
            return _kimi_json({"ok": True})
        source = json.loads(payload["messages"][-1]["content"])
        assert source["groups"] == [{"speaker_group_id": "g1", "label_snapshot": "Ирина"}]
        assert source["segments"] == [{
            "source_segment_id": "s1", "text": "Решили подготовить отчёт.",
            "primary_group_id": "g1", "start_ms": 100, "end_ms": 1000,
        }]
        return _kimi_json({
            "summary": {"text": "Подготовка отчёта", "evidence": [{
                "source_segment_id": "s1", "quote": "Решили подготовить отчёт.",
            }]},
            "topics": [], "decisions": [], "action_items": [], "open_questions": [],
            "key_moments": [], "warnings": [],
        })

    _simulate_kimi(monkeypatch, upstream)
    with TestClient(create_app(settings), base_url="https://transcription.test") as client:
        headers = _headers(client)
        saved = client.put(ADMIN_PATH, headers=headers, json={"api_key": FAKE_TOKEN})
        assert saved.status_code == 200
        assert client.post(ADMIN_PATH + "/check", headers=headers).json()["connected"]
        owner, revision = _save_recording(client)
        path = "/api/v1/jobs/kimi-job/analyses"
        payload = {"profile_id": KIMI_PROFILE_ID, "revision_id": revision, "idempotency_key": "k"}
        assert client.post(path, headers=headers, json=payload).status_code == 422
        response = client.post(path, headers=headers, json={**payload, "allow_external": True})
        assert response.status_code == 202, response.text
        run = response.json()["analysis"]["id"]
        for _ in range(80):
            current = client.get(path + f"/{run}").json()["analysis"]
            if current["status"] in {"failed", "completed"}:
                break
            time.sleep(0.05)
        assert current["status"] == "completed", current
        result = client.get(path + f"/{run}/result").json()["result"]
        assert result["summary"]["evidence"][0]["speaker_label"] == "Ирина"
        assert result["summary"]["evidence"][0]["start_ms"] == 100
        internal = client.app.state.analysis_repository.get(
            owner_id=owner, job_id="kimi-job", analysis_id=run,
        )
        assert FAKE_TOKEN not in internal["profile_json"]
        assert len(calls) == 2
        assert client.delete(ADMIN_PATH, headers=headers).status_code == 200
        assert client.get(PROFILES).json()["history_available"]
        assert client.get(path + f"/{run}/result").status_code == 200


def test_kimi_never_follows_a_redirect_or_echoes_provider_body(monkeypatch):
    destinations = []

    def upstream(request):
        destinations.append(str(request.url))
        return httpx.Response(307, headers={"Location": "https://outside.test/"}, text=FAKE_TOKEN)

    _simulate_kimi(monkeypatch, upstream)
    client = KimiAnalysisClient(
        model_id="kimi-k3.1-pro", credential=lambda: FAKE_TOKEN, timeout_seconds=3,
    )
    with pytest.raises(AnalysisUnavailableError) as failure:
        asyncio.run(client.check())
    assert destinations == [KIMI_MODELS_ENDPOINT]
    assert FAKE_TOKEN not in str(failure.value)


@pytest.mark.parametrize(("status", "provider_type", "expected"), [
    (401, "incorrect_api_key_error", "kimi_authentication_failed"),
    (429, "exceeded_current_quota_error", "kimi_quota_exhausted"),
    (429, "engine_overloaded_error", "kimi_overloaded"),
    (429, "rate_limit_reached_error", "kimi_rate_limited"),
    (504, "server_error", "kimi_timed_out"),
])
def test_check_reports_safe_specific_provider_failures(
    settings, protected_key, monkeypatch, status, provider_type, expected,
):
    def upstream(request):
        if request.method == "GET" and status != 401:
            return httpx.Response(200, json={"data": [{"id": "kimi-k3.1-pro"}]})
        return httpx.Response(
            status, json={"error": {"type": provider_type, "message": FAKE_TOKEN}},
        )

    _simulate_kimi(monkeypatch, upstream)
    with TestClient(create_app(settings), base_url="https://transcription.test") as client:
        headers = _headers(client)
        saved = client.put(ADMIN_PATH, headers=headers, json={"api_key": FAKE_TOKEN})
        assert saved.status_code == 200
        reply = client.post(ADMIN_PATH + "/check", headers=headers)
        assert reply.json()["code"] == expected
        assert FAKE_TOKEN not in reply.text
