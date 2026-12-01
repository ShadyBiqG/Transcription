from __future__ import annotations

import asyncio
import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_voice_transcriber.asr import AsrRecognition, AsrSegment
from local_voice_transcriber.diarization import DiarizationInterval
from local_voice_transcriber.jobs.media import FfmpegNormalizer, MediaNormalizationError
from local_voice_transcriber.jobs.pipeline import (
    AsrJobProcessor,
    DiarizationEvidenceError,
    JobCancelled,
)
from local_voice_transcriber.jobs.repository import JobRepository
from local_voice_transcriber.voice.automatic_matching import AutomaticSpeakerGroupMatch
from local_voice_transcriber.voice.models import (
    DecisionProvenance,
    VoiceMatchDecision,
    VoiceMatchStatus,
)


class FakeNormalizer:
    def normalize(self, source: Path, destination: Path) -> None:
        assert source.is_file()
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"RIFF")


class ValidWavNormalizer:
    def normalize(self, source: Path, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(destination), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16_000)
            audio.writeframes(b"\x00\x00" * 16_000)


class FakeAsr:
    def transcribe(self, wav_path: Path) -> AsrRecognition:
        assert wav_path.is_file()
        return AsrRecognition(
            language="ru",
            segments=(
                AsrSegment(
                    start_ms=0,
                    end_ms=1000,
                    text="Тест",
                    confidence=None,
                    tokens=(),
                    words=(),
                    word_timing_status="unavailable",
                ),
            ),
        )


class FakePublisher:
    def __init__(self, repository: JobRepository) -> None:
        self._repository = repository
        self.calls: list[tuple[str, str]] = []

    def publish(  # type: ignore[no-untyped-def]
        self,
        job,
        run,
        *,
        diarization_intervals=(),
        voice_matches=(),
        normalized_wav_path=None,
    ) -> None:
        assert self._repository.source_segments(run.id)
        self.calls.append((job.id, run.id))


class FakeDiarizer:
    def __init__(self) -> None:
        self.paths: list[Path] = []

    def diarize(self, wav_path: Path) -> tuple[DiarizationInterval, ...]:
        self.paths.append(wav_path)
        return (
            DiarizationInterval(
                interval_id="interval-1",
                start_ms=0,
                end_ms=1_000,
                raw_speaker_label="0",
                speaker_group_id="local-speaker:0",
            ),
        )


class CapturingPublisher(FakePublisher):
    def __init__(self, repository: JobRepository) -> None:
        super().__init__(repository)
        self.intervals: tuple[DiarizationInterval, ...] = ()
        self.voice_matches: tuple[AutomaticSpeakerGroupMatch, ...] = ()

    def publish(  # type: ignore[no-untyped-def]
        self,
        job,
        run,
        *,
        diarization_intervals=(),
        voice_matches=(),
        normalized_wav_path=None,
    ) -> None:
        self.intervals = tuple(diarization_intervals)
        self.voice_matches = tuple(voice_matches)
        super().publish(
            job,
            run,
            diarization_intervals=diarization_intervals,
            voice_matches=voice_matches,
            normalized_wav_path=normalized_wav_path,
        )


class FakeVoiceMatcher:
    def __init__(self) -> None:
        self.paths: list[Path] = []

    def match_groups(
        self,
        *,
        normalized_wav_path: Path,
        intervals: tuple[DiarizationInterval, ...],
    ) -> tuple[AutomaticSpeakerGroupMatch, ...]:
        self.paths.append(normalized_wav_path)
        assert intervals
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
            reason="Тестовое калиброванное совпадение.",
        )
        return (
            AutomaticSpeakerGroupMatch(
                speaker_group_id=intervals[0].speaker_group_id,
                decision=decision,
                profile_id="profile-alex",
                confidence=None,
                provenance=DecisionProvenance.AUTOMATIC,
            ),
        )


def test_pipeline_persists_immutable_asr_source_after_normalization(tmp_path: Path) -> None:
    repository, jobs_root, job, run = claimed_run(tmp_path)
    processor = AsrJobProcessor(repository, FakeNormalizer(), FakeAsr(), jobs_root=jobs_root)

    asyncio.run(processor.process(job, run, lambda: False))

    source = repository.source_segments(run.id)
    assert len(source) == 1
    assert source[0]["raw_text"] == "Тест"
    assert source[0]["word_timing_status"] == "unavailable"
    assert (jobs_root / job.id / "runs" / run.id / "normalized.wav").is_file()


def test_pipeline_checks_cancel_before_calling_local_tools(tmp_path: Path) -> None:
    repository, jobs_root, job, run = claimed_run(tmp_path)
    processor = AsrJobProcessor(repository, FakeNormalizer(), FakeAsr(), jobs_root=jobs_root)

    with pytest.raises(JobCancelled):
        asyncio.run(processor.process(job, run, lambda: True))

    assert not repository.source_segments(run.id)


