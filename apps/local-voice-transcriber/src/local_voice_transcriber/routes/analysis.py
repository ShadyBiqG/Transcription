"""Owner-scoped optional meeting analysis API; no ASR readiness dependency."""

from __future__ import annotations

import html
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..analysis.kimi import KIMI_FAILURE_MESSAGES
from ..analysis.models import (
    AnalysisConflictError,
    AnalysisDisabledError,
    AnalysisUnavailableError,
)
from ..auth import ApiError, CsrfSessionDependency, SessionDependency

router = APIRouter(tags=["analysis"])


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision_id: str = Field(min_length=1, max_length=128)
    profile_id: str = Field(
        default="default", min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$"
    )
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    allow_external: bool = Field(default=False, strict=True)


class EvidenceView(BaseModel):
    source_segment_id: str = Field(min_length=1, max_length=200)
    quote: str
    start_ms: int | None = Field(default=None, ge=0)
    end_ms: int | None = Field(default=None, ge=0)
    speaker_label: str | None = None


class ClaimView(BaseModel):
    id: str | None = None
    review_status: Literal["unreviewed"] = "unreviewed"
    text: str
    evidence: list[EvidenceView]
    status: str | None = None
    supersedes: list[str] = Field(default_factory=list)


class ActionView(BaseModel):
    id: str | None = None
    review_status: Literal["unreviewed"] = "unreviewed"
    description: str
    evidence: list[EvidenceView]
    assignee_group_id: str | None = None
    assignee_text: str | None = None
    due_text: str | None = None
    due_date: str | None = None
    status: str | None = None
    supersedes: list[str] = Field(default_factory=list)


class CoverageView(BaseModel):
    completed_chunks: int = Field(ge=0)
    total_chunks: int = Field(ge=0)
    source_segment_ids: list[str]


class ResultView(BaseModel):
    schema_version: str | int
    revision_id: str | None = None
    revision_number: int | None = None
    semantic_acceptance: Literal["manual_required"] = "manual_required"
    coverage: CoverageView | None = None
    model_id: str | None = None
    profile_hash: str | None = None
    summary: ClaimView
    topics: list[ClaimView]
    decisions: list[ClaimView]
    action_items: list[ActionView]
    open_questions: list[ClaimView]
    key_moments: list[ClaimView]
    warnings: list[str] = Field(default_factory=list)


def _owned(request: Request, job_id: str, owner_id: str) -> None:
    try:
        request.app.state.jobs_repository.get_job(job_id, owner_id)
    except KeyError as error:
        raise ApiError(404, "not_found", "Задание не найдено") from error


def _service(request: Request) -> Any:
    service = getattr(request.app.state, "analysis_service", None)
    if service is None:
        raise ApiError(503, "analysis_disabled", "Анализ встреч отключён")
    return service


def _call(service: Any, method: str, **kwargs: Any) -> Any:
    try:
        return getattr(service, method)(**kwargs)
    except KeyError as error:
        raise ApiError(404, "not_found", "Анализ или ревизия не найдены") from error
    except AnalysisDisabledError as error:
        raise ApiError(503, "analysis_disabled", "Анализ встреч отключён") from error
    except AnalysisUnavailableError as error:
        raise ApiError(
            503, "analysis_unavailable", "Анализ встреч временно недоступен"
        ) from error
    except AnalysisConflictError as error:
        raise ApiError(
            409, "analysis_conflict", "Запрос конфликтует с состоянием анализа"
        ) from error
    except ValueError as error:
        raise ApiError(422, "invalid_analysis_request", "Некорректные параметры анализа") from error
    except Exception as error:
        # Exception text may contain source text, paths, endpoints or prompts.
        raise ApiError(
            503, "analysis_unavailable", "Анализ встреч временно недоступен"
        ) from error


