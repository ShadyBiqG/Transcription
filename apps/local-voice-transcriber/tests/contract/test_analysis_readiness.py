from dataclasses import replace

import pytest
from conftest import login, register
from fastapi.testclient import TestClient

from local_voice_transcriber import api
from local_voice_transcriber.analysis.models import AnalysisSettings
from local_voice_transcriber.database import Database
from local_voice_transcriber.resources import ResourceArbiter, ResourceBusyError


class ReadyAsrDispatcher:
    state = "running"

    def __init__(self):
        self.stopped = False

    def start(self):
        pass

    async def stop(self):
        self.stopped = True


@pytest.mark.parametrize("analysis_enabled", [False, True])
def test_unavailable_analysis_does_not_change_asr_readiness(
    settings, monkeypatch, analysis_enabled,
):
    asr = ReadyAsrDispatcher()
    monkeypatch.setattr(api, "_configure_asr_worker",
                        lambda *args: (asr, "fake-asr", None, None, None, None, None))
    configured = replace(settings, analysis=AnalysisSettings(enabled=analysis_enabled))
    with TestClient(api.create_app(configured)) as client:
        assert client.get("/ready").status_code == 200
        assert client.app.state.analysis_worker is None
        register(client)
        login(client)
        profiles = client.get("/api/v1/analysis/profiles").json()
        assert profiles["enabled"] is analysis_enabled
        if analysis_enabled:
            assert profiles["items"][0]["available"] is False
        assert client.get("/ready").status_code == 200
    assert asr.stopped


def test_disabling_analysis_keeps_a_persisted_resource_guard(settings):
    database = Database(settings.database_path)
    database.initialize()
    previous_arbiter = ResourceArbiter(settings.database_path)
    previous_arbiter.migrate()
    assert previous_arbiter.try_acquire("analysis", "analysis:previous-instance")
    with TestClient(api.create_app(settings)) as client:
        assert settings.analysis.enabled is False
        assert client.app.state.analysis_worker is None
        guard = client.app.state.jobs_repository.resource_arbiter
        assert guard is not None
        assert not guard.try_acquire("asr", "asr:new-instance")
    assert previous_arbiter.release("analysis:previous-instance")


def test_residual_guard_also_protects_standalone_cleaner(settings, tmp_path, monkeypatch):
    database = Database(settings.database_path)
    database.initialize()
    arbiter = ResourceArbiter(settings.database_path)
    arbiter.migrate()
    assert arbiter.try_acquire("analysis", "analysis:previous-instance")
    paths = [tmp_path / "cleaner.exe", tmp_path / "cleaner.gguf"]
    for path in paths:
        path.touch()
    configured = replace(
        settings, cleaner_enabled=True, cleaner_llama_server_path=paths[0],
        cleaner_model_path=paths[1], cleaner_endpoint="http://127.0.0.1:18094",
        analysis=AnalysisSettings(request_timeout_seconds=0.01),
    )
    called = []

    class MustNotRun:
        def __init__(self, *args):
            pass

        def clean(self, segments):
            called.append(segments)
            raise AssertionError("Cleaner must not bypass the previous lease")

    monkeypatch.setattr(api, "LocalLlamaCppDeletionCleaner", MustNotRun)
    cleaner = api._configured_transcript_cleaner(configured, resource_arbiter=arbiter)
    with pytest.raises(ResourceBusyError):
        cleaner.clean([])
    assert not called
    assert arbiter.release("analysis:previous-instance")


def test_asr_shutdown_runs_even_if_analysis_cleanup_reports_failure(
    settings, tmp_path, monkeypatch,
):
    asr = ReadyAsrDispatcher()
    monkeypatch.setattr(api, "_configure_asr_worker",
                        lambda *args: (asr, "fake-asr", None, None, None, None, None))

    class CleanupFailure:
        def __init__(self, *args, kimi=None):
            self.local = kimi is None

        def start(self):
            pass

        async def stop(self):
            if self.local:
                raise RuntimeError("fake-analysis-cleanup-failure")

    monkeypatch.setattr(api, "AnalysisWorker", CleanupFailure)
    executable, model = tmp_path / "fake.exe", tmp_path / "fake.gguf"
    executable.touch()
    model.touch()
    configured = replace(settings, analysis=AnalysisSettings(
        enabled=True, resource_policy_acknowledged=True,
        runtime_executable=executable, model_path=model,
    ))
    with pytest.raises(RuntimeError, match="fake-analysis-cleanup-failure"):
        with TestClient(api.create_app(configured)) as client:
            assert client.get("/ready").status_code == 200
    assert asr.stopped
