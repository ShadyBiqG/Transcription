"""Checked native CPU Nemotron 3 diarization, isolated from the Python ASR runtime."""

from __future__ import annotations

import json
import math
import os
import subprocess
import wave
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from ..asr.adapter import LocalModelPack, OfflineAsrAdapter, PackVerificationError
from .models import DiarizationInterval
from .sherpa import DiarizationPackVerificationError, DiarizationRuntimeError

MODEL_FILE = "model.gguf"
EXECUTABLE = "runtime/bin/nemo-speech.exe"
REQUIRED_DLLS = {
    "concrt140.dll",
    "ggml-base.dll",
    "ggml-cpu.dll",
    "ggml.dll",
    "llama.dll",
    "msvcp140_1.dll",
    "msvcp140_2.dll",
    "msvcp140_atomic_wait.dll",
    "msvcp140_codecvt_ids.dll",
    "msvcp140.dll",
    "nemo_speech_asr_c.dll",
    "nemo_speech_asr.dll",
    "nemo_speech_nmt_c.dll",
    "nemo_speech_nmt.dll",
    "nemo_speech_tts.dll",
    "vcomp140.dll",
    "vcruntime140_1.dll",
    "vcruntime140.dll",
}


@dataclass(frozen=True, slots=True)
class NemotronDiarizationParameters:
    device: str = "cpu"
    preset: str = "v3-offline"
    timeout_seconds: int = 1800

    def __post_init__(self) -> None:
        if self.device != "cpu":
            raise ValueError("Этот закреплённый Nemotron pack поддерживает только CPU")
        if self.preset not in {"v3-offline", "v3-streaming"}:
            raise ValueError("Разрешён только stateful V3 preset")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, int)
            or self.timeout_seconds < 1
        ):
            raise ValueError("Таймаут должен быть положительным целым числом секунд")


@dataclass(frozen=True, slots=True)
class NemotronDiarizationEvidence:
    pack_id: str
    regular_intervals: tuple[DiarizationInterval, ...]
    exclusive_intervals: tuple[DiarizationInterval, ...]
    engine: str = "nemotron-3"
    exclusive_policy: str = "derived_earliest_active_turn_then_label"
    boundary_clamp_count: int = 0


def _native_environment() -> dict[str, str]:
    # Do not inherit implicit indexed models, endpoints, credentials or device
    # overrides. The only requested model is an absolute checked local GGUF.
    removed = {"HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HUGGINGFACE_ACCESS_TOKEN"}
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("NEMO_SPEECH_") and key.upper() not in removed
    }
    environment.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", NO_COLOR="1")
    return environment


