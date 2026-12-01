"""Безопасные health и readiness проверки без путей и секретов."""

from __future__ import annotations

from typing import Any

from .config import Settings
from .database import Database
from .jobs.dispatcher import WorkerState


def health_payload(
    settings: Settings,
    database: Database,
    *,
    worker_state: WorkerState = "stopped",
    require_worker: bool = False,
    asr_ready: bool = False,
    voice_index_ready: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Формирует публичный технический статус кандидата."""

    database_ok = database.ping()
    checks = {
        "database": "ok" if database_ok else "error",
        "worker": worker_state,
        "model_packs": "ready" if asr_ready else "unavailable",
        "voice_index": "ready" if voice_index_ready else "unavailable",
    }
    ready = database_ok and (not require_worker or (worker_state == "running" and asr_ready))
    return (
        {
            "status": "ok" if ready else "error",
            "service": "transcription-next",
            "instance_id": settings.instance_id,
            "checks": checks,
        },
        ready,
    )