def test_pipeline_publishes_editor_baseline_only_after_source_is_immutable(tmp_path: Path) -> None:
    repository, jobs_root, job, run = claimed_run(tmp_path)
    publisher = FakePublisher(repository)
    processor = AsrJobProcessor(
        repository,
        FakeNormalizer(),
        FakeAsr(),
        jobs_root=jobs_root,
        publisher=publisher,
    )

    asyncio.run(processor.process(job, run, lambda: False))

    assert publisher.calls == [(job.id, run.id)]


def test_pipeline_passes_local_diarization_groups_to_publisher(tmp_path: Path) -> None:
    repository, jobs_root, job, run = claimed_run(tmp_path)
    publisher = CapturingPublisher(repository)
    diarizer = FakeDiarizer()
    processor = AsrJobProcessor(
        repository,
        FakeNormalizer(),
        FakeAsr(),
        jobs_root=jobs_root,
        publisher=publisher,
        diarizer=diarizer,
    )

    asyncio.run(processor.process(job, run, lambda: False))

    assert diarizer.paths == [jobs_root / job.id / "runs" / run.id / "normalized.wav"]
    assert [item.speaker_group_id for item in publisher.intervals] == ["local-speaker:0"]
    artifact = jobs_root / job.id / "runs" / run.id / "diarization-evidence.json"
    evidence = json.loads(artifact.read_text())
    assert evidence["assignment_timeline"] == "regular"
    assert evidence["exclusive_intervals"] is None


class DualTimelineDiarizer:
    def __init__(self, engine="community-1", exclusive_policy=None, boundary_clamp_count=None):
        self.engine = engine
        self.exclusive_policy = exclusive_policy
        self.boundary_clamp_count = boundary_clamp_count
        self.regular = (
            DiarizationInterval("regular-a", 0, 1000, "raw-a", "a"),
            DiarizationInterval("overlap-b", 400, 700, "raw-b", "b"),
        )
        self.exclusive = (DiarizationInterval("exclusive-a", 0, 1000, "raw-a", "a"),)
        self.last_result = None

    def diarize(self, wav_path):
        self.last_result = SimpleNamespace(
            engine=self.engine, pack_id="community-local",
            regular_intervals=self.regular, exclusive_intervals=self.exclusive,
            exclusive_policy=self.exclusive_policy, boundary_clamp_count=self.boundary_clamp_count,
        )
        return self.exclusive


class DualTimelinePublisher(FakePublisher):
    def publish(self, job, run, *, diarization_intervals=(),
                regular_diarization_intervals=(), voice_matches=(), normalized_wav_path=None):
        self.exclusive = diarization_intervals
        self.regular = regular_diarization_intervals
        self.voice_matches = voice_matches
        super().publish(job, run, diarization_intervals=diarization_intervals)


class ObservingVoiceMatcher(FakeVoiceMatcher):
    def match_groups(self, *, normalized_wav_path, intervals):
        self.intervals = intervals
        return super().match_groups(normalized_wav_path=normalized_wav_path, intervals=intervals)


def test_dual_timeline_pipeline_keeps_private_regular_overlap_for_matching_and_exclusive_for_text(
    tmp_path: Path,
) -> None:
    repository, jobs_root, job, run = claimed_run(tmp_path, "shared-wespeaker", packs={
        "diarization_pack_id": "community-local", "diarization_engine": "community-1",
        "diarization_device": "cpu", "diarization_preset": "v3-offline",
        "unexpected_path": "C:/private/weights", "processing_config": {
            "diarization_threads": 4, "diarization_num_speakers": 3,
            "weights_path": "C:/private/weights",
        },
    })
    diarizer = DualTimelineDiarizer()
    publisher = DualTimelinePublisher(repository)
    matcher = ObservingVoiceMatcher()
    processor = AsrJobProcessor(
        repository, FakeNormalizer(), FakeAsr(), jobs_root=jobs_root,
        diarizer=diarizer, publisher=publisher, voice_matcher=matcher,
    )
    asyncio.run(processor.process(job, run, lambda: False))

    assert matcher.intervals == diarizer.regular
    assert publisher.regular == diarizer.regular
    assert publisher.exclusive == diarizer.exclusive
    artifact = jobs_root / job.id / "runs" / run.id / "diarization-evidence.json"
    saved = artifact.read_bytes()
    evidence = json.loads(saved)
    assert evidence["assignment_timeline"] == "exclusive"
    assert evidence["engine"] == "community-1"
    assert evidence["pack_id"] == "community-local"
    assert evidence["processing_snapshot"]["diarization_pack_id"] == "community-local"
    assert evidence["processing_snapshot"]["diarization_device"] == "cpu"
    assert evidence["processing_snapshot"]["processing_config"]["diarization_threads"] == 4
    assert "C:/private" not in artifact.read_text()
    assert len(evidence["regular_intervals"]) == 2
    assert len(evidence["exclusive_intervals"]) == 1
    assert evidence["regular_intervals"][1]["raw_speaker_label"] == "raw-b"
    assert str(jobs_root) not in artifact.read_text()
    assert "Тест" not in artifact.read_text()  # Evidence contains no ASR text.
    diagnostics = repository.get_run(run.id).diagnostics_data
    assert diagnostics["stages"]["publishing"]["local_speaker_group_count"] == 2

    # Identical retry is harmless; nondeterministic/new evidence cannot overwrite the original.
    asyncio.run(processor.process(job, run, lambda: False))
    assert artifact.read_bytes() == saved
    diarizer.regular = diarizer.regular[:1]
    with pytest.raises(DiarizationEvidenceError, match="уже сохранён"):
        asyncio.run(processor.process(job, run, lambda: False))
    assert artifact.read_bytes() == saved
    assert not list(artifact.parent.glob(".diarization-*.tmp"))