class NemotronDiarizationAdapter:
    def __init__(
        self,
        pack: LocalModelPack,
        *,
        models_root: Path,
        audio_root: Path,
        parameters: NemotronDiarizationParameters | None = None,
        runner: Callable[..., subprocess.CompletedProcess] | None = None,
    ):
        self.pack = pack
        self._models_root, self._audio_root = models_root, audio_root
        self.parameters = parameters or NemotronDiarizationParameters()
        self._runner = runner or subprocess.run
        self.last_result: NemotronDiarizationEvidence | None = None

    def verify_pack(self) -> None:
        try:
            OfflineAsrAdapter(
                self.pack, models_root=self._models_root, language="ru"
            ).verify_packs()
            required = {MODEL_FILE, EXECUTABLE, *(f"runtime/bin/{name}" for name in REQUIRED_DLLS)}
            discovered = {
                path.relative_to(self.pack.directory).as_posix()
                for path in self.pack.directory.rglob("*")
                if path.is_file()
            }
            if (
                self.pack.model_name != "nvidia/Nemotron-3-Diarization"
                or discovered != set(self.pack.files)
                or not required.issubset(self.pack.files)
            ):
                raise PackVerificationError("Неполный или неучтённый Nemotron runtime bundle")
        except (OSError, ValueError, PackVerificationError) as error:
            raise DiarizationPackVerificationError(
                "Локальный Nemotron pack не прошёл проверку"
            ) from error

    def _run(self, arguments: list[str], *, timeout: int):
        executable = (self.pack.directory / EXECUTABLE).resolve(strict=True)
        return self._runner(
            [str(executable), *arguments],
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(executable.parent),
            env=_native_environment(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def preflight(self) -> None:
        self.verify_pack()
        try:
            result = self._run(["--version"], timeout=min(30, self.parameters.timeout_seconds))
            if result.returncode != 0 or result.stdout.strip() != "nemo-speech 0.2.0":
                raise ValueError("Unexpected vendor runtime version")
        except Exception as error:
            raise DiarizationRuntimeError("Локальный Nemotron runtime не запускается") from error

    def diarize(self, wav_path: Path) -> tuple[DiarizationInterval, ...]:
        self.last_result = None
        self.verify_pack()
        try:
            source = wav_path.resolve(strict=True)
            source.relative_to(self._audio_root.resolve(strict=True))
            if str(source).startswith("\\\\") or source.suffix.lower() != ".wav":
                raise ValueError("A private local WAV is required")
            with wave.open(str(source), "rb") as audio:
                if (
                    audio.getframerate(),
                    audio.getnchannels(),
                    audio.getsampwidth(),
                    audio.getcomptype(),
                ) != (16000, 1, 2, "NONE"):
                    raise ValueError("Expected PCM16 mono 16kHz")
                duration_ms = round(audio.getnframes() * 1000 / 16000)
            model = (self.pack.directory / MODEL_FILE).resolve(strict=True)
            result = self._run(
                [
                    "diarize",
                    str(source),
                    "--model",
                    str(model),
                    "--device",
                    "cpu",
                    "--preset",
                    self.parameters.preset,
                    "--format",
                    "json",
                ],
                timeout=self.parameters.timeout_seconds,
            )
            if result.returncode != 0:
                raise ValueError("Native diarization failed")
            payload = json.loads(result.stdout)
            regular, clamped = parse_native_segments(payload, duration_ms=duration_ms)
            exclusive = exclusive_projection(regular)
            self.last_result = NemotronDiarizationEvidence(
                self.pack.pack_id,
                regular,
                exclusive,
                boundary_clamp_count=clamped,
            )
            return exclusive
        except Exception as error:
            # Never fall back to another engine or expose CLI stderr/private paths.
            raise DiarizationRuntimeError(
                "Локальная Nemotron диаризация завершилась ошибкой"
            ) from error


def parse_native_segments(payload: Mapping, *, duration_ms: int):
    if not isinstance(payload, dict) or not isinstance(payload.get("segments"), list):
        raise ValueError("Native diarization did not return a segment list")
    intervals, clamped = [], 0
    for index, row in enumerate(payload["segments"]):
        if not isinstance(row, dict):
            raise ValueError("Invalid native interval")
        first, last, speaker = row.get("start"), row.get("end"), row.get("speaker")
        if (
            any(
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                for value in (first, last)
            )
            or last <= first
            or isinstance(speaker, bool)
            or not isinstance(speaker, int)
            or not 1 <= speaker <= 8
        ):
            raise ValueError("Invalid native timing or speaker slot")
        raw_start, raw_end = round(first * 1000), round(last * 1000)
        start, end = max(0, min(raw_start, duration_ms)), max(0, min(raw_end, duration_ms))
        clamped += int((start, end) != (raw_start, raw_end))
        if end <= start:
            continue
        intervals.append(
            DiarizationInterval(
                interval_id=f"nemotron-regular:{index}",
                start_ms=start,
                end_ms=end,
                raw_speaker_label=f"SPEAKER_{speaker:02d}",
                speaker_group_id=f"local-speaker:nemotron:{speaker}",
            )
        )
    return tuple(
        sorted(intervals, key=lambda item: (item.start_ms, item.end_ms, item.interval_id))
    ), clamped


def exclusive_projection(
    intervals: tuple[DiarizationInterval, ...],
) -> tuple[DiarizationInterval, ...]:
    """A deterministic projection, NOT a native confidence estimate or overlap truth.

    Retain regular intervals for review. At overlap, the earliest active turn
    wins, with speaker label as a deterministic tie-breaker. No silence is filled.
    """
    boundaries = sorted(
        {boundary for item in intervals for boundary in (item.start_ms, item.end_ms)}
    )
    pieces = []
    for start, end in zip(boundaries, boundaries[1:], strict=False):
        active = [item for item in intervals if item.start_ms <= start < item.end_ms]
        if not active:
            continue
        winner = min(
            active, key=lambda item: (item.start_ms, item.speaker_group_id, item.interval_id)
        )
        if pieces and pieces[-1][1] == start and pieces[-1][2] == winner.speaker_group_id:
            previous = pieces[-1]
            pieces[-1] = (previous[0], end, previous[2], previous[3])
        else:
            pieces.append((start, end, winner.speaker_group_id, winner.raw_speaker_label))
    return tuple(
        DiarizationInterval(
            interval_id=f"nemotron-exclusive:{index}",
            start_ms=start,
            end_ms=end,
            speaker_group_id=group,
            raw_speaker_label=label,
        )
        for index, (start, end, group, label) in enumerate(pieces)
    )
