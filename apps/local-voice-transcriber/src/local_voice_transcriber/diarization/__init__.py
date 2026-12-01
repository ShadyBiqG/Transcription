"""Неизменяемое связывание ASR-отрезков с результатами диаризации."""

from .community import (
    CommunityDiarizationAdapter,
    CommunityDiarizationEvidence,
    CommunityDiarizationParameters,
)
from .mapping import DiarizationMapper
from .models import (
    AsrSegmentReference,
    DiarizationInterval,
    DiarizationLink,
    MappingPolicy,
    SegmentDiarizationMapping,
)
from .nemotron import (
    NemotronDiarizationAdapter,
    NemotronDiarizationEvidence,
    NemotronDiarizationParameters,
)
from .sherpa import (
    DiarizationPackVerificationError,
    DiarizationParameters,
    DiarizationRuntimeError,
    LocalDiarizationPack,
    SherpaDiarizationAdapter,
)

__all__ = [
    "AsrSegmentReference",
    "CommunityDiarizationAdapter",
    "CommunityDiarizationEvidence",
    "CommunityDiarizationParameters",
    "DiarizationInterval",
    "DiarizationLink",
    "DiarizationMapper",
    "DiarizationPackVerificationError",
    "DiarizationParameters",
    "DiarizationRuntimeError",
    "LocalDiarizationPack",
    "MappingPolicy",
    "NemotronDiarizationAdapter",
    "NemotronDiarizationEvidence",
    "NemotronDiarizationParameters",
    "SherpaDiarizationAdapter",
    "SegmentDiarizationMapping",
]
