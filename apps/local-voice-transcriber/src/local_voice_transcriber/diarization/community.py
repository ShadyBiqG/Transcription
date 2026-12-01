"""Community-1 from complete checked local bundles; its embeddings never enter ZeusDB."""

from __future__ import annotations

import copy
import math
import os
import wave
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..asr.adapter import LocalModelPack, OfflineAsrAdapter, PackVerificationError
from .models import DiarizationInterval
from .sherpa import DiarizationPackVerificationError, DiarizationRuntimeError

_REQUIRED_FILES = {
    "config.yaml",
    "segmentation/pytorch_model.bin",
    "embedding/pytorch_model.bin",
    "plda/plda.npz",
    "plda/xvec_transform.npz",
}


@dataclass(frozen=True, slots=True)
class CommunityDiarizationParameters:
    device: str = "cpu"
    threads: int = 4
    segmentation_batch_size: int = 8
    embedding_batch_size: int = 8
    num_speakers: int | None = None
    min_speakers: int | None = None
    max_speakers: int | None = None

    def __post_init__(self) -> None:
        if self.device not in {"cpu", "cuda"}:
            raise ValueError("Community-1 device должен быть cpu или cuda")
        for value in (self.threads, self.segmentation_batch_size, self.embedding_batch_size):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("Число потоков и batch size должны быть положительными целыми")
        for value in (self.num_speakers, self.min_speakers, self.max_speakers):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 1
            ):
                raise ValueError("Число спикеров должно быть положительным целым")
        if self.min_speakers and self.max_speakers and self.min_speakers > self.max_speakers:
            raise ValueError("min_speakers превышает max_speakers")
        if self.num_speakers is not None and (
            (self.min_speakers and self.num_speakers < self.min_speakers)
            or (self.max_speakers and self.num_speakers > self.max_speakers)
        ):
            raise ValueError("num_speakers находится вне заданного диапазона")


@dataclass(frozen=True, slots=True)
class CommunityDiarizationEvidence:
    pack_id: str
    regular_intervals: tuple[DiarizationInterval, ...]
    exclusive_intervals: tuple[DiarizationInterval, ...]
    engine: str = "community-1"


def local_pipeline_config(
    raw: Mapping[str, Any], directory: Path, parameters: CommunityDiarizationParameters
) -> dict:
    """Resolve only the approved bundle's local references, never hub identifiers."""
    config = copy.deepcopy(dict(raw))
    if set(config) - {"dependencies", "version", "pipeline", "params"}:
        raise DiarizationPackVerificationError("Неизвестные поля Community-1 config")
    pipeline = config.get("pipeline")
    if (
        not isinstance(pipeline, dict)
        or pipeline.get("name") != ("pyannote.audio.pipelines.SpeakerDiarization")
        or set(pipeline) - {"name", "params"}
    ):
        raise DiarizationPackVerificationError("Разрешён только локальный Community-1 pipeline")
    params = pipeline.get("params")
    allowed = {
        "legacy",
        "segmentation",
        "segmentation_step",
        "embedding",
        "embedding_exclude_overlap",
        "plda",
        "clustering",
        "embedding_batch_size",
        "segmentation_batch_size",
        "der_variant",
    }
    if not isinstance(params, dict) or set(params) - allowed:
        raise DiarizationPackVerificationError("Неизвестные параметры Community-1 pipeline")
    for field in ("segmentation", "embedding", "plda"):
        if params.get(field) != f"$model/{field}":
            raise DiarizationPackVerificationError(
                "Community-1 требует только локальные model refs"
            )
        params[field] = {"checkpoint": str(directory), "subfolder": field, "token": False}
    if params.get("clustering", "VBxClustering") != "VBxClustering" or params.get("legacy", False):
        raise DiarizationPackVerificationError("Требуется Community-1 VBx pipeline")
    params["segmentation_batch_size"] = parameters.segmentation_batch_size
    params["embedding_batch_size"] = parameters.embedding_batch_size
    return config