def test_stale_dual_timeline_result_cannot_publish_or_train_other_run_evidence(tmp_path: Path):
    repository, jobs_root, job, run = claimed_run(tmp_path)
    diarizer = DualTimelineDiarizer()

    def stale_diarize(wav_path):
        diarizer.last_result = SimpleNamespace(
            engine="community-1", pack_id="community-local",
            regular_intervals=diarizer.regular, exclusive_intervals=(),
        )
        return diarizer.exclusive

    diarizer.diarize = stale_diarize
    publisher = DualTimelinePublisher(repository)
    matcher = ObservingVoiceMatcher()
    processor = AsrJobProcessor(
        repository, FakeNormalizer(), FakeAsr(), jobs_root=jobs_root,
        diarizer=diarizer, publisher=publisher, voice_matcher=matcher,
    )
    with pytest.raises(DiarizationEvidenceError, match="не соответствует"):
        asyncio.run(processor.process(job, run, lambda: False))
    assert publisher.calls == []
    assert matcher.paths == []
    assert repository.source_segments(run.id)[0]["raw_text"] == "Тест"
    assert not (jobs_root / job.id / "runs" / run.id / "diarization-evidence.json").exists()


def test_nemotron_evidence_preserves_derived_policy_and_boundary_adjustments(tmp_path: Path):
    repository, jobs_root, job, run = claimed_run(tmp_path)
    processor = AsrJobProcessor(
        repository, FakeNormalizer(), FakeAsr(), jobs_root=jobs_root,
        diarizer=DualTimelineDiarizer("nemotron-3", "derived_earliest_active_turn", 4),
        publisher=DualTimelinePublisher(repository),
    )
    asyncio.run(processor.process(job, run, lambda: False))
    artifact = jobs_root / job.id / "runs" / run.id / "diarization-evidence.json"
    evidence = json.loads(artifact.read_text())
    assert evidence["engine"] == "nemotron-3"
    assert evidence["exclusive_policy"] == "derived_earliest_active_turn"
    assert evidence["boundary_clamp_count"] == 4


def test_diarization_pack_mismatch_is_rejected_without_conflating_voice_namespace(tmp_path):
    repository, jobs_root, job, run = claimed_run(tmp_path, "shared-wespeaker", packs={
        "diarization_pack_id": "another-diarization-pack",
    })
    processor = AsrJobProcessor(
        repository, FakeNormalizer(), FakeAsr(), jobs_root=jobs_root,
        diarizer=DualTimelineDiarizer(), publisher=DualTimelinePublisher(repository),
    )
    with pytest.raises(DiarizationEvidenceError, match="другому diarization pack"):
        asyncio.run(processor.process(job, run, lambda: False))
    assert not (jobs_root / job.id / "runs" / run.id / "diarization-evidence.json").exists()


@pytest.mark.parametrize("cancel_after_asr", [False, True])
def test_asr_text_survives_failed_or_cancelled_diarization_without_partial_revision(
    tmp_path: Path, cancel_after_asr: bool
) -> None:
    repository, jobs_root, job, run = claimed_run(tmp_path)
    publisher = FakePublisher(repository)
    cancelled = False

    class InterruptedDiarizer:
        def diarize(self, wav_path: Path) -> tuple[DiarizationInterval, ...]:
            nonlocal cancelled
            # This is the slow phase: the owner can already read committed text,
            # but no editable baseline has been created with provisional groups.
            assert repository.source_segments(run.id)[0]["raw_text"] == "Тест"
            assert publisher.calls == []
            if cancel_after_asr:
                cancelled = True
                return ()
            raise RuntimeError("Диаризатор недоступен")

    processor = AsrJobProcessor(
        repository, FakeNormalizer(), FakeAsr(), jobs_root=jobs_root,
        publisher=publisher, diarizer=InterruptedDiarizer(),
    )
    expected_error = JobCancelled if cancel_after_asr else RuntimeError
    with pytest.raises(expected_error):
        asyncio.run(processor.process(job, run, lambda: cancelled))

    assert repository.source_segments(run.id)[0]["raw_text"] == "Тест"
    assert publisher.calls == []


