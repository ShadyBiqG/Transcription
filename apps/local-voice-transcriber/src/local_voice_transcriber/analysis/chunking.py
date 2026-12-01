"""Bounded analysis windows with full source coverage and overlap provenance."""

from __future__ import annotations

from .kimi import KimiAnalysisSettings
from .models import AnalysisSettings, AnalysisUnavailableError, canonical_json, digest
from .validation import RESULT_SCHEMA


def messages_for(
    snapshot: dict,
    segments: list[dict],
    settings: AnalysisSettings,
    *,
    candidates: list[dict] | None = None,
) -> list[dict]:
    groups = snapshot["groups"]
    if isinstance(settings, KimiAnalysisSettings):
        # Preserve local citation keys without sending account or voice directory metadata.
        groups = [
            {key: group[key] for key in ("speaker_group_id", "label_snapshot") if key in group}
            for group in groups
        ]
        segments = [
            {key: segment[key] for key in (
                "source_segment_id", "text", "primary_group_id", "start_ms", "end_ms",
            ) if key in segment}
            for segment in segments
        ]
    content = {
        "mode": "reconcile" if candidates is not None else "extract",
        "segments": segments,
        "groups": groups,
        "schema": RESULT_SCHEMA,
    }
    if candidates is not None:
        content["candidate_results"] = candidates
        content["reconciliation_rules"] = (
            "Проверь все кандидаты по исходным цитатам. Сохрани все решения, задачи и открытые "
            "вопросы, их evidence и chronology. Более поздняя явная отмена меняет status "
            "раннего решения, а не стирает историю. Отменённое не становится active. "
            "Похожие задачи разных исполнителей и сроков не объединяются."
        )
    return [
        {"role": "system", "content": settings.system_prompt},
        {"role": "user", "content": canonical_json(content) + "\n/no_think"},
    ]


def fits(client, messages: list[dict], settings: AnalysisSettings) -> bool:
    tokens = client.count_tokens(messages)
    if type(tokens) is not int or tokens < 1:
        raise AnalysisUnavailableError("Точный tokenizer недоступен")
    return (
        tokens <= settings.input_tokens
        and tokens + settings.output_tokens + settings.token_reserve <= settings.context_tokens
    )


def plan_chunks(
    snapshot: dict, settings: AnalysisSettings, client, cancellation_requested=lambda: False
) -> list[dict]:
    from .models import AnalysisInterrupted

    if not fits(client, messages_for(snapshot, [], settings), settings):
        raise AnalysisUnavailableError("Схема и prompt не помещаются в бюджет")
    pieces = []
    for segment in snapshot["segments"]:
        text = segment["text"]
        if not text:
            pieces.append({**segment, "char_start": 0, "char_end": 0})
            continue
        start = 0
        while start < len(text):
            if cancellation_requested():
                raise AnalysisInterrupted("Планирование отменено")
            remainder = {
                **segment,
                "text": text[start:],
                "char_start": start,
                "char_end": len(text),
            }
            if fits(client, messages_for(snapshot, [remainder], settings), settings):
                pieces.append(remainder)
                break
            # Character boundaries are searched using exact tokenizer results; never chars/token.
            low, high, best = 1, len(text) - start, 0
            while low <= high:
                size = (low + high) // 2
                part = {
                    **segment,
                    "text": text[start : start + size],
                    "char_start": start,
                    "char_end": start + size,
                }
                if fits(client, messages_for(snapshot, [part], settings), settings):
                    best, low = size, size + 1
                else:
                    high = size - 1
            if not best:
                raise AnalysisUnavailableError("Реплика не помещается в бюджет tokenizer")
            pieces.append(
                {
                    **segment,
                    "text": text[start : start + best],
                    "char_start": start,
                    "char_end": start + best,
                }
            )
            start += best
    chunks, index = [], 0
    while index < len(pieces):
        if cancellation_requested():
            raise AnalysisInterrupted("Планирование отменено")
        prefix = []
        if chunks and settings.overlap_segments:
            prefix = chunks[-1]["segments"][-settings.overlap_segments :]
        current, consumed = list(prefix), 0
        while index + consumed < len(pieces):
            piece = pieces[index + consumed]
            # A split source appears once per request, so quote provenance is unambiguous.
            if any(part["source_segment_id"] == piece["source_segment_id"] for part in current):
                if consumed:
                    break
                current = []
            candidate = current + [piece]
            if not fits(client, messages_for(snapshot, candidate, settings), settings):
                if not consumed and current:
                    current = current[1:]
                    continue
                break
            current, consumed = candidate, consumed + 1
        if not consumed:
            raise AnalysisUnavailableError("Нельзя сформировать полный блок")
        coverage = [
            {
                "source_segment_id": part["source_segment_id"],
                "char_start": part["char_start"],
                "char_end": part["char_end"],
            }
            for part in pieces[index : index + consumed]
        ]
        chunks.append(
            {
                "index": len(chunks),
                "segments": current,
                "coverage": coverage,
                "input_hash": digest(current),
            }
        )
        index += consumed
        if len(chunks) > 256:
            raise AnalysisUnavailableError("Превышен лимит блоков одного анализа")
    return chunks


