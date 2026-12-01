"""Неизменяемые проекции редактора транскрипции.

Редактор намеренно работает со строковыми идентификаторами source-отрезков и
групп. Он не меняет ASR или диаризацию: каждая правка создаёт новый снимок.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class RevisionOrigin(StrEnum):
    """Причина появления неизменяемой ревизии."""

    BASELINE = "baseline"
    AUTOMATIC = "automatic"
    MANUAL = "manual"
    RESTORE = "restore"


class CleanDraftStatus(StrEnum):
    """Результат локальной подготовки чистого черновика."""

    APPLIED = "applied"
    UNCHANGED = "unchanged"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class SourceSegmentSnapshot:
    """Проекция source-отрезка, достаточная для начальной ревизии.

    ``speaker_group_ids`` содержит все группы из links диаризации. Они могут
    пересекаться по времени; это не повод отбрасывать связь из редактора.
    Derived-отрезки сохраняют полуоткрытые char_start/char_end исходного текста
    и включительные ordinal-границы исходных слов. Ручная правка текста меняет
    снимок, но не эти ссылки на immutable ASR. У legacy-строк поля равны None.
    """

    source_segment_id: str
    ordinal: int
    text: str
    primary_group_id: str | None = None
    speaker_group_ids: tuple[str, ...] = ()
    requires_review: bool = False
    start_ms: int | None = None
    end_ms: int | None = None
    raw_asr_segment_id: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    word_start_ordinal: int | None = None
    word_end_ordinal: int | None = None
    timing_source: str | None = None
    assignment_method: str | None = None
    speech_spans: tuple[tuple[int, int], ...] | None = None
    turn_boundary_before: str | None = None

    def __post_init__(self) -> None:
        _required(self.source_segment_id, "Идентификатор исходного отрезка")
        _validate_derived_metadata(self)
        if self.ordinal < 0:
            raise ValueError("Порядковый номер отрезка не может быть отрицательным")
        _ensure_unique(self.speaker_group_ids, "Идентификаторы групп отрезка")
        if self.primary_group_id is not None:
            _required(self.primary_group_id, "Основная группа")
            if self.primary_group_id not in self.speaker_group_ids:
                raise ValueError("Основная группа должна присутствовать в связях отрезка")


@dataclass(frozen=True, slots=True)
class GroupSnapshot:
    """Снимок назначения и подписи локальной группы говорящего."""

    speaker_group_id: str
    label_snapshot: str
    profile_id: str | None = None
    assignment_status: str = "unknown"
    provenance: str = "source"
    merged_into_group_id: str | None = None

    def __post_init__(self) -> None:
        _required(self.speaker_group_id, "Идентификатор группы")
        _required(self.label_snapshot, "Подпись группы")
        _required(self.assignment_status, "Статус назначения")
        _required(self.provenance, "Источник назначения")
        if self.profile_id is not None:
            _required(self.profile_id, "Идентификатор голосового профиля")
        if self.merged_into_group_id is not None:
            _required(self.merged_into_group_id, "Целевая группа объединения")
            if self.merged_into_group_id == self.speaker_group_id:
                raise ValueError("Группа не может быть объединена сама с собой")


@dataclass(frozen=True, slots=True)
class GroupUpdate:
    """Полная новая редакторская проекция одной группы.

    Полная форма исключает неявное сохранение устаревшего profile_id при
    ручной замене метки. Для очистки профиля передаётся ``profile_id=None``.
    """

    label_snapshot: str
    profile_id: str | None
    assignment_status: str
    provenance: str = "manual"

    def __post_init__(self) -> None:
        _required(self.label_snapshot, "Подпись группы")
        _required(self.assignment_status, "Статус назначения")
        _required(self.provenance, "Источник назначения")
        if self.profile_id is not None:
            _required(self.profile_id, "Идентификатор голосового профиля")


@dataclass(frozen=True, slots=True)
class RevisionSegment:
    """Текстовый снимок строки редактора, ссылающийся на source-отрезок."""

    source_segment_id: str
    ordinal: int
    text: str
    primary_group_id: str | None
    speaker_group_ids: tuple[str, ...]
    requires_review: bool
    start_ms: int | None = None
    end_ms: int | None = None
    raw_asr_segment_id: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    word_start_ordinal: int | None = None
    word_end_ordinal: int | None = None
    timing_source: str | None = None
    assignment_method: str | None = None
    speech_spans: tuple[tuple[int, int], ...] | None = None
    turn_boundary_before: str | None = None

    def __post_init__(self) -> None:
        _required(self.source_segment_id, "Идентификатор исходного отрезка")
        _validate_derived_metadata(self)
        if self.ordinal < 0:
            raise ValueError("Порядковый номер отрезка не может быть отрицательным")
        _ensure_unique(self.speaker_group_ids, "Идентификаторы групп отрезка")
        if (
            self.primary_group_id is not None
            and self.primary_group_id not in self.speaker_group_ids
        ):
            raise ValueError("Основная группа должна присутствовать в снимке отрезка")


@dataclass(frozen=True, slots=True)
class TranscriptRevisionInfo:
    """Краткая запись для истории ревизий без содержимого транскрипции."""

    id: str
    job_id: str
    job_run_id: str
    number: int
    parent_id: str | None
    origin: RevisionOrigin
    created_by: str | None
    expected_parent_number: int | None
    comment: str | None
    restored_from_id: str | None
    is_current: bool
    created_at: str


@dataclass(frozen=True, slots=True)
class TranscriptRevision:
    """Полный неизменяемый снимок, отдаваемый редактору."""

    info: TranscriptRevisionInfo
    groups: tuple[GroupSnapshot, ...]
    segments: tuple[RevisionSegment, ...]

    def effective_group_id(self, speaker_group_id: str) -> str:
        """Возвращает видимую группу, учитывая merge данного снимка."""

        groups = {group.speaker_group_id: group for group in self.groups}
        current_id = speaker_group_id
        seen: set[str] = set()
        while True:
            if current_id in seen:
                raise ValueError("В снимке ревизии обнаружен цикл объединений")
            seen.add(current_id)
            group = groups.get(current_id)
            if group is None or group.merged_into_group_id is None:
                return current_id
            current_id = group.merged_into_group_id

    def effective_primary_group_id(self, segment: RevisionSegment) -> str | None:
        """Возвращает группу, которую нужно показать рядом со строкой."""

        if segment.primary_group_id is None:
            return None
        return self.effective_group_id(segment.primary_group_id)


@dataclass(frozen=True, slots=True)
class CleanDraftInfo:
    """Статус чистого представления без раскрытия диагностик очистителя."""

    job_id: str
    owner_id: str
    source_revision_id: str
    clean_revision_id: str | None
    status: CleanDraftStatus
    reason: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class CleanDraftResult:
    """Результат автоматической очистки вместе с актуальной ревизией."""

    info: CleanDraftInfo
    revision: TranscriptRevision


@dataclass(frozen=True, slots=True)
class GroupMergeOperation:
    """Append-only запись объединения либо его обратной операции."""

    id: str
    job_id: str
    source_group_id: str
    target_group_id: str
    operation: str
    revision_id: str
    reverses_operation_id: str | None
    reversed_by: str | None
    created_by: str
    created_at: str


def _required(value: str, field_name: str) -> None:
    if not value:
        raise ValueError(f"{field_name} обязателен")


def _ensure_unique(values: tuple[str, ...], field_name: str) -> None:
    if any(not value for value in values):
        raise ValueError(f"{field_name} не могут быть пустыми")
    if len(set(values)) != len(values):
        raise ValueError(f"{field_name} должны быть уникальны")


def display_speaker_label(label: str) -> str:
    """Показывает старые generic-метки в принятой форме «Спикер N»."""

    match = re.fullmatch(r"\s*говорящий\s+(\d+)\s*", label, flags=re.IGNORECASE)
    return f"Спикер {match.group(1)}" if match else label


def _validate_derived_metadata(segment: SourceSegmentSnapshot | RevisionSegment) -> None:
    if segment.timing_source not in {None, "word_alignment", "asr_segment", "unavailable"}:
        raise ValueError("Неизвестный источник временных меток")
    if segment.assignment_method not in {
        None, "word_overlap", "phrase_continuity", "segment_fallback", "unaligned_text",
        "no_speech", "manual_speaker",
    }:
        raise ValueError("Неизвестный метод назначения спикера")
    if segment.turn_boundary_before not in {None, "split", "join"}:
        raise ValueError("Неизвестная правка границы реплики")
    for first, last in (
        (segment.start_ms, segment.end_ms), (segment.char_start, segment.char_end),
        (segment.word_start_ordinal, segment.word_end_ordinal),
    ):
        if first is None and last is None:
            continue
        if (not isinstance(first, int) or isinstance(first, bool)
                or not isinstance(last, int) or isinstance(last, bool)
                or first < 0 or last < first):
            raise ValueError("Некорректные границы derived-отрезка")
    if segment.raw_asr_segment_id is not None:
        _required(segment.raw_asr_segment_id, "Исходный ASR-отрезок")
        if segment.char_start is None or segment.char_end is None:
            raise ValueError("Derived-отрезок требует исходные символьные границы")
    if segment.speech_spans:
        if segment.start_ms is None or segment.end_ms is None:
            raise ValueError("Речевая активность требует границы отрезка")
        previous_end = segment.start_ms
        for start, end in segment.speech_spans:
            if not previous_end <= start < end <= segment.end_ms:
                raise ValueError("Некорректные интервалы речевой активности")
            previous_end = end
