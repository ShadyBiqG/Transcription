"""Owner-scoped analysis commands without model calls or editor writes."""

from __future__ import annotations

import re
from dataclasses import asdict

from .kimi import KIMI_PROFILE_ID, KimiConnectionStore
from .models import (  # Re-exported for the route boundary.
    AnalysisConflictError,
    AnalysisDisabledError,
    AnalysisSettings,
    AnalysisUnavailableError,
)
from .publisher import AnalysisPublisher
from .repository import AnalysisRepository

__all__ = [
    "AnalysisService",
    "AnalysisConflictError",
    "AnalysisDisabledError",
    "AnalysisUnavailableError",
]


class AnalysisService:
    def __init__(
        self, repository: AnalysisRepository, editor_repository, settings: AnalysisSettings,
        *, kimi: KimiConnectionStore | None = None,
    ) -> None:
        self.repository = repository
        self.editor_repository = editor_repository
        self.settings = settings
        self.kimi = kimi
        self.publisher = AnalysisPublisher(
            settings.artifact_root or repository.database_path.parent / "analysis"
        )

    def available_profiles(self) -> list[dict]:
        profiles = []
        if self.settings.enabled:
            available = True
            try:
                self.settings.validate()
            except (AnalysisUnavailableError, ValueError):
                available = False
            profiles.append({
                "id": self.settings.profile_id,
                "label": "Локальный анализ встречи",
                "model_id": self.settings.model_id,
                "available": available,
                "review_required": True,
            })
        connection = self.kimi.get() if self.kimi is not None else None
        if connection is not None:
            profiles.append({
                "id": KIMI_PROFILE_ID,
                "label": "Kimi · облачный анализ",
                "model_id": connection.model_id,
                "available": True,
                "external": True,
                "admin_only": not connection.allow_users,
                "review_required": True,
            })
        return profiles

    def create_run(
        self,
        *,
        owner_id: str,
        job_id: str,
        revision_id: str,
        idempotency_key: str,
        profile_id: str = "default",
        allow_external: bool = False,
    ) -> dict:
        # Owner lookup precedes configuration errors, avoiding cross-owner existence leaks.
        revision = self.editor_repository.get_revision(
            owner_id=owner_id, job_id=job_id, revision_id=revision_id
        )
        settings = self.settings
        if profile_id == KIMI_PROFILE_ID and self.kimi is not None:
            connection = self.kimi.get()
            if connection is None or not self.kimi.authorizes(connection, owner_id):
                raise AnalysisUnavailableError("Профиль Kimi недоступен")
            if not allow_external:
                raise ValueError("Подтвердите отправку текста выбранной ревизии в Kimi")
            settings = self.kimi.settings(connection)
        settings.validate()
        if profile_id != settings.profile_id:
            raise ValueError("Неизвестный профиль анализа")
        if not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", idempotency_key):
            raise ValueError("Некорректный ключ повторного запроса")
        if not any(segment.text.strip() for segment in revision.segments):
            raise ValueError("В выбранной ревизии нет текста")
        snapshot = {
            "revision_id": revision.info.id,
            "revision_number": revision.info.number,
            "job_run_id": revision.info.job_run_id,
            "groups": [asdict(group) for group in revision.groups],
            "segments": [],
        }
        for segment in revision.segments:
            source = asdict(segment)
            source["primary_group_id"] = revision.effective_primary_group_id(segment)
            snapshot["segments"].append(source)
        row = self.repository.create(
            owner_id=owner_id,
            job_id=job_id,
            snapshot=snapshot,
            profile=settings.profile(),
            idempotency_key=idempotency_key,
            max_attempts=settings.max_attempts,
        )
        return self.repository.public(row)

    def list_runs(self, *, owner_id: str, job_id: str) -> list[dict]:
        return [
            self.repository.public(row)
            for row in self.repository.list(owner_id=owner_id, job_id=job_id)
        ]

    def has_history(self, owner_id: str) -> bool:
        return self.repository.has_history(owner_id)

    def get_run(self, *, owner_id: str, job_id: str, analysis_id: str) -> dict:
        row = self.repository.get(owner_id=owner_id, job_id=job_id, analysis_id=analysis_id)
        output = self.repository.public(row)
        current = self.editor_repository.get_current_revision(owner_id=owner_id, job_id=job_id)
        output["is_stale"] = current.info.id != row["revision_id"]
        return output

    def cancel_run(self, *, owner_id: str, job_id: str, analysis_id: str) -> dict:
        return self.repository.public(
            self.repository.cancel(owner_id=owner_id, job_id=job_id, analysis_id=analysis_id)
        )

    def get_result(self, *, owner_id: str, job_id: str, analysis_id: str) -> dict:
        manifest = self.repository.artifact(
            owner_id=owner_id, job_id=job_id, analysis_id=analysis_id
        )
        return self.publisher.load_result(manifest)

    def get_result_html(self, *, owner_id: str, job_id: str, analysis_id: str) -> str:
        manifest = self.repository.artifact(
            owner_id=owner_id, job_id=job_id, analysis_id=analysis_id
        )
        return self.publisher.read(manifest, "result.html").decode("utf-8")
