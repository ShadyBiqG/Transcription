"""Локальный ASR без сетевых вызовов и без зависимости от legacy-приложения."""

from .adapter import AsrRuntimeError, LocalModelPack, OfflineAsrAdapter, PackVerificationError
from .factory import create_asr_adapter
from .models import AsrRecognition, AsrSegment, AsrToken, AsrWord
from .timing import TokenWordProjector

__all__ = [
    "AsrRecognition",
    "AsrRuntimeError",
    "AsrSegment",
    "AsrToken",
    "AsrWord",
    "LocalModelPack",
    "OfflineAsrAdapter",
    "PackVerificationError",
    "TokenWordProjector",
    "create_asr_adapter",
]
