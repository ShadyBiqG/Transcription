from __future__ import annotations

from local_voice_transcriber.editor.models import (
    GroupSnapshot,
    RevisionOrigin,
    RevisionSegment,
    TranscriptRevision,
    TranscriptRevisionInfo,
)
from local_voice_transcriber.routes.editor import _transcript_text_export


def _revision(groups, rows):
    return TranscriptRevision(
        info=TranscriptRevisionInfo(
            id="revision", job_id="job", job_run_id="run", number=1, parent_id=None,
            origin=RevisionOrigin.BASELINE, created_by=None, expected_parent_number=None,
            comment=None, restored_from_id=None, is_current=True, created_at="2026-10-28",
        ),
        groups=tuple(groups),
        segments=tuple(RevisionSegment(
            source_segment_id=str(index), ordinal=index, text=text, primary_group_id=group,
            speaker_group_ids=(group,) if group else (), requires_review=False,
        ) for index, (group, text) in enumerate(rows)),
    )


def test_export_merges_only_consecutive_effective_speaker_and_preserves_source():
    revision = _revision([
        GroupSnapshot("a", "Марина"), GroupSnapshot("b", "Олег"),
        GroupSnapshot("a-merged", "Прежняя подпись", merged_into_group_id="a"),
    ], [
        ("a", "Первая фраза."), ("a-merged", "  Вторая\nфраза? "),
        ("b", "Ответ."), ("a", "Продолжение."),
    ])
    before = revision.segments
    exported = _transcript_text_export(revision, {"0": 12_450, "2": 38_999, "3": 3_600_001})
    assert exported == (
        "Транскрипция\n\n00:12 Марина: Первая фраза. Вторая фраза?\n\n"
        "00:38 Олег: Ответ.\n\n01:00:00 Марина: Продолжение.\n"
    )
    assert revision.segments == before
    assert revision.segments[1].text == "  Вторая\nфраза? "


def test_export_keeps_distinct_groups_with_same_label_and_unknowns_separate():
    revision = _revision([GroupSnapshot("a", "Спикер 1"), GroupSnapshot("b", "Спикер 1")], [
        ("a", "Один."), ("b", "Другой."), (None, "Неизвестный."),
        (None, "Ещё неизвестный."), ("a", " "), ("a", "После паузы."),
    ])
    assert _transcript_text_export(revision) == (
        "Транскрипция\n\nСпикер 1: Один.\n\nСпикер 1: Другой.\n\n"
        "Неизвестный спикер: Неизвестный.\n\nНеизвестный спикер: Ещё неизвестный.\n\n"
        "Спикер 1: После паузы.\n"
    )


def test_export_skips_blank_segments_and_never_invents_first_turn_timestamp():
    revision = _revision([GroupSnapshot("a", "Спикер 1")], [
        ("a", "\n "), ("a", "Начало."), ("a", "Продолжение."),
    ])
    assert _transcript_text_export(revision, {"0": 0, "2": 1000}) == (
        "Транскрипция\n\nСпикер 1: Начало. Продолжение.\n"
    )
