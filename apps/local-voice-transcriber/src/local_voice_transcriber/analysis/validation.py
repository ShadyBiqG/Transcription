"""Strict structural and literal-evidence validation; never semantic approval."""

from __future__ import annotations

import copy
import json
import re

from .models import SCHEMA_VERSION, AnalysisValidationError, digest


def obj(properties: dict) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


TEXT = {"type": "string", "minLength": 1, "maxLength": 12000}
NULL_TEXT = {"type": ["string", "null"], "maxLength": 1000}
EVIDENCE = {
    "type": "array",
    "minItems": 1,
    "maxItems": 32,
    "items": obj(
        {
            "source_segment_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "quote": {"type": "string", "minLength": 1, "maxLength": 4000},
        }
    ),
}
ITEM = obj({"text": TEXT, "evidence": EVIDENCE})
STATUS = {"type": "string", "enum": ["active", "superseded", "cancelled", "conflict"]}
SUPERSEDES = {
    "type": "array",
    "maxItems": 32,
    "items": {"type": "string", "minLength": 1, "maxLength": 200},
}
DECISION = obj({"text": TEXT, "status": STATUS, "supersedes": SUPERSEDES, "evidence": EVIDENCE})
ACTION = obj(
    {
        "description": TEXT,
        "assignee_group_id": NULL_TEXT,
        "assignee_text": NULL_TEXT,
        "due_text": NULL_TEXT,
        "due_date": {"type": "null"},
        "status": STATUS,
        "supersedes": SUPERSEDES,
        "evidence": EVIDENCE,
    }
)
RESULT_SCHEMA = obj(
    {
        "summary": obj(
            {
                "text": {"type": "string", "maxLength": 12000},
                "evidence": {**EVIDENCE, "minItems": 0},
            }
        ),
        "topics": {"type": "array", "maxItems": 100, "items": ITEM},
        "decisions": {"type": "array", "maxItems": 100, "items": DECISION},
        "action_items": {"type": "array", "maxItems": 100, "items": ACTION},
        "open_questions": {"type": "array", "maxItems": 100, "items": ITEM},
        "key_moments": {"type": "array", "maxItems": 100, "items": ITEM},
        "warnings": {"type": "array", "maxItems": 32, "items": TEXT},
    }
)


def _check(value, schema: dict, path: str = "$") -> None:
    types = schema["type"]
    allowed = types if isinstance(types, list) else [types]
    mapping = {"object": dict, "array": list, "string": str, "null": type(None)}
    if not any(isinstance(value, mapping[kind]) for kind in allowed):
        raise AnalysisValidationError(f"Неверный тип {path}")
    if "enum" in schema and value not in schema["enum"]:
        raise AnalysisValidationError(f"Неизвестное значение {path}")
    if isinstance(value, dict):
        if set(value) != set(schema["required"]):
            raise AnalysisValidationError(f"Неверный набор полей {path}")
        for key, sub in schema["properties"].items():
            _check(value[key], sub, path + "." + key)
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 1000):
            raise AnalysisValidationError(f"Неверная длина списка {path}")
        for item in value:
            _check(item, schema["items"], path + "[]")
    elif isinstance(value, str):
        if "\ufffd" in value or any(ord(char) < 32 and char not in "\n\r\t" for char in value):
            raise AnalysisValidationError("Повреждённый текст ответа")
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 12000):
            raise AnalysisValidationError(f"Недопустимая длина строки {path}")


def validate_result(document: dict, snapshot: dict, *, enrich: bool = False) -> dict:
    _check(document, RESULT_SCHEMA)
    output = copy.deepcopy(document)
    segments = {segment["source_segment_id"]: segment for segment in snapshot["segments"]}
    groups = {group["speaker_group_id"]: group for group in snapshot["groups"]}
    all_items = [("summary", output["summary"])]
    for category in ("topics", "decisions", "action_items", "open_questions", "key_moments"):
        all_items.extend((category, item) for item in output[category])
    for category, item in all_items:
        if item.get("text") and not item["evidence"]:
            raise AnalysisValidationError("Текстовое утверждение без свидетельства")
        texts = []
        for evidence in item["evidence"]:
            segment = segments.get(evidence["source_segment_id"])
            if segment is None or evidence["quote"] not in segment["text"]:
                raise AnalysisValidationError("Цитата не соответствует закреплённой ревизии")
            texts.append(evidence["quote"])
            if enrich:
                group = groups.get(segment.get("primary_group_id"))
                evidence.update(
                    start_ms=segment.get("start_ms"),
                    end_ms=segment.get("end_ms"),
                    speaker_label=group["label_snapshot"] if group else None,
                )
        if category == "action_items":
            if item["assignee_group_id"] is not None and item["assignee_group_id"] not in groups:
                raise AnalysisValidationError("Неизвестный идентификатор говорящего")
            for key in ("assignee_text", "due_text"):
                if item[key] is not None and (
                    not item[key].strip() or not any(item[key] in text for text in texts)
                ):
                    raise AnalysisValidationError("Ответственный или срок не подтверждён цитатой")
            assigned = item["assignee_group_id"]
            if assigned is not None:
                assignee_text = item["assignee_text"]
                label = groups[assigned]["label_snapshot"]
                explicit_label = assignee_text is not None and label in assignee_text
                first_person = assignee_text is not None and re.search(
                    r"\b(?:я|мне|мной)\b", assignee_text, flags=re.IGNORECASE
                )
                matching_speaker = any(
                    segments[evidence["source_segment_id"]].get("primary_group_id") == assigned
                    and assignee_text is not None
                    and assignee_text in evidence["quote"]
                    for evidence in item["evidence"]
                )
                if not assignee_text or not (explicit_label or first_person and matching_speaker):
                    raise AnalysisValidationError("Назначение группы не подтверждено цитатой")
        if any(source_id not in segments for source_id in item.get("supersedes", [])):
            raise AnalysisValidationError("Неизвестный источник отменённого решения")
        if enrich:
            item["id"] = category + "-" + digest(item)[:16]
            item["review_status"] = "unreviewed"
    if enrich:
        output.update(
            schema_version=SCHEMA_VERSION,
            revision_id=snapshot["revision_id"],
            revision_number=snapshot["revision_number"],
            review_status="unreviewed",
            semantic_acceptance="manual_required",
        )
    return output


def parse_result(content: str) -> dict:
    if not isinstance(content, str) or len(content) > 2_000_000 or "\ufffd" in content:
        raise AnalysisValidationError("Повреждённый ответ локальной модели")
    try:
        value = json.loads(content)
    except (ValueError, TypeError) as error:
        raise AnalysisValidationError("Модель не вернула чистый JSON") from error
    if not isinstance(value, dict):
        raise AnalysisValidationError("Модель не вернула JSON-объект")
    return value
