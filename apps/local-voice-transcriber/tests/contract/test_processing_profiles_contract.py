from __future__ import annotations

from fastapi.testclient import TestClient
from test_jobs_contract import _create_job, _headers


def _configure(client: TestClient):
    client.app.state.asr_ready = True
    client.app.state.asr_pack_id = "default-pack"
    client.app.state.dispatcher_status = lambda: "running"
    profiles = {}
    for name in ("default", "candidate"):
        profiles[name] = {
            "id": name, "label": name, "engine": "onnx-asr", "model": "model",
            "ready": True, "default": name == "default", "diagnostics": {
                "profile_id": name, "asr_pack_id": name + "-pack", "asr_model": "model",
            },
        }
    client.app.state.processing_profiles = profiles


def test_profiles_require_login(client: TestClient):
    assert client.get("/api/v1/processing-profiles").status_code == 401


def test_user_selects_only_allowed_profile_with_immutable_run_diagnostics(
    logged_in_client: TestClient,
):
    client = logged_in_client
    _configure(client)
    result = client.get("/api/v1/processing-profiles").json()
    assert result["default_profile_id"] == "default"
    assert len(result["items"]) == 2
    assert "diagnostics" not in str(result)
    job = _create_job(client)
    endpoint = f"/api/v1/jobs/{job}/runs"
    headers = {**_headers(client), "Idempotency-Key": "profile-choice"}
    rejected = client.post(endpoint, headers=headers, json={"profile_id": "not-allowed"})
    assert rejected.status_code == 422
    accepted = client.post(endpoint, headers=headers, json={"profile_id": "candidate"})
    assert accepted.status_code == 202
    run = accepted.json()["run"]
    assert run["diagnostics"]["profile_id"] == "candidate"
    assert run["diagnostics"]["asr_pack_id"] == "candidate-pack"
    repeated = client.post(endpoint, headers=headers, json={"profile_id": "candidate"})
    assert repeated.status_code == 202
    assert client.post(endpoint, headers=headers, json={"profile_id": "default"}).status_code == 409
    # Changing the active default cannot rewrite the already persisted run snapshot.
    client.app.state.processing_profiles["candidate"]["diagnostics"]["asr_model"] = "changed"
    persisted = client.get(f"/api/v1/jobs/{job}").json()["job"]["runs"][0]
    assert persisted["diagnostics"]["asr_model"] == "model"


def test_missing_body_uses_operator_default_and_degraded_worker_marks_profiles_unready(
    logged_in_client: TestClient,
):
    client = logged_in_client
    _configure(client)
    job = _create_job(client)
    response = client.post(f"/api/v1/jobs/{job}/runs", headers={
        **_headers(client), "Idempotency-Key": "default-profile",
    })
    assert response.status_code == 202
    assert response.json()["run"]["diagnostics"]["profile_id"] == "default"
    client.app.state.dispatcher_status = lambda: "degraded"
    profiles = client.get("/api/v1/processing-profiles").json()["items"]
    assert all(not item["ready"] for item in profiles)
