from __future__ import annotations

from conftest import login, register
from fastapi.testclient import TestClient


def test_processing_inventory_is_admin_only_and_contains_no_private_data(client: TestClient):
    assert client.get("/api/v1/admin/processing").status_code == 401
    register(client)
    login(client)
    assert client.get("/api/v1/admin/processing").status_code == 403
    user = client.get("/api/v1/auth/me").json()["user"]
    client.app.state.database.update_user(user_id=user["id"], role="admin")
    response = client.get("/api/v1/admin/processing")
    assert response.status_code == 200
    body = response.json()
    assert body["active_profile"] is None
    assert body["runtime"]["downloads_allowed"] is False
    assert body["worker"] == "stopped"
    assert body["ready"] is False
    assert body["diarization"]["text_preview_before_diarization"] is True
    assert "whisperx" in body["packages"]
    assert "source_path" not in response.text
    assert "transcript" not in body


def test_health_reports_actual_pack_state(client: TestClient):
    assert client.get("/health").json()["checks"]["model_packs"] == "unavailable"
    client.app.state.asr_ready = True
    assert client.get("/health").json()["checks"]["model_packs"] == "ready"


def test_ready_requires_verified_packs_even_with_running_worker(client: TestClient):
    client.app.state.dispatcher_status = lambda: "running"
    client.app.state.asr_ready = False
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 503
    client.app.state.asr_ready = True
    assert client.get("/ready").status_code == 200
