"""Lossless editor utterances from immutable aligned words and local speaker evidence."""

from __future__ import annotations

from dataclasses import dataclass

from ..diarization import DiarizationInterval
from .models import SourceSegmentSnapshot
from .speech import MAX_TURN_PAUSE_MS, Span, SpeechEvidence, union_spans


@dataclass(frozen=True, slots=True)
class AlignedSourceWord:
    ordinal: int
    text: str
    start_ms: int
    end_ms: int


@dataclass(slots=True)
class _Piece:
    char_start: int
    char_end: int
    primary: str | None
    groups: tuple[str, ...]
    review: bool
    start_ms: int | None
    end_ms: int | None
    word_start: int | None
    word_end: int | None
    speech: tuple[Span, ...] = ()
    no_speech: bool = False


def _continue_piece(previous: _Piece, piece: _Piece) -> bool:
    if (previous.primary, previous.no_speech) != (piece.primary, piece.no_speech):
        return False
    if previous.primary is None and previous.groups != piece.groups:
        return False
    if previous.end_ms is None or piece.start_ms is None:
        return previous.start_ms is None and piece.start_ms is None
    if previous.speech and piece.speech:
        return piece.speech[0][0] - previous.speech[-1][1] <= MAX_TURN_PAUSE_MS
    return piece.start_ms - previous.end_ms <= MAX_TURN_PAUSE_MS


def _locations(text: str, needle: str) -> list[tuple[int, int]]:
    result = []
    cursor = 0
    while needle and (start := text.find(needle, cursor)) >= 0:
        end = start + len(needle)
        left_ok = not (
            (needle[0].isalnum() or needle[0] == "_") and start
            and (text[start - 1].isalnum() or text[start - 1] == "_")
        )
        right_ok = not (
            (needle[-1].isalnum() or needle[-1] == "_") and end < len(text)
            and (text[end].isalnum() or text[end] == "_")
        )
        if left_ok and right_ok:
            result.append((start, end))
            if len(result) > 200:
                return []  # Repetitive ambiguous text is retained without fabricated alignment.
        cursor = start + 1
    return result


def _unique_anchors(
    text: str, words: tuple[AlignedSourceWord, ...], start_ms: int, end_ms: int,
) -> list[tuple[AlignedSourceWord, int, int]]:
    candidates = []
    previous_word_end = start_ms
    for word in words:
        if not start_ms <= word.start_ms < word.end_ms <= end_ms:
            continue
        if word.start_ms < previous_word_end:
            return []  # Non-monotonic alignment cannot define reliable editor playback spans.
        previous_word_end = word.end_ms
        locations = _locations(text, word.text.strip())
        if locations:
            candidates.append((word, locations))
    # Keep every placement that belongs to a complete monotonic match. A repeated
    # unaligned word cannot be attached to an arbitrary occurrence in the raw text.
    forward = []
    minimum_end = 0
    for word, locations in candidates:
        feasible = [(start, end) for start, end in locations if start >= minimum_end]
        if not feasible:
            return []
        forward.append((word, feasible))
        minimum_end = min(end for _, end in feasible)
    unique = []
    maximum_start = len(text)
    for word, locations in reversed(forward):
        feasible = [(start, end) for start, end in locations if end <= maximum_start]
        if not feasible:
            return []
        if len(feasible) == 1:
            unique.append((word, *feasible[0]))
        maximum_start = max(start for start, _ in feasible)
    return list(reversed(unique))


def _has_lexical_text(text: str) -> bool:
    return any(character.isalnum() for character in text)


def project_word_utterances(
    *, raw_asr_segment_id: str, text: str, start_ms: int, end_ms: int,
    words: tuple[AlignedSourceWord, ...], intervals: tuple[DiarizationInterval, ...] = (),
    ordinal_start: int = 0,
    regular_intervals: tuple[DiarizationInterval, ...] = (),
    speech_evidence: SpeechEvidence | None = None,
) -> tuple[SourceSegmentSnapshot, ...]:
    """Partitions the exact raw character stream; no text or timestamp is invented.

    Only uniquely located, genuinely timed words receive word-level attribution.
    Untimed lexical gaps remain unknown. A whole unaligned segment keeps coarse ASR
    playback bounds and an explicitly marked conservative single-group fallback.
    """
    anchors = _unique_anchors(text, words, start_ms, end_ms)
    evidence = speech_evidence or SpeechEvidence(intervals, regular_intervals)
    if not anchors:
        primary, groups, speech, no_speech = evidence.measure(start_ms, end_ms, coarse=True)
        method = "segment_fallback" if not words else "unaligned_text"
        return (SourceSegmentSnapshot(
            source_segment_id=f"{raw_asr_segment_id}:u:0", ordinal=ordinal_start, text=text,
            primary_group_id=primary if not words else None,
            speaker_group_ids=groups, requires_review=True,
            start_ms=start_ms, end_ms=end_ms, raw_asr_segment_id=raw_asr_segment_id,
            char_start=0, char_end=len(text), timing_source="asr_segment",
            assignment_method="no_speech" if no_speech else method, speech_spans=speech,
        ),)

    pieces: list[_Piece] = []
    cursor = 0
    for word, first, last in anchors:
        gap = text[cursor:first]
        piece_start = first
        if _has_lexical_text(gap):
            pieces.append(_Piece(cursor, first, None, (), True, None, None, None, None))
        elif pieces:
            pieces[-1].char_end = first
        else:
            piece_start = cursor
        primary, groups, speech, no_speech = evidence.measure(word.start_ms, word.end_ms)
        pieces.append(_Piece(
            piece_start, last, primary, groups, primary is None or len(groups) > 1,
            word.start_ms, word.end_ms, word.ordinal, word.ordinal,
            speech, no_speech,
        ))
        cursor = last
    if _has_lexical_text(text[cursor:]):
        pieces.append(_Piece(cursor, len(text), None, (), True, None, None, None, None))
    else:
        pieces[-1].char_end = len(text)

    utterances: list[_Piece] = []
    for piece in pieces:
        if utterances and _continue_piece(utterances[-1], piece):
            previous = utterances[-1]
            previous.char_end = piece.char_end
            previous.groups = tuple(sorted(set(previous.groups) | set(piece.groups)))
            previous.review |= piece.review
            previous.speech = union_spans((*previous.speech, *piece.speech))
            previous.end_ms = (
                max(previous.end_ms, piece.end_ms) if piece.end_ms is not None else None
            )
            previous.word_end = piece.word_end
        else:
            utterances.append(piece)
    result = tuple(SourceSegmentSnapshot(
        source_segment_id=f"{raw_asr_segment_id}:u:{index}", ordinal=ordinal_start + index,
        text=text[piece.char_start:piece.char_end], primary_group_id=piece.primary,
        speaker_group_ids=piece.groups, requires_review=piece.review,
        start_ms=piece.start_ms, end_ms=piece.end_ms, raw_asr_segment_id=raw_asr_segment_id,
        char_start=piece.char_start, char_end=piece.char_end,
        word_start_ordinal=piece.word_start, word_end_ordinal=piece.word_end,
        timing_source="word_alignment" if piece.start_ms is not None else "unavailable",
        assignment_method=("no_speech" if piece.no_speech else
                           "word_overlap" if piece.start_ms is not None else "unaligned_text"),
        speech_spans=piece.speech,
    ) for index, piece in enumerate(utterances))
    if "".join(segment.text for segment in result) != text:
        raise ValueError("Word projection lost source characters")
    return result
