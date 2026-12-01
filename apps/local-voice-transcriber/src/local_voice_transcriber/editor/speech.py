"""Acoustic evidence used when publishing display speech and its time ranges."""

from __future__ import annotations

import sys
import wave
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from pathlib import Path

from ..diarization import DiarizationInterval

Span = tuple[int, int]
MIN_WORD_COVERAGE = 0.65
MIN_SEGMENT_COVERAGE = 0.90
SIGNIFICANT_RIVAL_COVERAGE = 0.20
MAX_TURN_PAUSE_MS = 1500


def quiet_pcm_spans(path: Path) -> tuple[Span, ...]:
    """Records near-digital silence from normalized PCM in 20 ms windows.

    Only sustained almost-zero signal qualifies. Absence of speaker evidence
    alone is insufficient to suppress transcript text.
    """
    spans = []
    frames_per_window = 320
    start = None
    try:
        with wave.open(str(path), "rb") as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000):
                return ()
            position = 0
            while data := audio.readframes(frames_per_window):
                samples = array("h", data)
                if sys.byteorder != "little":
                    samples.byteswap()
                quiet = max(samples) <= 4 and min(samples) >= -4
                if quiet and start is None:
                    start = position
                if not quiet and start is not None:
                    if position - start >= 1600:
                        spans.append(((start + 15) // 16, position // 16))
                    start = None
                position += len(samples)
            if start is not None and (start == 0 or position - start >= 1600):
                end_ms = position // 16
                if end_ms > (start + 15) // 16:
                    spans.append(((start + 15) // 16, end_ms))
    except (OSError, EOFError, ValueError, wave.Error):
        return ()
    return tuple(spans)


def union_spans(spans: Iterable[Span]) -> tuple[Span, ...]:
    merged: list[Span] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return tuple(merged)


def _duration(spans: Iterable[Span]) -> int:
    return sum(end - start for start, end in spans)


class _SpeakerTimeline:
    def __init__(self, intervals: tuple[DiarizationInterval, ...]) -> None:
        self._intervals = sorted(intervals, key=lambda interval: interval.start_ms)
        self._starts = [interval.start_ms for interval in self._intervals]
        self._ends: list[int] = []
        for interval in self._intervals:
            self._ends.append(max(interval.end_ms, self._ends[-1] if self._ends else 0))

    def coverage(
        self, start: int, end: int, audible: tuple[Span, ...],
    ) -> dict[str, tuple[Span, ...]]:
        first = bisect_right(self._ends, start)
        last = bisect_left(self._starts, end)
        groups: dict[str, list[Span]] = {}
        for interval in self._intervals[first:last]:
            clips = (
                (max(left, interval.start_ms), min(right, interval.end_ms))
                for left, right in audible
            )
            for left, right in clips:
                if left < right:
                    groups.setdefault(interval.speaker_group_id, []).append((left, right))
        return {group: union_spans(spans) for group, spans in groups.items()}


class SpeechEvidence:
    """Compares exclusive assignment with the original speech timeline."""

    def __init__(
        self, intervals: tuple[DiarizationInterval, ...],
        regular_intervals: tuple[DiarizationInterval, ...],
        quiet_spans: tuple[Span, ...] = (),
    ) -> None:
        self._assignment = _SpeakerTimeline(intervals)
        self._regular = (
            _SpeakerTimeline(regular_intervals) if regular_intervals else self._assignment
        )
        self._quiet_spans = union_spans(quiet_spans)
        self._quiet_starts = [start for start, _ in self._quiet_spans]
        self._quiet_ends = [end for _, end in self._quiet_spans]

    def measure(
        self, start: int, end: int, *, coarse: bool = False,
    ) -> tuple[str | None, tuple[str, ...], tuple[Span, ...], bool]:
        if end <= start:
            return None, (), (), False
        audible = self._subtract_quiet(start, end)
        if not audible:
            return None, (), (), True
        assignment = self._assignment.coverage(start, end, audible)
        regular = (assignment if self._assignment is self._regular else
                   self._regular.coverage(start, end, audible))
        groups = tuple(sorted(assignment.keys() | regular.keys()))
        duration = end - start if coarse else _duration(audible)
        minimum = (MIN_SEGMENT_COVERAGE if coarse else MIN_WORD_COVERAGE) * duration
        eligible = [
            group for group, spans in assignment.items()
            if _duration(spans) >= minimum and _duration(regular.get(group, ())) >= minimum
        ]
        primary = eligible[0] if len(eligible) == 1 else None
        if primary is not None and any(
            group != primary
            and (coarse or _duration(spans) >= duration * SIGNIFICANT_RIVAL_COVERAGE)
            for group, spans in regular.items()
        ):
            primary = None
        speech = union_spans(span for spans in regular.values() for span in spans)
        if not groups and not coarse:
            # An aligned ASR word remains playable even when diarization missed it.
            speech = audible
        return primary, groups, speech, False

    def _subtract_quiet(self, start: int, end: int) -> tuple[Span, ...]:
        audible = []
        position = start
        first = bisect_right(self._quiet_ends, start)
        last = bisect_left(self._quiet_starts, end)
        for left, right in self._quiet_spans[first:last]:
            if position < left:
                audible.append((position, left))
            position = max(position, right)
            if position >= end:
                break
        if position < end:
            audible.append((position, end))
        return tuple(audible)
