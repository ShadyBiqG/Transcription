"""WhisperX candidate: only pinned local files, never model identifiers from the network."""

from __future__ import annotations

import math
import os
import wave
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from unittest.mock import patch

from .adapter import AsrRuntimeError, OfflineAsrAdapter, PackVerificationError
from .models import AsrRecognition, AsrSegment, AsrWord

if TYPE_CHECKING:
    from ..runtime.model_packs import AsrModelPacks


class WhisperRuntime(Protocol):
    def recognize(self, wav_path: Path) -> Mapping[str, Any]: ...


class OfflineWhisperXAdapter:
    """Same pipeline contract as GigaAM; alignment failures never invent word timestamps."""

    def __init__(
        self, packs: AsrModelPacks, *, models_root: Path,
        device: str = "cpu", compute_type: str = "int8", batch_size: int = 4,
        threads: int = 4, loader: Callable[[], WhisperRuntime] | None = None,
    ) -> None:
        self.packs = packs
        self._root = models_root
        self._loader = loader or (
            lambda: _load_runtime(packs, device, compute_type, batch_size, threads)
        )
        self._runtime: WhisperRuntime | None = None

    def verify_packs(self) -> None:
        packs = self.packs
        if packs.vad is None or packs.alignment is None or packs.tokenizer is None:
            raise PackVerificationError("WhisperX требует VAD, alignment и tokenizer packs")
        verifier = OfflineAsrAdapter(packs.asr, models_root=self._root, language=packs.language)
        for pack in (packs.asr, packs.vad, packs.alignment, packs.tokenizer):
            verifier._verify_pack(pack)
            # Native loaders discover optional configuration/weight files by name.
            # Checking only the manifest entries would permit an unverified optional
            # model.safetensors to override the verified pytorch_model.bin.
            discovered = {
                path.relative_to(pack.directory).as_posix()
                for path in pack.directory.rglob("*") if path.is_file()
            }
            if discovered != set(pack.files):
                raise PackVerificationError("WhisperX pack содержит файлы вне манифеста")
        if not {"model.safetensors", "pytorch_model.bin"}.intersection(packs.alignment.files):
            raise PackVerificationError("Alignment pack не содержит проверенные веса")
        required = {
            packs.asr.directory: ("model.bin", "config.json", "tokenizer.json"),
            packs.vad.directory: ("pytorch_model.bin",),
            packs.alignment.directory: ("config.json", "preprocessor_config.json", "vocab.json"),
        }
        for directory, names in required.items():
            for name in names:
                pack = next(p for p in (packs.asr, packs.vad, packs.alignment)
                            if p.directory == directory)
                if name not in pack.files:
                    raise PackVerificationError(f"Обязательный файл WhisperX отсутствует: {name}")
        for language in {"english", "russian" if packs.language == "ru" else "english"}:
            for name in (
                "collocations.tab", "sent_starters.txt", "abbrev_types.txt", "ortho_context.tab"
            ):
                relative = f"tokenizers/punkt_tab/{language}/{name}"
                if relative not in packs.tokenizer.files:
                    raise PackVerificationError("Локальный NLTK punkt_tab pack неполон")

    def preflight(self) -> None:
        self.verify_packs()
        try:
            self._runtime = self._loader()
        except Exception as error:
            raise AsrRuntimeError("Локальный WhisperX runtime не удалось загрузить") from error

    def transcribe(self, wav_path: Path) -> AsrRecognition:
        self.verify_packs()
        try:
            with wave.open(str(wav_path), "rb") as audio:
                format_ = (audio.getframerate(), audio.getnchannels(), audio.getsampwidth())
                if format_ != (16000, 1, 2):
                    raise ValueError("WhisperX требует PCM16 mono 16 kHz")
            if self._runtime is None:
                self._runtime = self._loader()
            result = self._runtime.recognize(wav_path)
            segments = tuple(
                _convert_segment(item) for item in result["segments"] if item["text"].strip()
            )
            return AsrRecognition(language=self.packs.language, segments=segments)
        except Exception as error:
            raise AsrRuntimeError("Локальное WhisperX-распознавание завершилось ошибкой") from error