def _run_view(run: dict[str, Any], job_id: str) -> dict[str, Any]:
    keys = (
        "id",
        "status",
        "stage",
        "revision_id",
        "revision_number",
        "profile_id",
        "created_at",
        "started_at",
        "completed_at",
        "completed_chunks",
        "total_chunks",
        "attempt",
        "cancel_requested",
        "is_stale",
    )
    result = {key: run.get(key) for key in keys}
    result["review_status"] = "unreviewed"
    if run.get("error_code"):
        result["error_code"] = "analysis_failed"
        result["error_message"] = {
            "analysis_output_limit": (
                "Ответ модели превысил лимит длины. Анализ не опубликован."
            ),
            "analysis_invalid_response": (
                "Модель вернула некорректный или незавершённый ответ. Анализ не опубликован."
            ),
            "analysis_unavailable": (
                "Модель или ресурсы анализа недоступны. Попробуйте позже."
            ),
            "analysis_temporarily_unavailable": (
                "Модель не ответила вовремя. Попробуйте позже."
            ),
            **KIMI_FAILURE_MESSAGES,
        }.get(run["error_code"], "Анализ не завершён. Попробуйте повторить запуск.")
    else:
        result["error_code"] = None
        result["error_message"] = None
    result["result_url"] = f"/api/v1/jobs/{job_id}/analyses/{run['id']}/result"
    return result


def _result_view(value: Any) -> dict[str, Any]:
    try:
        result = ResultView.model_validate(value).model_dump()
    except (ValidationError, TypeError, ValueError) as error:
        raise ApiError(
            503, "analysis_invalid_result", "Результат анализа требует проверки"
        ) from error
    result["review_status"] = "unreviewed"
    return result


def _html_result(result: dict[str, Any], run: dict[str, Any]) -> str:
    esc = lambda value: html.escape(str(value), quote=True)  # noqa: E731
    parts = [
        "<!doctype html><html lang='ru'><meta charset='utf-8'>",
        "<title>Анализ встречи</title><main><h1>Анализ встречи</h1>",
        "<p>Черновик AI. Требуется проверка по исходной записи.</p>",
        f"<p>Ревизия: {esc(run.get('revision_number') or run['revision_id'])}</p>",
    ]
    sections = [
        ("Краткое резюме", [result["summary"]]),
        ("Темы", result["topics"]),
        ("Решения", result["decisions"]),
        ("Поручения", result["action_items"]),
        ("Открытые вопросы", result["open_questions"]),
        ("Ключевые моменты", result["key_moments"]),
    ]
    for title, items in sections:
        parts.append(f"<h2>{title}</h2><ul>")
        for item in items:
            parts.append(f"<li><p>{esc(item.get('text', item.get('description', '')))}</p>")
            if item.get("status"):
                status_label = {
                    "active": "Действует",
                    "cancelled": "Отменено",
                    "superseded": "Заменено поздним решением",
                    "conflict": "Есть противоречие",
                }.get(item["status"], "Требует проверки")
                parts.append(f"<p>{esc(status_label)}</p>")
            if item.get("supersedes"):
                parts.append(
                    f"<p>Изменяет ранее обсуждённое: {esc(', '.join(item['supersedes']))}</p>"
                )
            if "description" in item:
                parts.append(
                    f"<p>Ответственный: {esc(item.get('assignee_text') or 'не указан')}; "
                    f"срок: {esc(item.get('due_text') or 'не указан')}</p>"
                )
            for evidence in item["evidence"]:
                timestamp = (
                    f"{evidence['start_ms']} мс"
                    if evidence["start_ms"] is not None
                    else "не указан"
                )
                speaker = evidence.get("speaker_label") or "не указан"
                parts.append(
                    f"<blockquote>{esc(evidence['quote'])} "
                    f"<small>Фрагмент {esc(evidence['source_segment_id'])}; "
                    f"говорящий: {esc(speaker)}; таймкод: {esc(timestamp)}</small></blockquote>"
                )
            parts.append("</li>")
        parts.append("</ul>")
    parts.append("</main></html>")
    return "".join(parts)


