"""Run an optional deletion cleaner only inside an admitted, owned runtime."""

from __future__ import annotations

from collections.abc import Sequence

from ..analysis.models import AnalysisSettings
from ..resources import ResourceArbiter, ResourceBusyError, current_resource_owner
from .deletion import CleanableSegment, CleanDraftCandidate
from .local_llm import LocalLlamaCppDeletionCleaner


class ManagedTranscriptCleaner:
    """The outer ResourceAwareCleaner owns admission and fallback placement.

    A model process never survives a successful call. Failure to stop leaves
    its registered resource lease blocked instead of admitting another model.
    """

    def __init__(self, settings: AnalysisSettings, arbiter: ResourceArbiter,
                 *, request_timeout_seconds: float = 8.0) -> None:
        self._settings = settings
        self._arbiter = arbiter
        self._request_timeout_seconds = request_timeout_seconds

    def clean(self, segments: Sequence[CleanableSegment]) -> CleanDraftCandidate:
        from ..analysis.runtime import ManagedLlamaRuntime

        owner = current_resource_owner()
        if owner is None:
            raise RuntimeError("Локальный очиститель не получил допуск к ресурсам")
        runtime = ManagedLlamaRuntime(self._settings, self._arbiter, owner_id=owner)
        try:
            runtime.start()
            return LocalLlamaCppDeletionCleaner(
                runtime.endpoint, timeout_seconds=self._request_timeout_seconds,
            ).clean(segments)
        finally:
            try:
                runtime.stop()
            except Exception as error:
                raise ResourceBusyError("Не подтверждена остановка runtime очистителя") from error
