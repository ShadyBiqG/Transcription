"""An operator allowlist of immutable local ASR profiles and serial dispatch."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from ..jobs.models import Job, JobRun
from .model_packs import AsrModelPacks, ModelPackManifestError, load_asr_model_packs


def load_allowed_profiles(
    active_manifest: Path, allowed_manifests: tuple[Path, ...], *, models_root: Path,
) -> tuple[AsrModelPacks, ...]:
    paths = (active_manifest, *allowed_manifests)
    profiles = []
    seen_paths: set[Path] = set()
    for path in paths:
        resolved = path.resolve()
        try:
            resolved.relative_to(models_root.resolve())
        except ValueError as error:
            raise ModelPackManifestError("Профиль находится вне model root") from error
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        candidate = load_asr_model_packs(path, models_root=models_root)
        if any(p.profile_id == candidate.profile_id or p.asr.pack_id == candidate.asr.pack_id
               for p in profiles):
            raise ModelPackManifestError("Повторяющийся profile_id или ASR pack_id")
        if profiles and candidate.diarization != profiles[0].diarization:
            raise ModelPackManifestError("Разрешённые профили должны использовать один voice pack")
        profiles.append(candidate)
    return tuple(profiles)


class ProfileJobProcessor:
    """The existing single dispatcher calls exactly one approved processor per run."""

    def __init__(self, processors: Mapping[str, object]) -> None:
        self._processors = dict(processors)

    async def process(
        self, job: Job, run: JobRun, cancellation_requested: Callable[[], bool],
    ) -> None:
        processor = self._processors.get(run.asr_pack_id)
        if processor is None:
            # An old persisted queue item never silently switches to today's default.
            raise RuntimeError("Профиль этого запуска больше не разрешён")
        await processor.process(job, run, cancellation_requested)
