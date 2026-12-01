"""Публикация baseline из immutable ASR и локальной диаризации."""

from __future__ import annotations

import wave
from pathlib import Path

from local_voice_transcriber.asr import AsrRecognition, AsrSegment, AsrWord
from local_voice_transcriber.diarization import DiarizationInterval
from local_voice_transcriber.editor import AsrBaselinePublisher, EditorRepository
from local_voice_transcriber.editor.turns import transcript_turns
from local_voice_transcriber.jobs.repository import JobRepository
from local_voice_transcriber.voice.automatic_matching import AutomaticSpeakerGroupMatch
from local_voice_transcriber.voice.models import (
    DecisionProvenance,
    VoiceMatchDecision,
    VoiceMatchStatus,
)


def test_publisher_creates_local_speaker_groups_without_profile_assignment(tmp_path: Path) -> None:
    jobs_root = tmp_path / "jobs"
    source_path = jobs_root / "job-1" / "source.webm"
    source_path.parent.mkdir(parents=True)
    source_path.write_bytes(b"source")
    jobs = JobRepository(tmp_path / "next.sqlite3")
    editor = EditorRepository(tmp_path / "next.sqlite3")
    jobs.migrate()
    editor.migrate()
    job = jobs.create_job(
        job_id="job-1",
        owner_id="owner-1",
        source_name="source.webm",
        source_path=str(source_path),
    )
    run = jobs.create_run(
        run_id="run-1",
        job_id=job.id,
        request_id="request-1",
        asr_pack_id="asr-local",
        voice_pack_id="voice-local",
    )
    jobs.store_asr_recognition(
        run_id=run.id,
        recognition=AsrRecognition(
            language="ru",
            segments=(
                AsrSegment(
                    start_ms=0,
                    end_ms=1_000,
                    text="Первая реплика",
                    confidence=None,
                    tokens=(),
                    words=(),
                    word_timing_status="unavailable",
                ),
                AsrSegment(
                    start_ms=1_000,
                    end_ms=2_000,
                    text="Вторая реплика",
                    confidence=None,
                    tokens=(),
                    words=(),
                    word_timing_status="unavailable",
                ),
            ),
        ),
    )

    revision = AsrBaselinePublisher(jobs, editor).publish(
        job,
        run,
        diarization_intervals=(
            DiarizationInterval(
                interval_id="speaker-0-first",
                start_ms=0,
                end_ms=1_000,
                raw_speaker_label="0",
                speaker_group_id="local-speaker:0",
            ),
            DiarizationInterval(
                interval_id="speaker-1-second",
                start_ms=1_000,
                end_ms=2_000,
                raw_speaker_label="1",
                speaker_group_id="local-speaker:1",
            ),
        ),
    )

    published_groups = [
        (group.speaker_group_id, group.label_snapshot, group.profile_id)
        for group in revision.groups
    ]
    assert published_groups == [
        ("local-speaker:0", "Спикер 1", None),
        ("local-speaker:1", "Спикер 2", None),
    ]
    assert [
        (segment.primary_group_id, segment.speaker_group_ids, segment.requires_review)
        for segment in revision.segments
    ] == [
        ("local-speaker:0", ("local-speaker:0",), True),
        ("local-speaker:1", ("local-speaker:1",), True),
    ]
    assert all(segment.timing_source == "asr_segment" for segment in revision.segments)
    assert all(segment.assignment_method == "segment_fallback" for segment in revision.segments)