def test_pipeline_passes_safe_voice_match_to_publisher_after_diarization(tmp_path: Path) -> None:
    repository, jobs_root, job, run = claimed_run(tmp_path)
    publisher = CapturingPublisher(repository)
    matcher = FakeVoiceMatcher()
    processor = AsrJobProcessor(
        repository,
        FakeNormalizer(),
        FakeAsr(),
        jobs_root=jobs_root,
        publisher=publisher,
        diarizer=FakeDiarizer(),
        voice_matcher=matcher,
    )

    asyncio.run(processor.process(job, run, lambda: False))

    assert matcher.paths == [jobs_root / job.id / "runs" / run.id / "normalized.wav"]
    assert publisher.voice_matches[0].profile_id == "profile-alex"


def test_pipeline_records_measured_audio_duration_and_stage_events(tmp_path: Path) -> None:
    repository, jobs_root, job, run = claimed_run(tmp_path)
    processor = AsrJobProcessor(
        repository,
        ValidWavNormalizer(),
        FakeAsr(),
        jobs_root=jobs_root,
        publisher=FakePublisher(repository),
        diarizer=FakeDiarizer(),
        voice_matcher=FakeVoiceMatcher(),
    )

    asyncio.run(processor.process(job, run, lambda: False))
    repository.mark_ready(run_id=run.id, worker_id="worker")
    data = repository.get_run(run.id).diagnostics_data
    assert data is not None
    assert data["audio_duration_ms"] == 1_000
    assert data["stages"]["publishing"]["local_speaker_group_count"] == 1
    events = data["stage_events"]
    assert [event["stage"] for event in events] == [
        "extracting_audio", "asr", "diarizing", "matching", "publishing"
    ]
    assert all(event["completed_at"] is not None for event in events)


def test_ffmpeg_normalizer_rejects_media_outside_candidate_jobs_root(tmp_path: Path) -> None:
    jobs_root = tmp_path / "jobs"
    jobs_root.mkdir()
    executable = tmp_path / "ffmpeg.exe"
    executable.write_bytes(b"not-executed")
    outside = tmp_path / "outside.webm"
    outside.write_bytes(b"webm")
    normalizer = FfmpegNormalizer(executable, jobs_root=jobs_root)

    with pytest.raises(MediaNormalizationError):
        normalizer.normalize(outside, jobs_root / "job-1" / "normalized.wav")


@pytest.mark.parametrize(
    "suffix", [".webm", ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".mp4", ".mov"]
)
def test_ffmpeg_normalizer_accepts_every_verified_upload_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    jobs_root = tmp_path / "jobs"
    source = jobs_root / "job-1" / f"source{suffix}"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"verified-container")
    executable = tmp_path / "ffmpeg.exe"
    executable.write_bytes(b"not-executed")
    destination = jobs_root / "job-1" / "runs" / "run-1" / "normalized.wav"

    def fake_run(command: list[str], **kwargs: object) -> None:
        assert command[0] == str(executable)
        assert command[command.index("-i") + 1] == str(source)
        Path(command[-1]).write_bytes(b"RIFF")

    monkeypatch.setattr("local_voice_transcriber.jobs.media.subprocess.run", fake_run)
    FfmpegNormalizer(executable, jobs_root=jobs_root).normalize(source, destination)

    assert destination.read_bytes() == b"RIFF"


def claimed_run(tmp_path: Path, voice_pack_id=None, packs=None):
    jobs_root = tmp_path / "jobs"
    source = jobs_root / "job-1" / "source.webm"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"webm")
    repository = JobRepository(tmp_path / "next.sqlite3")
    repository.migrate()
    repository.create_job(
        job_id="job-1",
        owner_id="owner-1",
        source_name="source.webm",
        source_path=str(source),
    )
    repository.create_run(
        run_id="run-1", job_id="job-1", request_id="r1", asr_pack_id="asr-1",
        voice_pack_id=voice_pack_id, diagnostics_packs=packs,
    )
    claimed = repository.claim_next_run(worker_id="worker", lease_seconds=60)
    assert claimed is not None
    return repository, jobs_root, *claimed
