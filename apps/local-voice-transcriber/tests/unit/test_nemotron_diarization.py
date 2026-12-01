from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import subprocess
import wave
import zipfile
from pathlib import Path

import pytest

from local_voice_transcriber.asr import LocalModelPack
from local_voice_transcriber.diarization import (
    DiarizationPackVerificationError,
    DiarizationRuntimeError,
    NemotronDiarizationAdapter,
    NemotronDiarizationParameters,
)
from local_voice_transcriber.diarization.nemotron import (
    EXECUTABLE,
    REQUIRED_DLLS,
    exclusive_projection,
    parse_native_segments,
)

APP = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location(
    "native_delivery", APP / "deploy/install-nemotron-models.py"
)
delivery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(delivery)


def bundle_contents():
    return {
        "model.gguf": b"model",
        EXECUTABLE: b"native-executable",
        **{f"runtime/bin/{name}": name.encode() for name in REQUIRED_DLLS},
    }


def make_pack(tmp_path):
    root = tmp_path / "models"
    directory = root / "native"
    directory.mkdir(parents=True)
    files = {}
    for name, content in bundle_contents().items():
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        files[name] = hashlib.sha256(content).hexdigest()
    return LocalModelPack("native-test", "nvidia/Nemotron-3-Diarization", directory, files)


def make_wav(tmp_path):
    path = tmp_path / "audio" / "sample.wav"
    path.parent.mkdir()
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 48000)
    return path


def test_native_adapter_is_local_bounded_and_preserves_overlap_evidence(tmp_path, monkeypatch):
    pack, wav = make_pack(tmp_path), make_wav(tmp_path)
    calls = []
    monkeypatch.setenv("HF_TOKEN", "never-send-this")
    monkeypatch.setenv("NEMO_SPEECH_DIAR_MODEL_PATH", "unexpected/indexed-model")

    def runner(command, **options):
        calls.append((command, options))
        assert options["shell"] is False
        assert options["timeout"] <= 1800
        assert "HF_TOKEN" not in options["env"]
        assert "NEMO_SPEECH_DIAR_MODEL_PATH" not in options["env"]
        if command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, "nemo-speech 0.2.0\n", "")
        assert command[command.index("--model") + 1] == str(
            (pack.directory / "model.gguf").resolve()
        )
        assert command[command.index("--device") + 1] == "cpu"
        assert "--offline" not in command
        return subprocess.CompletedProcess(
            command,
            0,
            json.dumps(
                {
                    "segments": [
                        {"start": -0.01, "end": 2, "speaker": 1},
                        {"start": 1, "end": 3.01, "speaker": 2},
                    ]
                }
            ),
            "",
        )

    adapter = NemotronDiarizationAdapter(
        pack, models_root=tmp_path / "models", audio_root=wav.parent, runner=runner
    )
    adapter.preflight()
    exclusive = adapter.diarize(wav)
    assert len(calls) == 2
    assert [(item.start_ms, item.end_ms) for item in exclusive] == [(0, 2000), (2000, 3000)]
    evidence = adapter.last_result
    assert evidence.boundary_clamp_count == 2
    assert evidence.regular_intervals[0].end_ms > evidence.regular_intervals[1].start_ms
    assert evidence.exclusive_policy == "derived_earliest_active_turn_then_label"
    assert not hasattr(evidence, "speaker_embeddings")


def test_timeout_never_falls_back_or_reuses_previous_evidence(tmp_path):
    pack, wav = make_pack(tmp_path), make_wav(tmp_path)
    calls = []

    def runner(command, **options):
        calls.append(command)
        raise subprocess.TimeoutExpired(command, options["timeout"])

    adapter = NemotronDiarizationAdapter(
        pack, models_root=tmp_path / "models", audio_root=wav.parent, runner=runner
    )
    adapter.last_result = object()
    with pytest.raises(DiarizationRuntimeError):
        adapter.diarize(wav)
    assert adapter.last_result is None
    assert len(calls) == 1


def test_corrupt_or_unlisted_dll_is_rejected_before_execution(tmp_path):
    pack = make_pack(tmp_path)
    adapter = NemotronDiarizationAdapter(
        pack,
        models_root=tmp_path / "models",
        audio_root=tmp_path,
        runner=lambda *a, **kw: pytest.fail("Must not execute"),
    )
    extra = pack.directory / "runtime/bin/foreign.dll"
    extra.write_bytes(b"unverified")
    with pytest.raises(DiarizationPackVerificationError):
        adapter.preflight()
    extra.unlink()
    (pack.directory / EXECUTABLE).write_bytes(b"corrupt")
    with pytest.raises(DiarizationPackVerificationError):
        adapter.preflight()


