"""Явное обучение общего голосового профиля из приватной локальной группы."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Request, status
from pydantic import BaseModel, Field

from ..auth import ApiError, CsrfSessionDependency
from ..editor import TranscriptRevision
from ..jobs import Job, JobRepository
from ..voice.index_writer import VoiceIndexWriterError
from ..voice.repository import (
    SampleRevisionChangedError,
    VoiceDirectoryError,
    VoiceProfileNotFoundError,
    VoiceProfileStateError,
)
from ..voice.sample_artifact import VoiceSampleArtifactError

router = APIRouter(
    prefix="/api/v1/jobs/{job_id}/transcript/groups",
    tags=["voice-training"],
)
_MIN_SAMPLE_DURATION_MS = 1_000


class EnrollGroupSampleRequest(BaseModel):
    """Явное действие пользователя: отдать группу как образец её подписи.

    ``profile_id`` оставлен необязательным только для совместимости с ранним
    клиентом. Сервер его не использует: назначение всегда берётся из текущего
    снимка группы владельца.
    """

    profile_id: str | None = Field(default=None, min_length=1, max_length=128)
    source_segment_id: str | None = Field(default=None, min_length=1, max_length=128)
    expected_revision_number: int | None = Field(default=None, ge=1)


def _jobs(request: Request) -> JobRepository:
    return request.app.state.jobs_repository


def _require_owned_job(request: Request, *, job_id: str, owner_id: str) -> Job:
    try:
        return _jobs(request).get_job(job_id, owner_id)
    except KeyError as error:
        raise ApiError(404, "not_found", "Задание не найдено") from error


def _current_revision(request: Request, *, job_id: str, owner_id: str) -> TranscriptRevision:
    try:
        return request.app.state.editor_repository.get_current_revision(
            owner_id=owner_id,
            job_id=job_id,
        )
    except KeyError as error:
        raise ApiError(409, "transcript_unavailable", "Транскрипция ещё не опубликована") from error


def _select_unambiguous_segment(
    request: Request,
    *,
    job: Job,
    revision: TranscriptRevision,
    speaker_group_id: str,
    selected_source_id: str | None = None,
) -> tuple[str, int, int]:
    """Берёт самый длинный однозначный ASR-отрезок группы, а не всю запись."""

    try:
        _jobs(request).get_run_for_job(
            run_id=revision.info.job_run_id, job_id=job.id, owner_id=job.owner_id,
        )
    except KeyError as error:
        raise ApiError(
            409, "transcript_unavailable", "Исходный запуск ревизии недоступен",
        ) from error
    source_rows = {
        str(row["id"]): row
        for row in _jobs(request).source_segments(revision.info.job_run_id)
    }
    candidates: list[tuple[int, int, str, int, int]] = []
    for segment in revision.segments:
        if (
            revision.effective_primary_group_id(segment) != speaker_group_id
            or segment.requires_review
            or len(segment.speaker_group_ids) > 1
            or (selected_source_id is not None and segment.source_segment_id != selected_source_id)
        ):
            continue
        if getattr(segment, "raw_asr_segment_id", None) is not None:
            if getattr(segment, "timing_source", None) != "word_alignment":
                continue
            start_ms, end_ms = segment.start_ms, segment.end_ms
            if start_ms is None or end_ms is None:
                continue
        else:
            row = source_rows.get(segment.source_segment_id)
            if row is None:
                continue
            start_ms, end_ms = int(row["start_ms"]), int(row["end_ms"])
        duration_ms = end_ms - start_ms
        if segment.speech_spans is not None:
            covered = sum(end - start for start, end in segment.speech_spans)
            if covered < duration_ms * 0.7:
                continue
        if duration_ms >= _MIN_SAMPLE_DURATION_MS:
            candidates.append(
                (duration_ms, -segment.ordinal, segment.source_segment_id, start_ms, end_ms)
            )
    if not candidates:
        raise ApiError(
            422,
            "voice_sample_not_available",
            "Для образца нужна однозначная реплика группы длительностью не менее одной секунды",
        )
    _, _, source_segment_id, start_ms, end_ms = max(candidates)
    return source_segment_id, start_ms, end_ms


def _normalized_wav_path(request: Request, *, job: Job, run_id: str) -> Path:
    # The artifact writer enforces containment and PCM format; the caller already
    # checked that this revision's run belongs to the same private job.
    root = request.app.state.settings.data_dir / "jobs"
    try:
        for component in (job.id, run_id):
            candidate = Path(component)
            if component in {"", ".", ".."} or candidate.name != component or candidate.drive:
                raise ValueError("Недопустимый идентификатор")
        directory = (root / job.id).resolve()
        directory.relative_to(root.resolve())
        audio = (directory / "runs" / run_id / "normalized.wav").resolve()
        audio.relative_to(directory)
    except (OSError, RuntimeError, ValueError) as error:
        raise ApiError(422, "voice_sample_invalid", "Исходный WAV недоступен") from error
    return audio


def _translate_error(error: Exception) -> ApiError:
    if isinstance(error, SampleRevisionChangedError):
        return ApiError(409, "revision_conflict", str(error))
    if isinstance(error, VoiceProfileNotFoundError):
        return ApiError(
            409,
            "speaker_identity_unavailable",
            "Подпись говорящего сейчас недоступна",
        )
    if isinstance(error, VoiceProfileStateError):
        return ApiError(
            409,
            "speaker_identity_unavailable",
            "Подпись говорящего сейчас недоступна",
        )
    if isinstance(error, (VoiceSampleArtifactError, VoiceDirectoryError, ValueError)):
        return ApiError(422, "voice_sample_invalid", str(error))
    return ApiError(503, "voice_sample_unavailable", "Не удалось подготовить голосовой образец")


@router.post(
    "/{speaker_group_id}/samples",
    status_code=status.HTTP_202_ACCEPTED,
)
def enroll_group_sample(
    request: Request,
    job_id: str,
    speaker_group_id: str,
    payload: EnrollGroupSampleRequest,
    session: CsrfSessionDependency,
) -> dict[str, object]:
    """Создаёт образец только по явному действию владельца транскрипции.

    Исправление группы и добавление образца разделены: первый сценарий меняет
    editor revision, второй создаёт из однозначной реплики protected WAV и
    ставит durable outbox-операцию для общего ZeusDB индекса.
    """

    if (
        not request.app.state.voice_diarization_ready
        or request.app.state.voice_pack_id is None
        or request.app.state.voice_sample_artifact_writer is None
        or request.app.state.voice_index_writer is None
    ):
        raise ApiError(
            503,
            "voice_pack_unavailable",
            "Локальный voice pack или общий индекс ещё не прошёл проверку готовности",
        )
    job = _require_owned_job(request, job_id=job_id, owner_id=session.user_id)
    revision = _current_revision(request, job_id=job.id, owner_id=session.user_id)
    if (payload.expected_revision_number is not None
            and revision.info.number != payload.expected_revision_number):
        raise ApiError(
            409, "revision_conflict", "Обновите транскрипцию и прослушайте образец снова",
        )
    group = next(
        (item for item in revision.groups if item.speaker_group_id == speaker_group_id),
        None,
    )
    if group is None:
        raise ApiError(404, "speaker_group_not_found", "Группа говорящего не найдена")
    if group.merged_into_group_id is not None:
        raise ApiError(
            409,
            "speaker_group_merged",
            "Для образца выберите итоговую, а не объединённую группу",
        )
    if group.profile_id is None or group.assignment_status != "confirmed":
        raise ApiError(
            422,
            "speaker_identity_required",
            "Сначала укажите подпись говорящего для этой группы",
        )
    profile_id = group.profile_id
    try:
        request.app.state.voice_directory_service.require_active_profile(profile_id)
    except VoiceDirectoryError as error:
        raise _translate_error(error) from error
    source_segment_id, start_ms, end_ms = _select_unambiguous_segment(
        request,
        job=job,
        revision=revision,
        speaker_group_id=speaker_group_id,
        selected_source_id=payload.source_segment_id,
    )
    sample_id = str(uuid4())
    artifact = None
    try:
        artifact = request.app.state.voice_sample_artifact_writer.create_from_interval(
            _normalized_wav_path(request, job=job, run_id=revision.info.job_run_id),
            start_ms=start_ms,
            end_ms=end_ms,
            artifact_id=sample_id,
        )
        enrollment = request.app.state.voice_directory_service.add_explicit_sample(
            explicit_confirm=True,
            sample_id=sample_id,
            operation_id=str(uuid4()),
            profile_id=profile_id,
            voice_pack_id=request.app.state.voice_pack_id,
            protected_artifact_id=sample_id,
            artifact_content_sha256=artifact.content_sha256,
            protected_path=artifact.protected_path,
            quality=artifact.quality_metadata,
            actor_id=session.user_id,
            source_group_id=speaker_group_id,
            source_interval_id=source_segment_id,
            expected_editor_revision_id=revision.info.id,
        )
    except Exception as error:
        if artifact is not None:
            artifact.artifact_path.unlink(missing_ok=True)
        raise _translate_error(error) from error
    request.app.state.database.add_audit_event(
        actor_id=session.user_id,
        action="speaker_sample_explicitly_enrolled",
        target_type="speaker",
        target_id=profile_id,
    )
    indexing_state = "active"
    try:
        request.app.state.voice_index_writer.reconcile()
        request.app.state.voice_index_reason = None
    except VoiceIndexWriterError:
        indexing_state = "pending"
        request.app.state.voice_index_reason = (
            "Общий голосовой индекс временно недоступен; образец будет повторно обработан."
        )
        request.app.state.database.add_audit_event(
            actor_id=session.user_id,
            action="voice_index_reconciliation_deferred",
            target_type="speaker",
            target_id=profile_id,
        )
    return {
        "sample": {
            "id": enrollment.id,
            "voice_pack_id": enrollment.voice_pack_id,
            "state": enrollment.state,
            "created_at": enrollment.created_at,
        },
        "indexing_state": indexing_state,
    }
