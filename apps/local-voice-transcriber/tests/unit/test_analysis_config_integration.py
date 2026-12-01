from pathlib import Path

import pytest

from local_voice_transcriber.analysis.models import (
    AnalysisDisabledError,
    AnalysisUnavailableError,
)
from local_voice_transcriber.config import ConfigurationError, Settings


def test_analysis_defaults_off_and_does_not_require_model(tmp_path: Path):
    settings = Settings.from_env({}, app_root=tmp_path)
    assert settings.analysis.enabled is False
    assert settings.analysis.artifact_root == settings.data_dir / "analysis"
    with pytest.raises(AnalysisDisabledError):
        settings.analysis.validate()


def test_unavailable_analysis_does_not_prevent_base_settings(tmp_path: Path):
    settings = Settings.from_env({"NEXT_ANALYSIS_ENABLED": "true"}, app_root=tmp_path)
    assert settings.analysis.enabled is True
    assert settings.port == 8010
    with pytest.raises(AnalysisUnavailableError):
        settings.analysis.validate()


def test_analysis_configuration_explicit_paths_and_resource_ack(tmp_path: Path):
    executable = tmp_path / "llama-server.exe"
    model = tmp_path / "model.gguf"
    executable.touch()
    model.touch()
    settings = Settings.from_env({
        "NEXT_ANALYSIS_ENABLED": "true",
        "NEXT_ANALYSIS_RESOURCE_POLICY_ACKNOWLEDGED": "true",
        "NEXT_ANALYSIS_LLAMA_SERVER_PATH": str(executable),
        "NEXT_ANALYSIS_MODEL_PATH": str(model),
        "NEXT_ANALYSIS_SYSTEM_PROMPT": "Настроенный локальный prompt",
    }, app_root=tmp_path)
    settings.analysis.validate()
    assert settings.analysis.endpoint.startswith("http://127.0.0.1:")
    assert settings.analysis.system_prompt == "Настроенный локальный prompt"


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0"])
def test_analysis_rejects_unbounded_request_timeout(tmp_path: Path, value: str):
    with pytest.raises(ConfigurationError):
        Settings.from_env({"NEXT_ANALYSIS_REQUEST_TIMEOUT_SECONDS": value}, app_root=tmp_path)
