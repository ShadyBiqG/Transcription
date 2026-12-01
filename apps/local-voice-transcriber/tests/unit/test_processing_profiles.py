from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_voice_transcriber.config import ConfigurationError, Settings
from local_voice_transcriber.runtime.model_packs import ModelPackManifestError
from local_voice_transcriber.runtime.profiles import ProfileJobProcessor, load_allowed_profiles


def _manifest(root: Path, profile: str, pack_id: str, *, voice: bool = False) -> Path:
    directory = root / profile
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "model.onnx").write_bytes(b"weights")
    manifest = {
        "schema_version": 1, "language": "ru", "profile_id": profile,
        "asr": {"pack_id": pack_id, "model_name": "gigaam-v3-rnnt",
                "directory": profile, "files": {"model.onnx": "a" * 64}},
    }
    if voice:
        manifest["diarization"] = {
            "pack_id": "different-voice", "directory": profile,
            "segmentation_model": "model.onnx", "embedding_model": "model.onnx",
            "files": {"model.onnx": "a" * 64},
        }
    path = root / f"{profile}.json"
    path.write_text(json.dumps(manifest))
    return path


def test_allowed_profiles_default_and_reject_duplicates_and_different_voice(tmp_path: Path):
    active = _manifest(tmp_path, "default", "pack1")
    other = _manifest(tmp_path, "candidate", "pack2")
    assert [p.profile_id for p in load_allowed_profiles(
        active, (other,), models_root=tmp_path
    )] == ["default", "candidate"]
    duplicate = _manifest(tmp_path, "duplicate", "pack1")
    with pytest.raises(ModelPackManifestError, match="Повторяющийся"):
        load_allowed_profiles(active, (duplicate,), models_root=tmp_path)
    different_voice = _manifest(tmp_path, "voice", "pack3", voice=True)
    with pytest.raises(ModelPackManifestError, match="один voice"):
        load_allowed_profiles(active, (different_voice,), models_root=tmp_path)
    with pytest.raises(ModelPackManifestError, match="вне model root"):
        load_allowed_profiles(active, (tmp_path.parent / "outside.json",), models_root=tmp_path)


def test_removed_profile_never_dispatches_persisted_run_to_default():
    seen = []

    class Processor:
        def __init__(self, name):
            self.name = name

        async def process(self, job, run, cancellation_requested):
            seen.append(self.name)

    dispatcher = ProfileJobProcessor({
        "default": Processor("default"), "candidate": Processor("candidate"),
    })
    asyncio.run(dispatcher.process(None, SimpleNamespace(asr_pack_id="candidate"), lambda: False))
    assert seen == ["candidate"]
    with pytest.raises(RuntimeError, match="не разрешён"):
        asyncio.run(dispatcher.process(None, SimpleNamespace(asr_pack_id="removed"), lambda: False))
    assert seen == ["candidate"]


def test_allowed_manifest_settings_resolve_only_inside_model_root(tmp_path: Path):
    configured = Settings.from_env({
        "NEXT_DATA_DIR": str(tmp_path / "data"),
        "NEXT_ALLOWED_ASR_MANIFESTS": "candidate.json, diagnostic.json",
    }, app_root=tmp_path)
    assert configured.allowed_asr_manifests == (
        tmp_path / "data" / "models" / "candidate.json",
        tmp_path / "data" / "models" / "diagnostic.json",
    )
    with pytest.raises(ConfigurationError, match="внутри"):
        Settings.from_env({"NEXT_ALLOWED_ASR_MANIFESTS": "../../outside.json"}, app_root=tmp_path)


