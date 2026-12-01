from __future__ import annotations

import hashlib
import importlib.util
import json
import urllib.request
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_voice_transcriber.asr import LocalModelPack
from local_voice_transcriber.diarization import (
    CommunityDiarizationAdapter,
    CommunityDiarizationParameters,
    DiarizationPackVerificationError,
    DiarizationRuntimeError,
)
from local_voice_transcriber.diarization.community import local_pipeline_config
from local_voice_transcriber.runtime import load_asr_model_packs

APP = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location(
    "community_delivery", APP / "deploy/install-community-models.py"
)
delivery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(delivery)


def make_pack(tmp_path):
    directory = tmp_path / "models" / "community"
    directory.mkdir(parents=True)
    files = {}
    for name in delivery.REQUIRED:
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"pinned {name}", "utf-8")
        files[name] = hashlib.sha256(target.read_bytes()).hexdigest()
    return LocalModelPack("community-test", delivery.REPOSITORY, directory, files)


def make_wav(tmp_path):
    path = tmp_path / "audio" / "sample.wav"
    path.parent.mkdir(parents=True)
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 48000)
    return path


class Annotation:
    def __init__(self, turns):
        self.turns = turns

    def itertracks(self, *, yield_label):
        assert yield_label
        return iter(
            (SimpleNamespace(start=start, end=end), index, speaker)
            for index, (start, end, speaker) in enumerate(self.turns)
        )


def test_exclusive_output_keeps_regular_evidence_and_original_voice_labels(tmp_path, monkeypatch):
    pack, wav = make_pack(tmp_path), make_wav(tmp_path)
    adapter = CommunityDiarizationAdapter(
        pack, models_root=tmp_path / "models", audio_root=wav.parent, loader=lambda *args: object()
    )
    result = SimpleNamespace(
        speaker_diarization=Annotation([(0, 2, "A"), (1, 3, "B")]),
        exclusive_speaker_diarization=Annotation([(0, 1.5, "A"), (1.5, 3, "B")]),
    )
    monkeypatch.setattr(adapter, "_recognize", lambda samples: result)
    exclusive = adapter.diarize(wav)
    assert [(item.start_ms, item.end_ms) for item in exclusive] == [(0, 1500), (1500, 3000)]
    assert adapter.last_result.exclusive_intervals == exclusive
    assert adapter.last_result.regular_intervals[0].end_ms == 2000
    assert adapter.last_result.regular_intervals[1].start_ms == 1000
    assert exclusive[0].speaker_group_id == "local-speaker:A"
    assert not hasattr(adapter.last_result, "speaker_embeddings")
    # Never leak the previous run's evidence after a failure.
    with pytest.raises(DiarizationRuntimeError):
        adapter.diarize(tmp_path / "outside.wav")
    assert adapter.last_result is None


def test_exclusive_output_rejects_overlap(tmp_path, monkeypatch):
    pack, wav = make_pack(tmp_path), make_wav(tmp_path)
    adapter = CommunityDiarizationAdapter(
        pack, models_root=tmp_path / "models", audio_root=wav.parent, loader=lambda *args: object()
    )
    overlapping = Annotation([(0, 2, "A"), (1, 3, "B")])
    monkeypatch.setattr(
        adapter,
        "_recognize",
        lambda samples: SimpleNamespace(
            speaker_diarization=overlapping,
            exclusive_speaker_diarization=overlapping,
        ),
    )
    with pytest.raises(DiarizationRuntimeError):
        adapter.diarize(wav)


def test_adapter_rejects_unlisted_or_corrupt_model_files(tmp_path):
    pack = make_pack(tmp_path)
    adapter = CommunityDiarizationAdapter(
        pack, models_root=tmp_path / "models", audio_root=tmp_path
    )
    (pack.directory / "unverified.bin").write_bytes(b"unverified")
    with pytest.raises(DiarizationPackVerificationError):
        adapter.verify_pack()
    (pack.directory / "unverified.bin").unlink()
    (pack.directory / "embedding/pytorch_model.bin").write_bytes(b"corrupt")
    with pytest.raises(DiarizationPackVerificationError):
        adapter.verify_pack()


def configuration():
    return {
        "dependencies": {"pyannote.audio": "4.0.0"},
        "pipeline": {
            "name": "pyannote.audio.pipelines.SpeakerDiarization",
            "params": {
                "segmentation": "$model/segmentation",
                "embedding": "$model/embedding",
                "plda": "$model/plda",
                "clustering": "VBxClustering",
            },
        },
        "params": {"segmentation": {"min_duration_off": 0.0}},
    }


