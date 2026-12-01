"""Select a locally verified engine without importing optional native runtimes."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .adapter import OfflineAsrAdapter
from .whisperx import OfflineWhisperXAdapter

if TYPE_CHECKING:
    from ..runtime.model_packs import AsrModelPacks


def create_asr_adapter(
    packs: AsrModelPacks, *, models_root: Path, device: str = "cpu",
    compute_type: str = "int8", batch_size: int = 4, threads: int = 4,
) -> OfflineAsrAdapter | OfflineWhisperXAdapter:
    if packs.engine == "whisperx":
        return OfflineWhisperXAdapter(
            packs, models_root=models_root, device=device, compute_type=compute_type,
            batch_size=batch_size, threads=threads,
        )
    return OfflineAsrAdapter(
        packs.asr, models_root=models_root, language=packs.language, vad_pack=packs.vad,
    )
