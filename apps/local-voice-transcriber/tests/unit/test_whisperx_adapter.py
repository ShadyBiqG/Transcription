from __future__ import annotations

import hashlib
import json
import wave
from pathlib import Path

import pytest

from local_voice_transcriber.asr import AsrRuntimeError, PackVerificationError, create_asr_adapter
from local_voice_transcriber.asr.whisperx import OfflineWhisperXAdapter
from local_voice_transcriber.runtime import ModelPackManifestError, load_asr_model_packs


def _packs(tmp_path: Path):
    content = b"local pinned artifact"
    names = {
        "asr": ["model.bin", "config.json", "tokenizer.json"],
        "vad": ["pytorch_model.bin"],
        "alignment": ["config.json", "preprocessor_config.json", "vocab.json", "pytorch_model.bin"],
        "tokenizer": [f"tokenizers/punkt_tab/{language}/{name}"
                      for language in ("english", "russian")
                      for name in ("collocations.tab", "sent_starters.txt",
                                   "abbrev_types.txt", "ortho_context.tab")],
    }
    manifest = {"schema_version": 1, "engine": "whisperx", "language": "ru"}
    for field, filenames in names.items():
        for name in filenames:
            path = tmp_path / field / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        manifest[field] = {
            "pack_id": field, "model_name": field, "directory": field,
            "files": dict.fromkeys(filenames, hashlib.sha256(content).hexdigest()),
        }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return load_asr_model_packs(path, models_root=tmp_path)


def _wav(tmp_path: Path, rate: int = 16000) -> Path:
    path = tmp_path / "input.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0\0" * rate)
    return path


def test_local_whisperx_preserves_text_and_only_valid_word_timestamps(tmp_path: Path):
    packs = _packs(tmp_path)
    loads = []

    class Runtime:
        def recognize(self, path):
            return {"segments": [
                {"start": 0, "end": 1, "text": "  Да, вопрос? ", "words": [
                    {"word": "Да,", "start": 0.1, "end": 0.3},
                    {"word": "вопрос?"},
                    {"word": "invalid", "start": 2, "end": 3},
                ]},
                {"start": 0, "end": 0.2, "text": "  "},
                {"start": 1, "end": 2, "text": "Ответ.", "words": []},
            ]}

    def loader():
        loads.append(True)
        return Runtime()

    adapter = OfflineWhisperXAdapter(packs, models_root=tmp_path, loader=loader)
    adapter.preflight()
    recognition = adapter.transcribe(_wav(tmp_path))
    assert len(loads) == 1
    assert recognition.language == "ru"
    assert [segment.text for segment in recognition.segments] == ["Да, вопрос?", "Ответ."]
    assert recognition.segments[0].words[0].start_ms == 100
    assert len(recognition.segments[0].words) == 1
    assert recognition.segments[1].word_timing_status == "unavailable"


def test_tampered_pack_fails_before_native_runtime(tmp_path: Path):
    packs = _packs(tmp_path)
    (tmp_path / "alignment" / "vocab.json").write_text("tampered")
    adapter = OfflineWhisperXAdapter(packs, models_root=tmp_path,
                                    loader=lambda: pytest.fail("runtime must not load"))
    with pytest.raises(PackVerificationError, match="сумма"):
        adapter.preflight()


def test_factory_selects_candidate_without_importing_optional_runtime(tmp_path: Path):
    adapter = create_asr_adapter(_packs(tmp_path), models_root=tmp_path)
    assert isinstance(adapter, OfflineWhisperXAdapter)


def test_unlisted_optional_weights_cannot_override_verified_alignment(tmp_path: Path):
    packs = _packs(tmp_path)
    (tmp_path / "alignment" / "model.safetensors").write_bytes(b"unverified alternate weights")
    adapter = OfflineWhisperXAdapter(packs, models_root=tmp_path,
                                    loader=lambda: pytest.fail("runtime must not load"))
    with pytest.raises(PackVerificationError, match="вне манифеста"):
        adapter.preflight()


def test_non_normalized_audio_fails_before_native_runtime(tmp_path: Path):
    adapter = OfflineWhisperXAdapter(_packs(tmp_path), models_root=tmp_path,
                                    loader=lambda: pytest.fail("runtime must not load"))
    with pytest.raises(AsrRuntimeError):
        adapter.transcribe(_wav(tmp_path, rate=48000))


@pytest.mark.parametrize("options", [
    {"vad_onset": float("nan")}, {"vad_offset": True}, {"chunk_size": 31},
    {"chunk_size": 0}, {"download": True},
])
def test_manifest_rejects_unsafe_vad_options(tmp_path: Path, options):
    _packs(tmp_path)
    path = tmp_path / "manifest.json"
    raw = json.loads(path.read_text())
    raw["vad_options"] = options
    path.write_text(json.dumps(raw))
    with pytest.raises(ModelPackManifestError):
        load_asr_model_packs(path, models_root=tmp_path)


def test_whisperx_requires_explicit_local_alignment_pack(tmp_path: Path):
    _packs(tmp_path)
    path = tmp_path / "manifest.json"
    raw = json.loads(path.read_text())
    del raw["alignment"]
    path.write_text(json.dumps(raw))
    with pytest.raises(ModelPackManifestError, match="alignment"):
        load_asr_model_packs(path, models_root=tmp_path)