def test_nested_pipeline_checkpoints_are_local_and_never_receive_hub_tokens(tmp_path):
    raw = configuration()
    config = local_pipeline_config(raw, tmp_path, CommunityDiarizationParameters())
    for name in ("segmentation", "embedding", "plda"):
        assert config["pipeline"]["params"][name] == {
            "checkpoint": str(tmp_path),
            "subfolder": name,
            "token": False,
        }
    assert raw["pipeline"]["params"]["segmentation"] == "$model/segmentation"
    raw["pipeline"]["params"]["embedding"] = "pyannote/remote-repository"
    with pytest.raises(DiarizationPackVerificationError):
        local_pipeline_config(raw, tmp_path, CommunityDiarizationParameters())


@pytest.mark.parametrize(
    "options",
    [
        {"threads": 0},
        {"threads": True},
        {"num_speakers": -1},
        {"min_speakers": 5, "max_speakers": 2},
        {"num_speakers": 3, "max_speakers": 2},
    ],
)
def test_community_parameters_reject_invalid_bounds(options):
    with pytest.raises(ValueError):
        CommunityDiarizationParameters(**options)


def tiny_lock():
    contents = {name: f"pinned:{name}".encode() for name in delivery.REQUIRED}
    files = []
    for name, content in contents.items():
        item = {"path": name, "size": len(content)}
        if name == "config.yaml":
            item["git_blob_sha1"] = hashlib.sha1(
                b"blob " + str(len(content)).encode() + b"\0" + content,
            ).hexdigest()
        else:
            item["sha256"] = hashlib.sha256(content).hexdigest()
        files.append(item)
    return {
        "schema_version": 1,
        "repository": delivery.REPOSITORY,
        "revision": "a" * 40,
        "directory": "community-test",
        "pack_id": "community-test",
        "files": files,
    }, contents


def test_installer_pins_gated_content_and_reuses_bundle_without_prompt(tmp_path, monkeypatch):
    lock, contents = tiny_lock()
    calls = []

    def downloader(url, target):
        calls.append(url)
        name = url.partition("/resolve/")[2].split("/", 1)[1]
        target.write_bytes(contents[name])

    pack = delivery.install_bundle(lock, tmp_path, downloader=downloader)
    assert len(calls) == 5
    assert all(len(value) == 64 for value in pack["files"].values())
    assert "token" not in json.dumps(pack)
    monkeypatch.setattr(delivery.getpass, "getpass", lambda *a: pytest.fail("No credential needed"))
    assert delivery.install_bundle(lock, tmp_path) == pack


def test_installer_rejects_config_blob_substitution_without_publishing(tmp_path):
    lock, contents = tiny_lock()

    def downloader(url, target):
        name = url.partition("/resolve/")[2].split("/", 1)[1]
        content = contents[name]
        target.write_bytes(b"x" * len(content) if name == "config.yaml" else content)

    with pytest.raises(ValueError, match="Git blob"):
        delivery.install_bundle(lock, tmp_path, downloader=downloader)
    assert not (tmp_path / "community-test").exists()


def test_installer_does_not_forward_authorization_to_storage_redirect():
    request = urllib.request.Request(
        "https://huggingface.co/authorized-file", headers={"Authorization": "Bearer never-forward"}
    )
    redirected = delivery.StripCrossHostAuthorization().redirect_request(
        request,
        None,
        302,
        "Found",
        {},
        "https://storage.example.test/signed-file",
    )
    assert redirected.get_header("Authorization") is None
    auth = delivery.HuggingFaceAuthentication("installer-secret")
    assert auth.https_request(redirected).get_header("Authorization") is None


def test_manifest_keeps_voice_extractor_separate_from_community_bundle(tmp_path):
    pack = make_pack(tmp_path)
    manifest = {
        "schema_version": 1,
        "language": "ru",
        "diarization_engine": "community-1",
        "asr": {
            "pack_id": "asr",
            "model_name": "example",
            "directory": "community",
            "files": dict(pack.files),
        },
        "community_diarization": {
            "pack_id": pack.pack_id,
            "model_name": pack.model_name,
            "directory": "community",
            "files": dict(pack.files),
        },
    }
    path = tmp_path / "models/manifest.json"
    path.write_text(json.dumps(manifest), "utf-8")
    loaded = load_asr_model_packs(path, models_root=tmp_path / "models")
    assert loaded.community_diarization.pack_id == pack.pack_id
    assert loaded.diarization is None