@router.get("/api/v1/analysis/profiles")
def profiles(request: Request, session: SessionDependency) -> dict[str, Any]:
    service = getattr(request.app.state, "analysis_service", None)
    if service is None:
        return {"enabled": False, "items": []}
    try:
        items = service.available_profiles()
        items = [item for item in items if not item.get("admin_only") or session.role == "admin"]
        has_history = getattr(service, "has_history", None)
        history_available = not items and has_history is not None and has_history(session.user_id)
    except AnalysisDisabledError:
        return {"enabled": False, "items": []}
    except Exception as error:
        raise ApiError(
            503, "analysis_unavailable", "Анализ встреч временно недоступен"
        ) from error
    return {
        "enabled": bool(items),
        **({"history_available": True} if history_available else {}),
        "items": [
            {
                "id": item["id"],
                "label": item.get("label", item["id"]),
                "available": bool(item.get("available", True)),
                **({"external": True} if item.get("external") else {}),
            }
            for item in items
        ],
    }


@router.post("/api/v1/jobs/{job_id}/analyses", status_code=202)
def create_analysis(
    job_id: str,
    request: Request,
    session: CsrfSessionDependency,
    payload: Annotated[AnalysisRequest, Body()],
    header_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    _owned(request, job_id, session.user_id)
    if header_key is not None and header_key != payload.idempotency_key:
        raise ApiError(422, "invalid_analysis_request", "Ключи запроса не совпадают")
    run = _call(
        _service(request),
        "create_run",
        owner_id=session.user_id,
        job_id=job_id,
        revision_id=payload.revision_id,
        idempotency_key=payload.idempotency_key,
        profile_id=payload.profile_id,
        **({"allow_external": True} if payload.allow_external else {}),
    )
    return {"analysis": _run_view(run, job_id)}


@router.get("/api/v1/jobs/{job_id}/analyses")
def list_analyses(job_id: str, request: Request, session: SessionDependency) -> dict[str, Any]:
    _owned(request, job_id, session.user_id)
    items = _call(_service(request), "list_runs", owner_id=session.user_id, job_id=job_id)
    return {"items": [_run_view(item, job_id) for item in items]}


@router.get("/api/v1/jobs/{job_id}/analyses/{analysis_id}")
def get_analysis(
    job_id: str,
    analysis_id: str,
    request: Request,
    session: SessionDependency,
) -> dict[str, Any]:
    _owned(request, job_id, session.user_id)
    run = _call(
        _service(request),
        "get_run",
        owner_id=session.user_id,
        job_id=job_id,
        analysis_id=analysis_id,
    )
    return {"analysis": _run_view(run, job_id)}


@router.post("/api/v1/jobs/{job_id}/analyses/{analysis_id}/cancel")
def cancel_analysis(
    job_id: str,
    analysis_id: str,
    request: Request,
    session: CsrfSessionDependency,
) -> dict[str, Any]:
    _owned(request, job_id, session.user_id)
    run = _call(
        _service(request),
        "cancel_run",
        owner_id=session.user_id,
        job_id=job_id,
        analysis_id=analysis_id,
    )
    return {"analysis": _run_view(run, job_id)}


@router.get("/api/v1/jobs/{job_id}/analyses/{analysis_id}/result")
def analysis_result(
    job_id: str,
    analysis_id: str,
    request: Request,
    session: SessionDependency,
    format: Annotated[Literal["json", "html"], Query()] = "json",  # noqa: A002
) -> Any:
    _owned(request, job_id, session.user_id)
    service = _service(request)
    kwargs = {"owner_id": session.user_id, "job_id": job_id, "analysis_id": analysis_id}
    run = _run_view(_call(service, "get_run", **kwargs), job_id)
    result = _result_view(_call(service, "get_result", **kwargs))
    if format == "html":
        return HTMLResponse(
            _html_result(result, run),
            headers={
                "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )
    return {"analysis": run, "result": result}
