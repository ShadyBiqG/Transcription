from __future__ import annotations

import pytest

from local_voice_transcriber.diarization import DiarizationInterval
from local_voice_transcriber.editor.word_projection import (
    AlignedSourceWord,
    project_word_utterances,
)


def _diar(group, start, end):
    return DiarizationInterval(f"{group}:{start}:{end}", start, end, group, group)


def _project(text, words, intervals=(), regular=()):
    result = project_word_utterances(
        raw_asr_segment_id="original-7", text=text, start_ms=0, end_ms=3000,
        words=tuple(AlignedSourceWord(index, *word) for index, word in enumerate(words)),
        intervals=intervals, regular_intervals=regular, ordinal_start=10,
    )
    assert "".join(row.text for row in result) == text
    for row in result:
        assert text[row.char_start:row.char_end] == row.text
        assert row.raw_asr_segment_id == "original-7"
    assert [row.ordinal for row in result] == list(range(10, 10 + len(result)))
    return result


def test_word_changes_split_utterances_without_losing_spaces_punctuation_or_original_order():
    result = _project("  Привет, Анна!  Да, слышу.\n", [
        ("Привет,", 0, 500), ("Анна!", 500, 1000),
        ("Да,", 1500, 1800), ("слышу.", 1800, 2200),
    ], (_diar("a", 0, 1000), _diar("b", 1500, 2300)))
    assert len(result) == 2
    assert [row.primary_group_id for row in result] == ["a", "b"]
    assert [row.text for row in result] == ["  Привет, Анна!  ", "Да, слышу.\n"]
    assert [(row.start_ms, row.end_ms) for row in result] == [(0, 1000), (1500, 2200)]
    assert [(row.word_start_ordinal, row.word_end_ordinal) for row in result] == [(0, 1), (2, 3)]
    assert all(row.timing_source == "word_alignment" for row in result)
    assert all(not row.requires_review for row in result)


def test_unaligned_numeric_words_are_preserved_unknown_without_borrowing_neighbour_timing():
    result = _project("Встреча 2026 состоится?", [
        ("Встреча", 0, 500), ("состоится?", 1500, 2000),
    ], (_diar("a", 0, 3000),))
    assert [row.primary_group_id for row in result] == ["a", None, "a"]
    assert result[1].text == " 2026 "
    assert result[1].start_ms is None
    assert result[1].end_ms is None
    assert result[1].word_start_ordinal is None
    assert result[1].timing_source == "unavailable"
    assert result[1].requires_review is True


def test_single_timed_repeated_word_cannot_be_guessed_as_first_occurrence():
    result = _project("да да", [("да", 500, 1000)], (_diar("a", 0, 3000),))
    assert len(result) == 1
    assert result[0].primary_group_id is None
    assert result[0].timing_source == "asr_segment"
    assert result[0].assignment_method == "unaligned_text"
    assert result[0].word_start_ordinal is None


def test_complete_repeated_word_chain_has_unique_monotonic_placement():
    result = _project("да да", [("да", 0, 500), ("да", 1000, 1500)], (
        _diar("a", 0, 500), _diar("b", 1000, 1500),
    ))
    assert [row.primary_group_id for row in result] == ["a", "b"]
    assert [row.text for row in result] == ["да ", "да"]


def test_exclusive_primary_does_not_override_conflicting_regular_speaker_evidence():
    result = _project("Привет!", [("Привет!", 100, 900)], (_diar("a", 0, 1000),), (
        _diar("a", 0, 1000), _diar("b", 200, 800),
    ))
    assert result[0].primary_group_id is None
    assert result[0].speaker_group_ids == ("a", "b")
    assert result[0].requires_review is True


def test_word_straddling_two_significant_exclusive_speakers_stays_unknown():
    result = _project("Да?", [("Да?", 400, 600)], (
        _diar("a", 0, 500), _diar("b", 500, 1000),
    ))
    assert result[0].primary_group_id is None
    assert result[0].requires_review is True
    assert result[0].speaker_group_ids == ("a", "b")


