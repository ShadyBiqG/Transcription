"""Administrative model inventory; never includes recording data or server paths."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from ..config import Settings
from ..diarization.sherpa import DiarizationParameters
from .model_packs import AsrModelPacks, ModelPackManifestError, load_asr_model_packs


def processing_inventory(
    settings: Settings, *, asr_ready: bool, voice_ready: bool,
    packs: AsrModelPacks | None = None,
) -> dict:
    packages = {}
    for name in ("onnx-asr", "whisperx", "faster-whisper", "ctranslate2", "torch", "pyannote.audio",
                 "sherpa-onnx", "zeusdb-vector-database"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    result = {
        "active_profile": None, "profiles": [], "packages": packages, "packs": [],
        "runtime": {
            "requested_device": settings.asr_device,
            "requested_compute_type": settings.asr_compute_type,
            "batch_size": settings.asr_batch_size, "threads": settings.asr_threads,
            "downloads_allowed": False,
        },
        "vad": None,
        "diarization": {
            "num_speakers": DiarizationParameters().num_speakers,
            "clustering_threshold": DiarizationParameters().clustering_threshold,
            "window_shift_ratio": DiarizationParameters().window_shift_ratio,
            "text_preview_before_diarization": True,
        },
    }
    if settings.models_dir is None or settings.asr_manifest_path is None:
        return result
    if packs is None:
        try:
            packs = load_asr_model_packs(
                settings.asr_manifest_path, models_root=settings.models_dir,
            )
        except (ModelPackManifestError, OSError):
            result["manifest_status"] = "unavailable"
            return result
    result["manifest_status"] = "loaded"
    result["diarization"]["engine"] = packs.diarization_engine
    if packs.diarization_engine == "community-1":
        result["diarization"] = {
            "engine": "community-1", "device": settings.diarization_device,
            "threads": settings.diarization_threads,
            "num_speakers": settings.diarization_num_speakers,
            "min_speakers": settings.diarization_min_speakers,
            "max_speakers": settings.diarization_max_speakers,
            "assignment_intervals": "exclusive",
            "voice_embedding_engine": "sherpa-wespeaker",
            "text_preview_before_diarization": True,
        }
    if packs.diarization_engine == "nemotron-3":
        result["diarization"] = {
            "engine": "nemotron-3", "device": "cpu", "preset": "v3-offline",
            "threads": None, "num_speakers": None, "max_supported_speakers": 8,
            "assignment_intervals": "derived_exclusive",
            "overlap_evidence": "regular",
            "voice_embedding_engine": "sherpa-wespeaker",
            "text_preview_before_diarization": True,
        }
    result["active_profile"] = packs.profile_id
    result["profiles"] = [{
        "id": packs.profile_id, "engine": packs.engine, "model": packs.asr.model_name,
        "ready": asr_ready, "allowed": True,
    }]
    if packs.engine == "onnx-asr":
        result["runtime"]["effective_device"] = "cpu"
        result["runtime"]["effective_compute_type"] = "onnx-model"
    else:
        result["runtime"]["effective_device"] = settings.asr_device if asr_ready else None
        result["runtime"]["effective_compute_type"] = (
            settings.asr_compute_type if asr_ready else None
        )
    result["vad"] = {
        "model": packs.vad.model_name if packs.vad else None,
        "parameters": {
            "vad_onset": packs.vad_onset, "vad_offset": packs.vad_offset,
            "chunk_size": packs.chunk_size,
        } if packs.engine == "whisperx" else None,
        "parameter_source": "manifest" if packs.engine == "whisperx" else "runtime_defaults",
    }
    for role in ("asr", "vad", "alignment", "tokenizer", "diarization", "community_diarization",
                 "nemotron_diarization"):
        pack = getattr(packs, role)
        if pack is None:
            continue
        result["packs"].append({
            "role": role, "pack_id": pack.pack_id,
            "model": getattr(pack, "model_name", None),
            "verified_at_startup": voice_ready if role == "diarization" else asr_ready,
            "files": [{"name": name, "sha256": digest} for name, digest in pack.files.items()],
        })
    return result
