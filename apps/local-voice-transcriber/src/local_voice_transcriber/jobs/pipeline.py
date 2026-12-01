"""Изолированный extracting-audio -> ASR pipeline для одного job run."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import wave
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol

from ..asr.models import AsrRecognition
from ..diarization import DiarizationInterval
from ..voice.automatic_matching import AutomaticSpeakerGroupMatch
from .media import FfmpegNormalizer
from .models import Job, JobRun, JobStage
from .repository import JobRepository


class AsrAdapter(Protocol):
    def transcribe(self, wav_path: Path) -> AsrRecognition: ...


class SourcePublisher(Protocol):
    """Публикует уже сохранённый source как immutable редакторскую ревизию."""

    def publish(
        self,
        job: Job,
        run: JobRun,
        *,
        diarization_intervals: tuple[DiarizationInterval, ...] = (),
        voice_matches: tuple[AutomaticSpeakerGroupMatch, ...] = (),
        regular_diarization_intervals: tuple[DiarizationInterval, ...] = (),
        normalized_wav_path: Path | None = None,
    ) -> object: ...


class DiarizationAdapter(Protocol):
    """Строго локальный шаг, строящий группы для текущего job run."""

    def diarize(self, wav_path: Path) -> tuple[DiarizationInterval, ...]: ...


class VoiceMatcher(Protocol):
    """Сопоставляет локальные speaker-группы с shared voice directory."""

    def match_groups(
        self,
        *,
        normalized_wav_path: Path,
        intervals: tuple[DiarizationInterval, ...],
    ) -> tuple[AutomaticSpeakerGroupMatch, ...]: ...


class JobCancelled(RuntimeError):
    """Worker увидел явную отмену на безопасной границе стадии."""


class DiarizationEvidenceError(RuntimeError):
    """Diarization evidence is inconsistent or would overwrite a prior run result."""


def _diarization_evidence(
    diarizer: DiarizationAdapter, returned: tuple[DiarizationInterval, ...], run: JobRun,
) -> tuple[tuple[DiarizationInterval, ...], dict[str, object], bool]:
    """Normalizes modern dual-timeline evidence while leaving legacy adapters compatible."""
    has_dual_timeline = hasattr(diarizer, "last_result")
    evidence = getattr(diarizer, "last_result", None)
    snapshot = (run.diagnostics_data or {}).get("packs", {})
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    if has_dual_timeline:
        if evidence is None:
            raise DiarizationEvidenceError("Диаризатор не сохранил evidence текущего запуска")
        regular = tuple(evidence.regular_intervals)
        exclusive = tuple(evidence.exclusive_intervals)
        if exclusive != returned:
            raise DiarizationEvidenceError(
                "Exclusive evidence не соответствует текущему результату"
            )
        # Zeus voice_pack_id identifies the shared embedding namespace, not the
        # Community/Nemotron diarization weights. Keep these namespaces separate.
        adapter_pack_id = getattr(getattr(diarizer, "pack", None), "pack_id", None)
        expected_pack_ids = (snapshot.get("diarization_pack_id"), adapter_pack_id)
        if any(expected and evidence.pack_id != expected for expected in expected_pack_ids):
            raise DiarizationEvidenceError("Evidence относится к другому diarization pack")
        pack_id, engine = evidence.pack_id, evidence.engine
    else:
        regular, exclusive = returned, None
        pack_id, engine = run.voice_pack_id, "sherpa-onnx"
    for timeline in (regular, exclusive or ()):
        if any(not isinstance(interval, DiarizationInterval) for interval in timeline):
            raise DiarizationEvidenceError("Неподдерживаемый интервал diarization evidence")
        if len({interval.interval_id for interval in timeline}) != len(timeline):
            raise DiarizationEvidenceError("Повторяющийся идентификатор diarization evidence")
    payload = {
        "schema_version": 1, "job_run_id": run.id, "pack_id": pack_id, "engine": engine,
        "assignment_timeline": "exclusive" if has_dual_timeline else "regular",
        "regular_intervals": [asdict(interval) for interval in regular],
        "exclusive_intervals": (
            [asdict(interval) for interval in exclusive] if exclusive is not None else None
        ),
        "processing_snapshot": _safe_processing_snapshot(snapshot),
    }
    if evidence is not None:
        policy = getattr(evidence, "exclusive_policy", None)
        clamp_count = getattr(evidence, "boundary_clamp_count", None)
        if policy is not None:
            if not isinstance(policy, str) or not re.fullmatch(r"[a-z0-9_-]{1,128}", policy):
                raise DiarizationEvidenceError("Некорректная exclusive policy")
            payload["exclusive_policy"] = policy
        if clamp_count is not None:
            if not isinstance(clamp_count, int) or isinstance(clamp_count, bool) or clamp_count < 0:
                raise DiarizationEvidenceError("Некорректное число исправленных границ")
            payload["boundary_clamp_count"] = clamp_count
    return regular, payload, has_dual_timeline


def _safe_processing_snapshot(snapshot: dict) -> dict[str, object]:
    """A fixed allowlist prevents technical manifests/paths entering the evidence header."""
    result: dict[str, object] = {}
    for key in (
        "profile_id", "asr_engine", "asr_pack_id", "voice_pack_id", "diarization_engine",
        "diarization_pack_id", "diarization_preset", "diarization_exclusive_policy",
    ):
        value = snapshot.get(key)
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value):
            result[key] = value
    device = snapshot.get("diarization_device")
    if isinstance(device, str) and (device == "cpu" or re.fullmatch(r"cuda(?::\d+)?", device)):
        result["diarization_device"] = device
    raw_config = snapshot.get("processing_config")
    config = raw_config if isinstance(raw_config, dict) else {}
    safe_config = {}
    for key in (
        "batch_size", "threads", "chunk_size", "vad_onset", "vad_offset",
        "diarization_threads", "diarization_num_speakers", "diarization_min_speakers",
        "diarization_max_speakers", "diarization_segmentation_batch_size",
        "diarization_embedding_batch_size",
    ):
        value = config.get(key)
        valid = (
            isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 < value <= 1_000_000_000 and math.isfinite(value)
        )
        safe_config[key] = value if valid else None
    result["processing_config"] = safe_config
    return result


def _persist_diarization_evidence(
    jobs_root: Path, job: Job, run: JobRun, evidence: dict[str, object],
) -> None:
    """Publishes a private, complete JSON artifact; a retry cannot rewrite previous evidence."""
    for identifier in (job.id, run.id):
        if not identifier or identifier in {".", ".."} or any(c in identifier for c in "/\\:"):
            raise DiarizationEvidenceError("Некорректный идентификатор каталога evidence")
    directory = (jobs_root / job.id / "runs" / run.id).resolve()
    try:
        directory.relative_to(jobs_root.resolve())
    except ValueError as error:
        raise DiarizationEvidenceError("Evidence выходит за private jobs root") from error
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / "diarization-evidence.json"
    if destination.is_symlink():
        raise DiarizationEvidenceError("Evidence не может быть символической ссылкой")
    encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
    if destination.exists():
        if destination.read_text(encoding="utf-8") != encoded:
            raise DiarizationEvidenceError(
                "Diarization evidence этого запуска уже сохранён и отличается"
            )
        return
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=directory,
                                prefix=".diarization-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        # One serial dispatcher owns each data root. A completed file becomes visible
        # atomically; interruption before replace leaves no apparently valid evidence.
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class AsrJobProcessor:
    """Не публикует транскрипт: только создаёт immutable ASR source result."""

    def __init__(
        self,
        repository: JobRepository,
        normalizer: FfmpegNormalizer,
        asr: AsrAdapter,
        *,
        jobs_root: Path,
        publisher: SourcePublisher | None = None,
        diarizer: DiarizationAdapter | None = None,
        voice_matcher: VoiceMatcher | None = None,
    ) -> None:
        self._repository = repository
        self._normalizer = normalizer
        self._asr = asr
        self._jobs_root = jobs_root
        self._publisher = publisher
        self._diarizer = diarizer
        self._voice_matcher = voice_matcher

    async def process(
        self, job: Job, run: JobRun, cancellation_requested: Callable[[], bool]
    ) -> None:
        self._raise_if_cancelled(cancellation_requested)
        source = Path(job.source_path)
        normalized = self._jobs_root / job.id / "runs" / run.id / "normalized.wav"
        self._repository.stage_manifest(
            run_id=run.id,
            worker_id=run.lease_owner or "",
            stage=JobStage.EXTRACTING_AUDIO,
            manifest={"normalized_audio": str(normalized.relative_to(self._jobs_root))},
        )
        await asyncio.to_thread(self._normalizer.normalize, source, normalized)
        try:
            with wave.open(str(normalized), "rb") as audio:
                duration_ms = round(audio.getnframes() * 1000 / audio.getframerate())
                if duration_ms >= 0:
                    self._repository.record_audio_duration(
                        run_id=run.id, worker_id=run.lease_owner or "", duration_ms=duration_ms
                    )
        except (OSError, EOFError, ValueError, wave.Error, ZeroDivisionError):
            # Тестовые adapters и старые артефакты могут не содержать валидный PCM WAV.
            pass
        self._raise_if_cancelled(cancellation_requested)
        self._repository.stage_manifest(
            run_id=run.id,
            worker_id=run.lease_owner or "",
            stage=JobStage.ASR,
            manifest={"input": str(normalized.relative_to(self._jobs_root))},
        )
        recognition = await asyncio.to_thread(self._asr.transcribe, normalized)
        self._raise_if_cancelled(cancellation_requested)
        self._repository.store_asr_recognition(run_id=run.id, recognition=recognition)
        diarization_intervals: tuple[DiarizationInterval, ...] = ()
        regular_intervals: tuple[DiarizationInterval, ...] = ()
        has_dual_timeline = False
        if self._diarizer is not None:
            self._repository.stage_manifest(
                run_id=run.id,
                worker_id=run.lease_owner or "",
                stage=JobStage.DIARIZING,
                manifest={"input": str(normalized.relative_to(self._jobs_root))},
            )
            diarization_intervals = await asyncio.to_thread(self._diarizer.diarize, normalized)
            self._raise_if_cancelled(cancellation_requested)
            regular_intervals, evidence, has_dual_timeline = _diarization_evidence(
                self._diarizer, diarization_intervals, run,
            )
            await asyncio.to_thread(
                _persist_diarization_evidence, self._jobs_root, job, run, evidence,
            )
            self._repository.stage_manifest(
                run_id=run.id,
                worker_id=run.lease_owner or "",
                stage=JobStage.DIARIZING,
                manifest={"local_speaker_group_count": len({
                    interval.speaker_group_id for interval in regular_intervals
                })},
            )
        voice_matches: tuple[AutomaticSpeakerGroupMatch, ...] = ()
        if self._voice_matcher is not None and regular_intervals:
            self._repository.stage_manifest(
                run_id=run.id,
                worker_id=run.lease_owner or "",
                stage=JobStage.MATCHING,
                manifest={"speaker_group_count": len({
                    interval.speaker_group_id for interval in regular_intervals
                })},
            )
            voice_matches = await asyncio.to_thread(
                self._voice_matcher.match_groups,
                normalized_wav_path=normalized,
                intervals=regular_intervals,
            )
            self._raise_if_cancelled(cancellation_requested)
            self._repository.stage_manifest(
                run_id=run.id,
                worker_id=run.lease_owner or "",
                stage=JobStage.MATCHING,
                manifest={
                    "decisions": [
                        {
                            "speaker_group_id": match.speaker_group_id,
                            "status": match.decision.status.value,
                            "reason": match.decision.reason,
                            "index_generation_id": match.index_generation_id,
                        }
                        for match in voice_matches
                    ],
                },
            )
        if self._publisher is not None:
            self._repository.stage_manifest(
                run_id=run.id,
                worker_id=run.lease_owner or "",
                stage=JobStage.PUBLISHING,
                manifest={"editor_baseline": "pending"},
            )
            publish_kwargs: dict[str, object] = {
                "diarization_intervals": diarization_intervals,
                "normalized_wav_path": normalized,
            }
            if voice_matches:
                publish_kwargs["voice_matches"] = voice_matches
            if has_dual_timeline:
                publish_kwargs["regular_diarization_intervals"] = regular_intervals
            await asyncio.to_thread(self._publisher.publish, job, run, **publish_kwargs)
        self._repository.stage_manifest(
            run_id=run.id,
            worker_id=run.lease_owner or "",
            stage=JobStage.PUBLISHING if self._publisher is not None else JobStage.ASR,
            manifest={
                "source_records_saved": True,
                "segment_count": len(recognition.segments),
                "diarization_interval_count": len(diarization_intervals),
                "regular_diarization_interval_count": len(regular_intervals),
                "local_speaker_group_count": len({
                    interval.speaker_group_id for interval in regular_intervals
                }),
                "voice_match_group_count": len(voice_matches),
                "editor_baseline": self._publisher is not None,
            },
        )

    @staticmethod
    def _raise_if_cancelled(cancellation_requested: Callable[[], bool]) -> None:
        if cancellation_requested():
            raise JobCancelled("Задание отменено владельцем")
