from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_jobs_contract import _create_job, _headers

from local_voice_transcriber.asr import AsrRecognition, AsrSegment
from local_voice_transcriber.auth import ApiError
from local_voice_transcriber.editor import GroupSnapshot, SourceSegmentSnapshot


def _published(client: TestClient):
    owner = client.get("/api/v1/auth/me").json()["user"]["id"]
    job_id = _create_job(client)
    jobs = client.app.state.jobs_repository
    run = jobs.create_run(
        run_id="derived-original", job_id=job_id, request_id="original", asr_pack_id="asr",
    )
    jobs.claim_next_run(worker_id="worker", lease_seconds=60)
    raw_text = "Первый. Второй? ???"
    jobs.store_asr_recognition(run_id=run.id, recognition=AsrRecognition(
        language="ru", segments=(AsrSegment(
            start_ms=0, end_ms=10_000, text=raw_text, confidence=None,
            tokens=(), words=(), word_timing_status="unavailable",
        ),),
    ))
    raw_id = str(jobs.source_segments(run.id)[0]["id"])
    boundaries = (0, raw_text.index("Второй"), raw_text.index("???"), len(raw_text))
    snapshots = tuple(SourceSegmentSnapshot(
        source_segment_id=f"{raw_id}:u:{index}", ordinal=index,
        text=raw_text[boundaries[index]:boundaries[index + 1]],
        primary_group_id=("a", "b", None)[index],
        speaker_group_ids=(("a",), ("b",), ())[index],
        start_ms=(1000, 2500, None)[index], end_ms=(2000, 4000, None)[index],
        raw_asr_segment_id=raw_id, char_start=boundaries[index], char_end=boundaries[index + 1],
        word_start_ordinal=index if index < 2 else None,
        word_end_ordinal=index + 1 if index < 2 else None,
        timing_source="word_alignment" if index < 2 else "unavailable",
        assignment_method="word_overlap" if index < 2 else "unaligned_text",
    ) for index in range(3))
    client.app.state.editor_repository.create_baseline(
        owner_id=owner, job_id=job_id, job_run_id=run.id,
        groups=(GroupSnapshot("a", "Анна"), GroupSnapshot("b", "Борис")),
        source_segments=snapshots,
    )
    jobs.mark_ready(run_id=run.id, worker_id="worker")
    return owner, job_id, run, raw_id, raw_text


def test_derived_source_projection_export_and_manual_edits_preserve_raw_and_unknown_times(
    logged_in_client: TestClient,
):
    client = logged_in_client
    _, job_id, run, raw_id, raw_text = _published(client)
    source = client.get(f"/api/v1/jobs/{job_id}/source").json()
    assert source["representation"] == "derived"
    assert [row["id"] for row in source["segments"]] == [f"{raw_id}:u:{i}" for i in range(3)]
    assert source["segments"][2]["start_ms"] is None
    assert source["segments"][2]["word_timing_status"] == "unavailable"
    assert "".join(row["text"] for row in source["segments"]) == raw_text
    revision = client.get(f"/api/v1/jobs/{job_id}/transcript").json()
    assert revision["segments"][0]["start_ms"] == 1000
    assert revision["segments"][0]["raw_asr_segment_id"] == raw_id
    changed = client.put(
        f"/api/v1/jobs/{job_id}/transcript/segments/{raw_id}:u:0/speaker",
        headers=_headers(client), json={"speaker_group_id": "b", "expected_revision_number": 1},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["segments"][0]["start_ms"] == 1000
    assert changed.json()["segments"][0]["char_end"] == len("Первый. ")
    exported = client.get(f"/api/v1/jobs/{job_id}/transcript/export").text
    assert "00:01 Борис: Первый. Второй?" in exported
    assert "\n\nНеизвестный спикер: ???" in exported
    raw = client.app.state.jobs_repository.source_segments(run.id)
    assert len(raw) == 1 and raw[0]["raw_text"] == raw_text


def test_audio_pin_uses_revision_run_and_rejects_foreign_or_missing_run(
    logged_in_client: TestClient, settings,
):
    client = logged_in_client
    _, job_id, original, _, _ = _published(client)
    old_audio = settings.data_dir / "jobs" / job_id / "runs" / original.id / "normalized.wav"
    old_audio.parent.mkdir(parents=True)
    old_audio.write_bytes(b"original-normalized")
    jobs = client.app.state.jobs_repository
    later = jobs.create_run(
        run_id="derived-later", job_id=job_id, request_id="later", asr_pack_id="asr",
    )
    jobs.claim_next_run(worker_id="worker", lease_seconds=60)
    jobs.mark_ready(run_id=later.id, worker_id="worker")
    new_audio = old_audio.parent.parent / later.id / "normalized.wav"
    new_audio.parent.mkdir()
    new_audio.write_bytes(b"later-normalized")
    assert client.get(f"/api/v1/jobs/{job_id}/audio").content == b"later-normalized"
    pinned = client.get(f"/api/v1/jobs/{job_id}/audio", params={"run_id": original.id})
    assert pinned.content == b"original-normalized"
    other = _create_job(client)
    assert client.get(
        f"/api/v1/jobs/{other}/audio", params={"run_id": original.id},
    ).status_code == 404
    assert client.get(
        f"/api/v1/jobs/{job_id}/audio", params={"run_id": "missing"},
    ).status_code == 404


def test_voice_sample_selects_aligned_derived_turn_from_revision_run_after_retry(
    logged_in_client: TestClient, settings,
):
    from local_voice_transcriber.routes.voice_samples import (
        _normalized_wav_path,
        _select_unambiguous_segment,
    )

    client = logged_in_client
    owner, job_id, original, raw_id, _ = _published(client)
    jobs = client.app.state.jobs_repository
    jobs.create_run(run_id="sample-later", job_id=job_id, request_id="later", asr_pack_id="asr")
    job = jobs.get_job(job_id, owner)
    revision = client.app.state.editor_repository.get_current_revision(
        owner_id=owner, job_id=job_id,
    )
    # Use the same application request state without opening or writing a real sample.
    request = SimpleNamespace(app=client.app)
    selected = _select_unambiguous_segment(
        request, job=job, revision=revision, speaker_group_id="b",
    )
    assert selected == (f"{raw_id}:u:1", 2500, 4000)
    audio = _normalized_wav_path(request, job=job, run_id=revision.info.job_run_id)
    assert audio == (settings.data_dir / "jobs" / job_id / "runs" / original.id /
                     "normalized.wav").resolve()
    assert isinstance(audio, Path)
    for timing_source, start, end in (("asr_segment", 0, 10_000), ("unavailable", None, None)):
        coarse = replace(revision, segments=(replace(
            revision.segments[1], start_ms=start, end_ms=end, timing_source=timing_source,
            assignment_method="segment_fallback",
        ),))
        with pytest.raises(ApiError) as error:
            _select_unambiguous_segment(request, job=job, revision=coarse, speaker_group_id="b")
        assert error.value.code == "voice_sample_not_available"
