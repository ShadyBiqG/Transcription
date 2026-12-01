"""Canonical conversation turns over the immutable transcript fragments."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from .models import RevisionSegment, TranscriptRevision, display_speaker_label
from .speech import MAX_TURN_PAUSE_MS, Span


@dataclass(frozen=True, slots=True)
class TranscriptTurn:
    group_id: str | None
    label: str
    segments: tuple[RevisionSegment, ...]
    start_ms: int | None
    end_ms: int | None
    requires_review: bool


def transcript_turns(
    revision: TranscriptRevision, legacy_timings: Mapping[str, Span] | None = None,
) -> tuple[TranscriptTurn, ...]:
    """Collects adjacent evidence across ASR chunks while retaining fragment IDs."""
    labels = {group.speaker_group_id: display_speaker_label(group.label_snapshot)
              for group in revision.groups}
    groups = {group_id: revision.effective_group_id(group_id) for group_id in labels}
    timings = legacy_timings or {}
    grouped: list[list[RevisionSegment]] = []
    group_id = None
    for segment in revision.segments:
        if segment.assignment_method == "no_speech" or not segment.text.strip():
            continue
        current_group = groups.get(segment.primary_group_id)
        if not grouped or not _continues(
            grouped[-1][-1], segment, group_id, current_group, timings,
        ):
            grouped.append([])
        grouped[-1].append(segment)
        group_id = current_group
    turns = []
    for members in grouped:
        first, last = members[0], members[-1]
        group_id = groups.get(first.primary_group_id)
        start, _ = _bounds(first, timings)
        _, end = _bounds(last, timings)
        turns.append(TranscriptTurn(
            group_id=group_id, label=labels.get(group_id, "Неизвестный спикер"),
            segments=tuple(members), start_ms=start, end_ms=end,
            requires_review=any(row.requires_review for row in members),
        ))
    return tuple(turns)


def _bounds(
    segment: RevisionSegment, legacy_timings: Mapping[str, Span],
) -> tuple[int | None, int | None]:
    if segment.speech_spans:
        return segment.speech_spans[0][0], segment.speech_spans[-1][1]
    if segment.start_ms is not None or segment.raw_asr_segment_id is not None:
        return segment.start_ms, segment.end_ms
    return legacy_timings.get(segment.source_segment_id, (None, None))


def _continues(
    previous: RevisionSegment, segment: RevisionSegment,
    previous_group: str | None, group: str | None, timings: Mapping[str, Span],
) -> bool:
    if group is None or previous_group != group or segment.turn_boundary_before == "split":
        return False
    if segment.turn_boundary_before == "join":
        return True
    if any(len(part.speaker_group_ids) > 1 and part.assignment_method != "manual_speaker"
           for part in (previous, segment)):
        return False
    _, previous_end = _bounds(previous, timings)
    start, _ = _bounds(segment, timings)
    if previous_end is None or start is None:
        return previous.speech_spans is None and segment.speech_spans is None
    return 0 <= start - previous_end <= MAX_TURN_PAUSE_MS