def test_publisher_projects_canonical_name_for_automatic_group_match_without_vector_data(
    tmp_path: Path,
) -> None:
    jobs, editor, job, run = _prepared_job_and_run(tmp_path)
    jobs.store_asr_recognition(
        run_id=run.id,
        recognition=AsrRecognition(
            language="ru",
            segments=(
                AsrSegment(
                    start_ms=0,
                    end_ms=1_000,
                    text="Реплика",
                    confidence=None,
                    tokens=(),
                    words=(),
                    word_timing_status="unavailable",
                ),
            ),
        ),
    )
    decision = VoiceMatchDecision(
        status=VoiceMatchStatus.AUTO_ASSIGNED,
        provenance=DecisionProvenance.AUTOMATIC,
        selected_profile_id="profile-alex",
        candidates=(),
        best_distance=0.1,
        second_distance=None,
        margin=None,
        evidence_count=1,
        coverage=1.0,
        has_overlap=False,
        reason="Пройдены калиброванные условия.",
    )

    revision = AsrBaselinePublisher(
        jobs,
        editor,
        active_profile_label=lambda profile_id: (
            "Алексей Иванов" if profile_id == "profile-alex" else None
        ),
    ).publish(
        job,
        run,
        diarization_intervals=(
            DiarizationInterval(
                interval_id="speaker-0",
                start_ms=0,
                end_ms=1_000,
                raw_speaker_label="0",
                speaker_group_id="local-speaker:0",
            ),
        ),
        voice_matches=(
            AutomaticSpeakerGroupMatch(
                speaker_group_id="local-speaker:0",
                decision=decision,
                profile_id="profile-alex",
                confidence=None,
                provenance=DecisionProvenance.AUTOMATIC,
            ),
        ),
    )

    group = revision.groups[0]
    assert (group.label_snapshot, group.profile_id, group.assignment_status, group.provenance) == (
        "Алексей Иванов",
        "profile-alex",
        "auto_assigned",
        "automatic",
    )


def test_publisher_keeps_generic_label_when_automatic_profile_is_unavailable(
    tmp_path: Path,
) -> None:
    jobs, editor, job, run = _prepared_job_and_run(tmp_path)
    jobs.store_asr_recognition(
        run_id=run.id,
        recognition=AsrRecognition(
            language="ru",
            segments=(
                AsrSegment(
                    start_ms=0,
                    end_ms=1_000,
                    text="Реплика",
                    confidence=None,
                    tokens=(),
                    words=(),
                    word_timing_status="unavailable",
                ),
            ),
        ),
    )
    decision = VoiceMatchDecision(
        status=VoiceMatchStatus.AUTO_ASSIGNED,
        provenance=DecisionProvenance.AUTOMATIC,
        selected_profile_id="profile-missing",
        candidates=(),
        best_distance=0.1,
        second_distance=None,
        margin=None,
        evidence_count=1,
        coverage=1.0,
        has_overlap=False,
        reason="Пройдены калиброванные условия.",
    )

    revision = AsrBaselinePublisher(
        jobs,
        editor,
        active_profile_label=lambda _profile_id: (_ for _ in ()).throw(LookupError()),
    ).publish(
        job,
        run,
        diarization_intervals=(
            DiarizationInterval(
                interval_id="speaker-0",
                start_ms=0,
                end_ms=1_000,
                raw_speaker_label="0",
                speaker_group_id="local-speaker:0",
            ),
        ),
        voice_matches=(
            AutomaticSpeakerGroupMatch(
                speaker_group_id="local-speaker:0",
                decision=decision,
                profile_id="profile-missing",
                confidence=None,
                provenance=DecisionProvenance.AUTOMATIC,
            ),
        ),
    )

    group = revision.groups[0]
    assert group.label_snapshot == "Спикер 1"
    assert group.assignment_status == "auto_assigned"


def _prepared_job_and_run(tmp_path: Path):
    jobs_root = tmp_path / "jobs"
    source_path = jobs_root / "job-1" / "source.webm"
    source_path.parent.mkdir(parents=True)
    source_path.write_bytes(b"source")
    jobs = JobRepository(tmp_path / "next.sqlite3")
    editor = EditorRepository(tmp_path / "next.sqlite3")
    jobs.migrate()
    editor.migrate()
    job = jobs.create_job(
        job_id="job-1",
        owner_id="owner-1",
        source_name="source.webm",
        source_path=str(source_path),
    )
    run = jobs.create_run(
        run_id="run-1",
        job_id=job.id,
        request_id="request-1",
        asr_pack_id="asr-local",
        voice_pack_id="voice-local",
    )
    return jobs, editor, job, run