def test_worker_configuration_preflights_and_dispatches_actual_selected_profile(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    import local_voice_transcriber.api as api

    active = _manifest(tmp_path, "default", "pack1")
    candidate = _manifest(tmp_path, "candidate", "pack2")
    ffmpeg = tmp_path / "ffmpeg.exe"
    ffmpeg.touch()
    configured = replace(settings, models_dir=tmp_path, asr_manifest_path=active,
                         allowed_asr_manifests=(candidate,), ffmpeg_path=ffmpeg)
    loaded = []
    processed = []

    class Adapter:
        def __init__(self, name):
            self.name = name

        def preflight(self):
            loaded.append(self.name)

    class Processor:
        def __init__(self, repository, normalizer, adapter, **kwargs):
            self.adapter = adapter

        async def process(self, job, run, cancellation_requested):
            processed.append(self.adapter.name)

    monkeypatch.setattr(
        api, "create_asr_adapter", lambda packs, **kwargs: Adapter(packs.profile_id),
    )
    monkeypatch.setattr(api, "AsrJobProcessor", Processor)
    result = api._configure_asr_worker(configured, None, None, None, None, None)
    worker = result[0]
    assert loaded == ["default", "candidate"]
    assert set(result[8]) == {"default", "candidate"}
    assert result[8]["candidate"]["inventory"]["active_profile"] == "candidate"
    asyncio.run(worker._processor.process(
        None, SimpleNamespace(asr_pack_id="pack2"), lambda: False,
    ))
    assert processed == ["candidate"]


def test_whisperx_repository_model_name_survives_safe_run_diagnostic_projection(
    settings: Settings, tmp_path: Path,
):
    from local_voice_transcriber.api import _processing_profile_label, _profile_diagnostics
    from local_voice_transcriber.jobs.models import JobStatus
    from local_voice_transcriber.routes.jobs import _run_diagnostics

    path = _manifest(tmp_path, "whisperx-turbo", "turbo-pack")
    manifest = json.loads(path.read_text())
    manifest["asr"]["model_name"] = "dropbox-dash/faster-whisper-large-v3-turbo"
    path.write_text(json.dumps(manifest))
    packs = replace(load_allowed_profiles(path, (), models_root=tmp_path)[0], engine="whisperx")
    assert _processing_profile_label(packs) == "WhisperX · Whisper large-v3-turbo"
    gigaam = replace(packs, engine="onnx-asr", asr=replace(packs.asr, model_name="gigaam-v3-rnnt"))
    assert _processing_profile_label(gigaam) == "GigaAM v3 RNN-T"
    snapshot = _profile_diagnostics(packs, settings, None)
    run = SimpleNamespace(
        diagnostics_data={"packs": snapshot}, status=JobStatus.QUEUED, stage=None,
        error_code=None, attempt=0, max_attempts=1, created_at=None, started_at=None,
        completed_at=None, asr_pack_id="turbo-pack", voice_pack_id=None,
    )
    diagnostics = _run_diagnostics(run)
    assert diagnostics["asr_model"] == "faster-whisper-large-v3-turbo"
    assert diagnostics["asr_pack_id"] == "turbo-pack"
    # The public projection continues rejecting arbitrary path-shaped pack identifiers.
    snapshot["asr_pack_id"] = "C:/private/model"
    assert _run_diagnostics(run)["asr_pack_id"] is None


@pytest.mark.parametrize("env", [
    {"NEXT_DIARIZATION_DEVICE": "remote"},
    {"NEXT_DIARIZATION_THREADS": "0"},
    {"NEXT_DIARIZATION_MIN_SPEAKERS": "4", "NEXT_DIARIZATION_MAX_SPEAKERS": "2"},
    {"NEXT_DIARIZATION_NUM_SPEAKERS": "1", "NEXT_DIARIZATION_MIN_SPEAKERS": "2"},
])
def test_invalid_diarization_configuration_rejected(tmp_path, env):
    with pytest.raises(ConfigurationError):
        Settings.from_env(env, app_root=tmp_path)


def test_unconfigured_worker_returns_complete_state(settings):
    from local_voice_transcriber.api import _configure_asr_worker
    result = _configure_asr_worker(settings, None, None, None, None, None)
    assert len(result) == 9
    assert result[0] is None
    assert result[7:] == ({}, {})


def test_nemotron_factory_is_selected_and_missing_pack_never_falls_back(
    settings, tmp_path, monkeypatch,
):
    import local_voice_transcriber.api as api
    from local_voice_transcriber.asr import LocalModelPack
    from local_voice_transcriber.diarization import DiarizationRuntimeError
    from local_voice_transcriber.runtime.model_packs import load_asr_model_packs

    manifest = _manifest(tmp_path, "fresh", "fresh-pack")
    pack = LocalModelPack("nemotron-local", "Nemotron-3-Diarization", tmp_path, {})
    packs = replace(load_asr_model_packs(manifest, models_root=tmp_path),
                    diarization_engine="nemotron-3", nemotron_diarization=pack)
    ffmpeg = tmp_path / "ffmpeg.exe"
    ffmpeg.touch()
    configured = replace(settings, models_dir=tmp_path, asr_manifest_path=manifest,
                         ffmpeg_path=ffmpeg)
    monkeypatch.setattr(api, "load_allowed_profiles", lambda *a, **k: (packs,))
    class Asr:
        def preflight(self): pass
    monkeypatch.setattr(api, "create_asr_adapter", lambda *a, **k: Asr())
    selected = []
    class Native:
        def __init__(self, model, **kwargs):
            assert model is pack
            assert kwargs["parameters"].preset == "v3-offline"
        def preflight(self): selected.append("preflight")
    monkeypatch.setattr(api, "NemotronDiarizationAdapter", Native)
    class Processor:
        def __init__(self, *args, **kwargs): selected.append(kwargs["diarizer"])
    monkeypatch.setattr(api, "AsrJobProcessor", Processor)
    result = api._configure_asr_worker(configured, None, None, None, None, None)
    assert result[0] is not None
    assert selected[0] == "preflight" and isinstance(selected[1], Native)
    diagnostics = result[7]
    assert diagnostics["diarization_pack_id"] == "nemotron-local"
    assert diagnostics["diarization_preset"] == "v3-offline"
    assert diagnostics["processing_config"]["diarization_threads"] is None
    assert result[8]["fresh"]["inventory"]["diarization"]["engine"] == "nemotron-3"
    def fail(self): raise DiarizationRuntimeError("unavailable")
    monkeypatch.setattr(Native, "preflight", fail)
    failed = api._configure_asr_worker(configured, None, None, None, None, None)
    assert len(failed) == 9 and failed[0] is None
    assert "Nemotron" in failed[2]