class CommunityDiarizationAdapter:
    def __init__(
        self,
        pack: LocalModelPack,
        *,
        models_root: Path,
        audio_root: Path,
        parameters: CommunityDiarizationParameters | None = None,
        loader: Callable[[LocalModelPack, CommunityDiarizationParameters], Any] | None = None,
        progress_callback: Callable[[str, int | None, int | None], None] | None = None,
    ):
        self.pack = pack
        self._models_root, self._audio_root = models_root, audio_root
        self.parameters = parameters or CommunityDiarizationParameters()
        self._loader = loader or _load_local_pipeline
        self._pipeline = None
        self._progress_callback = progress_callback
        self.last_result: CommunityDiarizationEvidence | None = None

    def verify_pack(self) -> None:
        try:
            OfflineAsrAdapter(
                self.pack, models_root=self._models_root, language="ru"
            ).verify_packs()
            if self.pack.model_name != "pyannote/speaker-diarization-community-1":
                raise PackVerificationError("Неизвестная модель Community-1")
            discovered = {
                path.relative_to(self.pack.directory).as_posix()
                for path in self.pack.directory.rglob("*")
                if path.is_file()
            }
            if discovered != set(self.pack.files) or not _REQUIRED_FILES.issubset(self.pack.files):
                raise PackVerificationError("Неполный либо неучтённый набор файлов Community-1")
        except (OSError, ValueError, PackVerificationError) as error:
            raise DiarizationPackVerificationError(
                "Локальный Community-1 pack не прошёл проверку"
            ) from error

    def preflight(self) -> None:
        self.verify_pack()
        try:
            self._pipeline = self._loader(self.pack, self.parameters)
            if self._pipeline is None:
                raise ValueError("Pipeline unavailable")
        except DiarizationPackVerificationError:
            raise
        except Exception as error:
            raise DiarizationRuntimeError("Локальный Community-1 runtime не загрузился") from error

    def diarize(self, wav_path: Path) -> tuple[DiarizationInterval, ...]:
        self.last_result = None
        self.verify_pack()
        try:
            wav = wav_path.resolve(strict=True)
            wav.relative_to(self._audio_root.resolve(strict=True))
            if str(wav).startswith("\\\\") or wav.suffix.lower() != ".wav":
                raise ValueError("Only private local WAV is accepted")
            with wave.open(str(wav), "rb") as audio:
                if (
                    audio.getframerate(),
                    audio.getnchannels(),
                    audio.getsampwidth(),
                    audio.getcomptype(),
                ) != (16000, 1, 2, "NONE"):
                    raise ValueError("Expected PCM16 mono 16kHz")
                samples = audio.readframes(audio.getnframes())
            if self._pipeline is None:
                self.preflight()
            result = self._recognize(samples)
            regular = _annotation_intervals(result.speaker_diarization, "regular")
            exclusive = _annotation_intervals(result.exclusive_speaker_diarization, "exclusive")
            if any(
                left.end_ms > right.start_ms
                for left, right in zip(exclusive, exclusive[1:], strict=False)
            ):
                raise ValueError("Exclusive diarization contains overlapping turns")
            self.last_result = CommunityDiarizationEvidence(self.pack.pack_id, regular, exclusive)
            return exclusive
        except DiarizationRuntimeError:
            raise
        except Exception as error:
            raise DiarizationRuntimeError(
                "Локальная Community-1 диаризация завершилась ошибкой"
            ) from error

    def _recognize(self, samples: bytes):
        import numpy as np
        import torch

        waveform = torch.from_numpy(np.frombuffer(samples, dtype="<i2").copy()).float() / 32768
        options = {
            name: getattr(self.parameters, name)
            for name in (
                "num_speakers",
                "min_speakers",
                "max_speakers",
            )
            if getattr(self.parameters, name) is not None
        }
        if self._progress_callback is not None:

            def hook(step_name, step_artifact, file=None, total=None, completed=None):
                self._progress_callback(str(step_name), completed, total)

            options["hook"] = hook
        return self._pipeline({"waveform": waveform.unsqueeze(0), "sample_rate": 16000}, **options)


def _annotation_intervals(annotation, kind: str) -> tuple[DiarizationInterval, ...]:
    intervals = []
    for index, (turn, _, label) in enumerate(annotation.itertracks(yield_label=True)):
        first, last = float(turn.start), float(turn.end)
        if not math.isfinite(first) or not math.isfinite(last) or first < 0 or last <= first:
            raise ValueError("Invalid Community-1 interval")
        speaker = str(label).strip()
        intervals.append(
            DiarizationInterval(
                interval_id=f"community-{kind}:{index}",
                start_ms=round(first * 1000),
                end_ms=round(last * 1000),
                raw_speaker_label=speaker,
                speaker_group_id=f"local-speaker:{speaker}",
            )
        )
    return tuple(sorted(intervals, key=lambda item: (item.start_ms, item.end_ms, item.interval_id)))


def _load_local_pipeline(pack: LocalModelPack, parameters: CommunityDiarizationParameters):
    os.environ["PYANNOTE_METRICS_ENABLED"] = "0"
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import torch
    import yaml
    from pyannote.audio import Pipeline

    torch.set_num_threads(parameters.threads)
    raw = yaml.safe_load((pack.directory / "config.yaml").read_text("utf-8"))
    if not isinstance(raw, dict):
        raise DiarizationPackVerificationError("Некорректный Community-1 YAML")
    config = local_pipeline_config(raw, pack.directory, parameters)
    # Passing an actual dictionary avoids implicit repository resolution. Every
    # nested checkpoint is rewritten to the verified bundle before loading.
    pipeline = Pipeline.from_pretrained(config, token=False)
    return pipeline.to(torch.device(parameters.device))