def referenced_segments(snapshot: dict, documents: list[dict]) -> list[dict]:
    selected: dict[str, set[str]] = {}
    for document in documents:
        items = [document["summary"]]
        for category in ("topics", "decisions", "action_items", "open_questions", "key_moments"):
            items.extend(document[category])
        for item in items:
            for evidence in item["evidence"]:
                selected.setdefault(evidence["source_segment_id"], set()).add(evidence["quote"])
    result = []
    for segment in snapshot["segments"]:
        for quote in sorted(
            selected.get(segment["source_segment_id"], set()),
            key=lambda text: (segment["text"].find(text), text),
        ):
            start = segment["text"].find(quote)
            if start < 0:
                raise AnalysisUnavailableError("Неверная исходная цитата reduce")
            result.append(
                {**segment, "text": quote, "char_start": start, "char_end": start + len(quote)}
            )
    return result


def assert_material_coverage(candidates: list[dict], output: dict) -> None:
    """Reject dropped material evidence and silent reactivation of inactive claims."""
    from .models import AnalysisValidationError

    for category in ("decisions", "action_items", "open_questions"):
        required = {
            evidence["source_segment_id"]
            for candidate in candidates
            for item in candidate[category]
            for evidence in item["evidence"]
        }
        actual = {
            evidence["source_segment_id"]
            for item in output[category]
            for evidence in item["evidence"]
        }
        if not required <= actual:
            raise AnalysisValidationError("При объединении потеряны существенные свидетельства")
        if category == "action_items":
            identity_fields = ("assignee_group_id", "assignee_text", "due_text", "due_date")
            for candidate in candidates:
                for item in candidate[category]:
                    ids = {evidence["source_segment_id"] for evidence in item["evidence"]}
                    if not any(
                        all(result[field] == item[field] for field in identity_fields)
                        and ids
                        <= {evidence["source_segment_id"] for evidence in result["evidence"]}
                        for result in output[category]
                    ):
                        raise AnalysisValidationError(
                            "При объединении потерян исполнитель или срок отдельного поручения"
                        )
        if category in ("decisions", "action_items"):
            for candidate in candidates:
                for item in candidate[category]:
                    if item["status"] not in {"cancelled", "superseded", "conflict"}:
                        continue
                    ids = {evidence["source_segment_id"] for evidence in item["evidence"]}
                    if not any(
                        result["status"] == item["status"]
                        and ids
                        <= {evidence["source_segment_id"] for evidence in result["evidence"]}
                        for result in output[category]
                    ):
                        raise AnalysisValidationError("Потерян статус отмены или противоречия")