def test_wav_outside_private_audio_root_is_rejected_before_execution(tmp_path):
    pack, wav = make_pack(tmp_path), make_wav(tmp_path)
    adapter = NemotronDiarizationAdapter(
        pack,
        models_root=tmp_path / "models",
        audio_root=tmp_path / "other",
        runner=lambda *a, **kw: pytest.fail("Must not execute"),
    )
    with pytest.raises(DiarizationRuntimeError):
        adapter.diarize(wav)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"segments": None},
        {"segments": [{"start": 0, "end": 1, "speaker": 9}]},
        {"segments": [{"start": 0, "end": float("nan"), "speaker": 1}]},
        {"segments": [{"start": 2, "end": 1, "speaker": 1}]},
        {"segments": [{"start": 0, "end": 1, "speaker": True}]},
    ],
)
def test_native_response_validation_fails_closed(payload):
    with pytest.raises(ValueError):
        parse_native_segments(payload, duration_ms=3000)


def test_exclusive_projection_is_deterministic_and_never_fills_silence():
    regular, _ = parse_native_segments(
        {
            "segments": [
                {"start": 0, "end": 1, "speaker": 2},
                {"start": 0, "end": 2, "speaker": 1},
                {"start": 3, "end": 4, "speaker": 2},
            ]
        },
        duration_ms=4000,
    )
    projected = exclusive_projection(regular)
    assert projected == exclusive_projection(tuple(reversed(regular)))
    assert [(item.start_ms, item.end_ms) for item in projected] == [(0, 2000), (3000, 4000)]


@pytest.mark.parametrize(
    "options",
    [{"device": "cuda"}, {"preset": "offline"}, {"timeout_seconds": 0}, {"timeout_seconds": True}],
)
def test_unsupported_native_runtime_settings_are_rejected(options):
    with pytest.raises(ValueError):
        NemotronDiarizationParameters(**options)


def tiny_lock():
    contents = bundle_contents()
    archive = io.BytesIO()
    runtime_files = []
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, content in contents.items():
            if name == "model.gguf":
                continue
            member = "vendor/" + name.removeprefix("runtime/")
            bundle.writestr(member, content)
            runtime_files.append(
                {
                    "path": name,
                    "archive_member": member,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
    raw = archive.getvalue()
    return (
        {
            "schema_version": 1,
            "engine": "nemotron-3",
            "pack_id": "native-test",
            "directory": "native",
            "model_name": "nvidia/Nemotron-3-Diarization",
            "runtime_version": "0.2.0",
            "source_revision": "a" * 40,
            "runtime_archive": {
                "filename": "runtime.zip",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "url": "https://github.com/NVIDIA/NeMo-Speech.cpp/releases/download/v0.2.0/runtime.zip",
            },
            "model": {
                "path": "model.gguf",
                "filename": "model.gguf",
                "size": len(contents["model.gguf"]),
                "sha256": hashlib.sha256(contents["model.gguf"]).hexdigest(),
                "url": "https://huggingface.co/nvidia/Nemotron-3-Diarization/resolve/"
                + "a" * 40
                + "/model.gguf",
            },
            "runtime_files": runtime_files,
        },
        raw,
        contents["model.gguf"],
    )


def test_native_installer_reuses_local_verified_artifacts_without_network(tmp_path):
    lock, archive, model = tiny_lock()
    source = tmp_path / "source"
    source.mkdir()
    (source / "runtime.zip").write_bytes(archive)
    (source / "model.gguf").write_bytes(model)
    root = tmp_path / "models"
    def no_network(*args):
        pytest.fail("No network for local artifact delivery")
    pack = delivery.install_bundle(lock, root, source_directory=source, downloader=no_network)
    assert len(pack["files"]) == len(bundle_contents())
    assert delivery.install_bundle(lock, root, downloader=no_network) == pack


def test_native_installer_rejects_modified_archive_without_publishing(tmp_path):
    lock, _, _ = tiny_lock()
    root = tmp_path / "models"
    with pytest.raises(ValueError, match="SHA-256"):
        delivery.install_bundle(
            lock, root, downloader=lambda url, target: target.write_bytes(b"bad")
        )
    assert not (root / "native").exists()


def test_committed_native_lock_is_complete():
    lock = json.loads((APP / "deploy/nemotron-models.lock.json").read_text("utf-8"))
    delivery.validate_lock(lock)
    names = {item["path"] for item in lock["runtime_files"]}
    assert EXECUTABLE in names
    assert {f"runtime/bin/{name}" for name in REQUIRED_DLLS}.issubset(names)
