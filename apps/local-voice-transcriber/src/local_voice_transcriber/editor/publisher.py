"""Публикация immutable ASR source в исходную ревизию редактора."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from ..cleaning import RuleBasedDeletionCleaner, TranscriptCleaner
from ..diarization import DiarizationInterval
from ..jobs.models import Job, JobRun
from ..jobs.repository import JobRepository
from ..voice.automatic_matching import AutomaticSpeakerGroupMatch
from ..voice.models import VoiceMatchStatus
from .models import GroupSnapshot, SourceSegmentSnapshot, TranscriptRevision
from .repository import EditorRepository
from .speech import SpeechEvidence, quiet_pcm_spans
from .word_projection import AlignedSourceWord, project_word_utterances


class AsrBaselinePublisher:
    """Создаёт baseline только из immutable ASR и не меняет raw source."""

    def __init__(
        self,
        jobs: JobRepository,
        editor: EditorRepository,
        *,
        active_profile_label: Callable[[str], str | None] | None = None,
        cleaner: TranscriptCleaner | None = None,
    ) -> None:
        self._jobs = jobs
        self._editor = editor
        self._active_profile_label = active_profile_label
        self._cleaner = cleaner or RuleBasedDeletionCleaner()

    def publish(
        self,
        job: Job,
        run: JobRun,
        *,
        diarization_intervals: tuple[DiarizationInterval, ...] = (),
        voice_matches: tuple[AutomaticSpeakerGroupMatch, ...] = (),
        regular_diarization_intervals: tuple[DiarizationInterval, ...] = (),
        normalized_wav_path: Path | None = None,
    ) -> TranscriptRevision:
        """Публикует baseline из ASR, групп диаризации и безопасных auto-assignment."""

        source_rows = self._jobs.source_segments(run.id)
        words_by_segment: dict[str, list[AlignedSourceWord]] = {}
        for row in self._jobs.source_words(run.id):
            words_by_segment.setdefault(str(row["asr_segment_id"]), []).append(AlignedSourceWord(
                ordinal=int(row["ordinal"]), text=str(row["text"]),
                start_ms=int(row["start_ms"]), end_ms=int(row["end_ms"]),
            ))
        evidence = SpeechEvidence(
            diarization_intervals, regular_diarization_intervals,
            quiet_pcm_spans(normalized_wav_path) if normalized_wav_path is not None else (),
        )
        projected: list[SourceSegmentSnapshot] = []
        for row in source_rows:
            fragments = project_word_utterances(
                raw_asr_segment_id=str(row["id"]), text=str(row["raw_text"]),
                start_ms=int(row["start_ms"]), end_ms=int(row["end_ms"]),
                words=tuple(words_by_segment.get(str(row["id"]), ())),
                speech_evidence=evidence,
            )
            for fragment in fragments:
                if fragment.assignment_method != "no_speech" and fragment.text.strip():
                    projected.append(replace(fragment, ordinal=len(projected)))
        source_segments = tuple(projected)
        group_order = tuple(dict.fromkeys(
            interval.speaker_group_id
            for interval in (*diarization_intervals, *regular_diarization_intervals)
        ))
        matches_by_group = {item.speaker_group_id: item for item in voice_matches}
        groups = tuple(
            self._group_snapshot(
                group_id=group_id,
                generic_label=f"Спикер {index}",
                match=matches_by_group.get(group_id),
            )
            for index, group_id in enumerate(group_order, start=1)
        )
        baseline = self._editor.create_baseline(
            owner_id=job.owner_id,
            job_id=job.id,
            job_run_id=run.id,
            groups=groups,
            source_segments=source_segments,
        )
        return self._editor.create_clean_draft(
            owner_id=job.owner_id,
            job_id=job.id,
            cleaner=self._cleaner,
            baseline_revision_id=baseline.info.id,
        ).revision

    def _group_snapshot(
        self,
        *,
        group_id: str,
        generic_label: str,
        match: AutomaticSpeakerGroupMatch | None,
    ) -> GroupSnapshot:
        """Проецирует auto-assignment в подпись без раскрытия технических данных."""

        if match is None:
            return GroupSnapshot(
                speaker_group_id=group_id,
                label_snapshot=generic_label,
                profile_id=None,
                assignment_status="unknown",
                provenance="diarization",
            )
        return GroupSnapshot(
            speaker_group_id=group_id,
            label_snapshot=self._label_for_match(match, fallback=generic_label),
            profile_id=match.profile_id,
            assignment_status=match.decision.status.value,
            provenance=match.provenance.value,
        )

    def _label_for_match(self, match: AutomaticSpeakerGroupMatch, *, fallback: str) -> str:
        """Возвращает только каноническое имя активного auto-assignment.

        Сбой directory не должен срывать публикацию личной транскрипции и не
        может превратить технический ``profile_id`` в пользовательскую подпись.
        """

        if (
            match.decision.status is not VoiceMatchStatus.AUTO_ASSIGNED
            or not match.profile_id
            or self._active_profile_label is None
        ):
            return fallback
        try:
            label = self._active_profile_label(match.profile_id)
        except Exception:
            return fallback
        clean_label = " ".join(label.split()) if label else ""
        return clean_label or fallback