def test_conflicting_slots_are_not_reassigned_to_the_first_voice():
    result = _project("Всем спасибо, до свидания.", [
        ("Всем", 115, 497), ("спасибо,", 537, 919),
        ("до", 939, 1019), ("свидания.", 1080, 1743),
    ], (_diar("a", 1, 719), _diar("b", 719, 1589), _diar("c", 1589, 2239)), (
        _diar("a", 1, 719), _diar("b", 291, 1589), _diar("c", 1551, 2239),
    ))
    assert [row.primary_group_id for row in result] == [None, "b", None]
    assert [row.speaker_group_ids for row in result] == [("a", "b"), ("b",), ("b", "c")]
    assert [row.requires_review for row in result] == [True, False, True]


def test_ambiguous_last_word_stays_available_without_inheriting_speaker():
    result = _project("Хорошего дня.", [("Хорошего", 0, 480), ("дня.", 520, 1561)], (
        _diar("a", 0, 910), _diar("b", 1352, 2490),
    ))
    assert [row.primary_group_id for row in result] == ["a", None]
    assert result[1].speaker_group_ids == ("a", "b")
    assert result[1].requires_review


@pytest.mark.parametrize("first,gap,rival_end", [
    ("Спасибо!", 20, 1200),  # A short answer after a sentence remains separate.
    ("Спасибо,", 300, 1200),  # A pause resets continuity.
    ("Спасибо,", 20, 2500),  # Sustained competing speaker evidence wins.
])
def test_continuity_preserves_real_turn_boundaries(first, gap, rival_end):
    result = _project(first + " да", [(first, 0, 500), ("да", 500 + gap, 1000)], (
        _diar("a", 0, 500), _diar("b", 500, rival_end),
    ), (_diar("a", 0, 580), _diar("b", 420, rival_end)))
    assert [row.primary_group_id for row in result] == ["a", "b"]


@pytest.mark.parametrize("text", ["", "  \n", "???"])
def test_empty_or_punctuation_only_raw_segment_is_never_dropped(text):
    result = _project(text, [])
    assert len(result) == 1
    assert result[0].timing_source == "asr_segment"


def test_untimed_single_speaker_fallback_is_explicit_coarse_and_requires_review():
    result = _project("Без времён слов", [], (_diar("a", 0, 3000),))
    assert result[0].primary_group_id == "a"
    assert (result[0].start_ms, result[0].end_ms) == (0, 3000)
    assert result[0].timing_source == "asr_segment"
    assert result[0].assignment_method == "segment_fallback"
    assert result[0].requires_review is True


def test_untimed_mixed_speaker_segment_is_not_assigned_to_dominant_voice():
    result = _project("Несколько голосов", [], (_diar("a", 0, 2400), _diar("b", 2400, 3000)))
    assert result[0].primary_group_id is None
    assert result[0].requires_review is True


def test_short_answer_does_not_inherit_preceding_speaker_from_nearby_overlap():
    result = _project("Продолжим Да", [("Продолжим", 100, 400), ("Да", 490, 620)], (
        _diar("a", 0, 480), _diar("b", 430, 800),
    ))
    assert [row.primary_group_id for row in result] == ["a", "b"]
    assert [row.text.strip() for row in result] == ["Продолжим", "Да"]


def test_untimed_partial_coverage_leaves_text_for_review_without_speaker():
    result = _project("Отрезок без таймкодов слов", [], (_diar("a", 0, 630),))
    assert result[0].primary_group_id is None
    assert result[0].speech_spans == ((0, 630),)
    assert result[0].requires_review


def test_aligned_asr_without_diarization_keeps_untagged_subtitle_time():
    result = _project("Слышно", [("Слышно", 300, 600)])
    assert result[0].primary_group_id is None
    assert result[0].speech_spans == ((300, 600),)


@pytest.mark.parametrize("times", [((500, 1000), (0, 400)), ((0, 1000), (500, 1500))])
def test_non_monotonic_or_overlapping_word_alignment_is_not_published_as_exact_time(times):
    result = _project("Один два", [
        ("Один", *times[0]), ("два", *times[1]),
    ], (_diar("a", 0, 3000),))
    assert result[0].primary_group_id is None
    assert result[0].timing_source == "asr_segment"
    assert result[0].assignment_method == "unaligned_text"