def _milliseconds(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("Некорректная временная метка WhisperX")
    return round(value * 1000)


def _convert_segment(raw: Mapping[str, Any]) -> AsrSegment:
    start, end = _milliseconds(raw["start"]), _milliseconds(raw["end"])
    words = []
    for word in raw.get("words", ()):
        if "start" not in word or "end" not in word or not str(word.get("word", "")).strip():
            continue
        first, last = _milliseconds(word["start"]), _milliseconds(word["end"])
        if start <= first <= last <= end:
            words.append(AsrWord(text=word["word"], start_ms=first, end_ms=last))
    return AsrSegment(
        start_ms=start, end_ms=end, text=raw["text"].strip(), confidence=None,
        tokens=(), words=tuple(words), word_timing_status="available" if words else "unavailable",
    )


def _load_runtime(
    packs: AsrModelPacks, device: str, compute_type: str, batch_size: int, threads: int,
) -> WhisperRuntime:
    # Pyannote otherwise enables usage telemetry; all processing stays on this host.
    os.environ["PYANNOTE_METRICS_ENABLED"] = "0"
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import numpy as np
    import torch
    import whisperx
    from nltk.tokenize.punkt import PunktSentenceTokenizer
    from whisperx.vads.pyannote import Pyannote

    assert packs.vad is not None and packs.alignment is not None and packs.tokenizer is not None
    vad = Pyannote(
        torch.device(device), model_fp=str(packs.vad.directory / "pytorch_model.bin"),
        vad_onset=packs.vad_onset,
    )
    model = whisperx.load_model(
        str(packs.asr.directory), device=device, compute_type=compute_type,
        language=packs.language, local_files_only=True, threads=threads, vad_model=vad,
        vad_options={"vad_onset": packs.vad_onset, "vad_offset": packs.vad_offset,
                     "chunk_size": packs.chunk_size},
    )
    alignment, metadata = whisperx.load_align_model(
        language_code=packs.language, device=device,
        model_name=str(packs.alignment.directory), model_cache_only=True,
    )

    def local_sentence_tokenizer(resource: str) -> Any:
        # WhisperX catches LookupError and calls nltk.download. Raise a different exception
        # and load parameters directly from our checked pack, bypassing every global cache.
        from nltk.tabdata import PunktDecoder
        from nltk.tokenize.punkt import PunktParameters

        language = resource.split("/")[-1].removesuffix(".pickle")
        if language not in {"english", "russian"}:
            raise AsrRuntimeError("Язык NLTK отсутствует в локальном пакете")
        directory = packs.tokenizer.directory / "tokenizers" / "punkt_tab" / language
        decoder = PunktDecoder()
        parameters = PunktParameters()
        try:
            with (directory / "collocations.tab").open(encoding="utf-8") as stream:
                parameters.collocations = decoder.tab2tups(stream)
            with (directory / "sent_starters.txt").open(encoding="utf-8") as stream:
                parameters.sent_starters = decoder.txt2set(stream)
            with (directory / "abbrev_types.txt").open(encoding="utf-8") as stream:
                parameters.abbrev_types = decoder.txt2set(stream)
            with (directory / "ortho_context.tab").open(encoding="utf-8") as stream:
                parameters.ortho_context = decoder.tab2intdict(stream)
        except OSError as error:
            raise AsrRuntimeError("Локальные данные NLTK недоступны") from error
        return PunktSentenceTokenizer(parameters)

    class Runtime:
        def recognize(self, wav_path: Path) -> Mapping[str, Any]:
            with wave.open(str(wav_path), "rb") as stream:
                audio = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2")
                audio = audio.astype(np.float32) / 32768.0
            result = model.transcribe(audio, batch_size=batch_size, chunk_size=packs.chunk_size)
            if not result["segments"]:
                return result
            with patch("whisperx.alignment.nltk_load", side_effect=local_sentence_tokenizer):
                return whisperx.align(result["segments"], alignment, metadata, audio, device)

    return Runtime()