def test_publisher_omits_confirmed_silence_and_joins_same_voice_across_asr_chunks(tmp_path: Path):
    jobs, editor, job, run = _prepared_job_and_run(tmp_path)
    wav = tmp_path / "normalized.wav"
    with wave.open(str(wav), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        silence = b"\x00\x00" * 4800
        speech = b"\x00\x04" * 8000
        audio.writeframes(silence + speech + silence + speech)
    jobs.store_asr_recognition(run_id=run.id, recognition=AsrRecognition(language="ru", segments=(
        AsrSegment(0, 800, "Шум Продолжим.", None, (), (
            AsrWord("Шум", 0, 250), AsrWord("Продолжим.", 300, 800),
        ), "available"),
        AsrSegment(1100, 1600, "Обсуждение.", None, (), (
            AsrWord("Обсуждение.", 1100, 1600),
        ), "available"),
    )))
    wav_evidence = (DiarizationInterval("a", 0, 1600, "speaker", "a"),)
    revision = AsrBaselinePublisher(jobs, editor).publish(
        job, run, diarization_intervals=wav_evidence, normalized_wav_path=wav,
    )
    assert [segment.ordinal for segment in revision.segments] == [0, 1]
    assert revision.segments[0].source_segment_id.endswith(":u:1")
    assert [segment.speech_spans for segment in revision.segments] == [
        ((300, 800),), ((1100, 1600),),
    ]
    turn, = transcript_turns(revision)
    assert (turn.start_ms, turn.end_ms) == (300, 1600)
    assert [part.text.strip() for part in turn.segments] == ["Продолжим.", "Обсуждение."]
    assert jobs.source_segments(run.id)[0]["raw_text"] == "Шум Продолжим."


def test_word_publication_preserves_raw_source_regular_groups_and_metadata_across_revisions(
    tmp_path: Path,
) -> None:
    jobs, editor, job, run = _prepared_job_and_run(tmp_path)
    text = "  Привет!  Да.\n"
    jobs.store_asr_recognition(run_id=run.id, recognition=AsrRecognition(language="ru", segments=(
        AsrSegment(0, 2000, text, None, (), (
            AsrWord("Привет!", 100, 400), AsrWord("Да.", 1000, 1400),
        ), "available"),
    )))
    raw_before = [dict(row) for row in jobs.source_segments(run.id)]
    words_before = [dict(row) for row in jobs.source_words(run.id)]
    exclusive = (
        DiarizationInterval("a-exclusive", 0, 500, "a", "a"),
        DiarizationInterval("b-exclusive", 900, 2000, "b", "b"),
    )
    regular = (*exclusive, DiarizationInterval("c-overlap", 1100, 1300, "c", "c"))
    publisher = AsrBaselinePublisher(jobs, editor)
    published = publisher.publish(
        job, run, diarization_intervals=exclusive, regular_diarization_intervals=regular,
    )
    assert {group.speaker_group_id for group in published.groups} == {"a", "b", "c"}
    assert [segment.primary_group_id for segment in published.segments] == ["a", None]
    assert [segment.requires_review for segment in published.segments] == [False, True]
    assert "".join(segment.text for segment in published.segments) == text
    assert [(segment.start_ms, segment.end_ms) for segment in published.segments] == [
        (100, 400), (1000, 1400),
    ]
    assert all(segment.timing_source == "word_alignment" for segment in published.segments)
    assert all(segment.assignment_method == "word_overlap" for segment in published.segments)
    assert all(segment.raw_asr_segment_id == str(raw_before[0]["id"])
               for segment in published.segments)
    baseline = editor.get_baseline_revision(owner_id=job.owner_id, job_id=job.id)
    same = publisher.publish(
        job, run, diarization_intervals=exclusive, regular_diarization_intervals=regular,
    )
    assert same.info.id == published.info.id
    edited = editor.create_manual_revision(
        owner_id=job.owner_id, job_id=job.id, expected_current_revision=published.info.number,
        segment_texts={published.segments[0].source_segment_id: "Исправлено!"},
    )
    assert edited.segments[0].char_start == baseline.segments[0].char_start
    assert edited.segments[0].char_end == baseline.segments[0].char_end
    assert edited.segments[0].start_ms == 100
    cleared = editor.assign_segment_speaker(
        owner_id=job.owner_id, job_id=job.id, expected_current_revision=edited.info.number,
        source_segment_id=edited.segments[0].source_segment_id, speaker_group_id=None,
    )
    assert cleared.segments[0].primary_group_id is None
    assert cleared.segments[0].start_ms == 100
    restored = editor.restore_revision(
        owner_id=job.owner_id, job_id=job.id, expected_current_revision=cleared.info.number,
        revision_id=baseline.info.id,
    )
    assert restored.segments == baseline.segments
    assert [dict(row) for row in jobs.source_segments(run.id)] == raw_before
    assert [dict(row) for row in jobs.source_words(run.id)] == words_before
