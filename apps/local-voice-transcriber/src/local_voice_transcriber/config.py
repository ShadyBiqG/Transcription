"""Конфигурация изолированного приложения-кандидата."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .analysis.models import AnalysisSettings
from .voice.models import MatchingThresholds, QualityPolicy


class ConfigurationError(ValueError):
    """Некорректная или небезопасная конфигурация приложения."""


def _as_bool(value: str, *, name: str) -> bool:
    normalized = value.strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"{name} должен иметь логическое значение")


def _as_positive_int(value: str, *, name: str, minimum: int = 1) -> int:
    try:
        result = int(value)
    except ValueError as error:
        raise ConfigurationError(f"{name} должен быть целым числом") from error
    if result < minimum:
        raise ConfigurationError(f"{name} должен быть не меньше {minimum}")
    return result


def _as_non_negative_float(value: str, *, name: str) -> float:
    try:
        result = float(value)
    except ValueError as error:
        raise ConfigurationError(f"{name} должен быть числом") from error
    if result < 0:
        raise ConfigurationError(f"{name} не может быть отрицательным")
    return result


def _optional_non_negative_float(value: str | None, *, name: str) -> float | None:
    if value is None or not value.strip():
        return None
    return _as_non_negative_float(value, name=name)


def _optional_path(
    value: str | None,
    *,
    name: str,
    root: Path,
    required_parent: Path | None = None,
) -> Path | None:
    if value is None or not value.strip():
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    path = path.resolve()
    if required_parent is not None:
        try:
            path.relative_to(required_parent)
        except ValueError as error:
            raise ConfigurationError(
                f"{name} должен находиться внутри {required_parent}"
            ) from error
    return path


def _optional_loopback_http_url(value: str | None, *, name: str) -> str | None:
    if value is None or not value.strip():
        return None
    parsed = urlparse(value.strip())
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
        raise ConfigurationError(f"{name} должен указывать только на локальный HTTP endpoint")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigurationError(f"{name} содержит неподдерживаемые компоненты")
    return value.strip().rstrip("/")


def _default_voice_matching_thresholds() -> MatchingThresholds:
    """Без калибровки сопоставление всегда остаётся в fail-closed состоянии."""

    return MatchingThresholds(
        candidate_max_distance=None,
        auto_max_distance=None,
        min_margin=None,
        min_intervals=1,
        min_coverage=0.0,
    )


def _default_app_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _analysis_settings(values: Mapping[str, str], *, root: Path, data_dir: Path,
                       models_dir: Path) -> AnalysisSettings:
    """Parse operational controls, never infer production acceptance thresholds."""

    def integer(key: str, default: int, minimum: int = 1) -> int:
        return _as_positive_int(values.get(key, str(default)), name=key, minimum=minimum)

    def seconds(key: str, default: float, *, allow_zero: bool = False) -> float:
        result = _as_non_negative_float(values.get(key, str(default)), name=key)
        if not math.isfinite(result) or (not allow_zero and result == 0):
            raise ConfigurationError(f"{key} должен быть конечным положительным числом")
        return result

    return AnalysisSettings(
        enabled=_as_bool(values.get("NEXT_ANALYSIS_ENABLED", "false"),
                         name="NEXT_ANALYSIS_ENABLED"),
        artifact_root=data_dir / "analysis",
        runtime_executable=_optional_path(values.get("NEXT_ANALYSIS_LLAMA_SERVER_PATH"),
                                         name="NEXT_ANALYSIS_LLAMA_SERVER_PATH", root=root),
        model_path=_optional_path(values.get("NEXT_ANALYSIS_MODEL_PATH"),
                                 name="NEXT_ANALYSIS_MODEL_PATH", root=models_dir),
        model_id=values.get("NEXT_ANALYSIS_MODEL_ID", "local-meeting-analysis").strip(),
        model_sha256=values.get("NEXT_ANALYSIS_MODEL_SHA256", "").strip() or None,
        profile_id=values.get("NEXT_ANALYSIS_PROFILE_ID", "default").strip(),
        port=integer("NEXT_ANALYSIS_PORT", 18084),
        context_tokens=integer("NEXT_ANALYSIS_CONTEXT_TOKENS", 8192),
        input_tokens=integer("NEXT_ANALYSIS_INPUT_TOKENS", 4096),
        output_tokens=integer("NEXT_ANALYSIS_OUTPUT_TOKENS", 1536),
        token_reserve=integer("NEXT_ANALYSIS_TOKEN_RESERVE", 512),
        threads=integer("NEXT_ANALYSIS_THREADS", 8),
        request_timeout_seconds=seconds("NEXT_ANALYSIS_REQUEST_TIMEOUT_SECONDS", 120),
        startup_timeout_seconds=seconds("NEXT_ANALYSIS_STARTUP_TIMEOUT_SECONDS", 120),
        shutdown_timeout_seconds=seconds("NEXT_ANALYSIS_SHUTDOWN_TIMEOUT_SECONDS", 10),
        lease_seconds=integer("NEXT_ANALYSIS_LEASE_SECONDS", 30),
        heartbeat_seconds=seconds("NEXT_ANALYSIS_HEARTBEAT_SECONDS", 5),
        max_attempts=integer("NEXT_ANALYSIS_MAX_ATTEMPTS", 2),
        retry_backoff_seconds=seconds("NEXT_ANALYSIS_RETRY_BACKOFF_SECONDS", 5,
                                     allow_zero=True),
        overlap_segments=integer("NEXT_ANALYSIS_OVERLAP_SEGMENTS", 2, minimum=0),
        resource_policy_acknowledged=_as_bool(
            values.get("NEXT_ANALYSIS_RESOURCE_POLICY_ACKNOWLEDGED", "false"),
            name="NEXT_ANALYSIS_RESOURCE_POLICY_ACKNOWLEDGED"),
        system_prompt=values.get("NEXT_ANALYSIS_SYSTEM_PROMPT", AnalysisSettings().system_prompt),
    )


@dataclass(frozen=True, slots=True)
class Settings:
    """Параметры, не пересекающиеся с legacy-сервисом."""

    data_dir: Path
    database_path: Path
    host: str
    port: int
    instance_id: str
    cookie_secure: bool
    session_ttl_days: int
    auth_rate_limit: int
    zeusdb_dir: Path | None = None
    models_dir: Path | None = None
    asr_manifest_path: Path | None = None
    ffmpeg_path: Path | None = None
    cleaner_enabled: bool = False
    max_upload_bytes: int = 0
    asr_device: str = "cpu"
    asr_compute_type: str = "int8"
    asr_batch_size: int = 4
    asr_threads: int = 4
    allowed_asr_manifests: tuple[Path, ...] = ()
    diarization_device: str = "cpu"
    diarization_threads: int = 4
    diarization_num_speakers: int | None = None
    diarization_min_speakers: int | None = None
    diarization_max_speakers: int | None = None
    cleaner_model_path: Path | None = None
    cleaner_llama_server_path: Path | None = None
    cleaner_endpoint: str | None = None
    analysis: AnalysisSettings = field(default_factory=AnalysisSettings)
    voice_matching_thresholds: MatchingThresholds = field(
        default_factory=_default_voice_matching_thresholds
    )
    voice_auto_assign_profile_ids: frozenset[str] = frozenset()
    cookie_name: str = "local_voice_transcriber_session"
    csrf_cookie_name: str = "local_voice_transcriber_csrf"
    csrf_header_name: str = "X-CSRF-Token"

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        app_root: Path | None = None,
    ) -> Settings:
        values = os.environ if environ is None else environ
        root = (app_root or _default_app_root()).resolve()
        data_dir = Path(values.get("NEXT_DATA_DIR", root / "data")).expanduser()
        if not data_dir.is_absolute():
            data_dir = root / data_dir
        data_dir = data_dir.resolve()

        database_value = values.get("NEXT_DATABASE_PATH")
        database_path = data_dir / "transcription-next.sqlite3"
        if database_value:
            database_path = Path(database_value).expanduser()
            if not database_path.is_absolute():
                database_path = root / database_path
            database_path = database_path.resolve()

        try:
            database_path.relative_to(data_dir)
        except ValueError as error:
            raise ConfigurationError(
                "NEXT_DATABASE_PATH должен находиться внутри NEXT_DATA_DIR"
            ) from error

        zeusdb_dir = data_dir / "zeusdb"
        zeusdb_value = values.get("NEXT_ZEUSDB_DIR")
        if zeusdb_value:
            zeusdb_dir = Path(zeusdb_value).expanduser()
            if not zeusdb_dir.is_absolute():
                zeusdb_dir = root / zeusdb_dir
            zeusdb_dir = zeusdb_dir.resolve()
        try:
            zeusdb_dir.relative_to(data_dir)
        except ValueError as error:
            raise ConfigurationError(
                "NEXT_ZEUSDB_DIR должен находиться внутри NEXT_DATA_DIR"
            ) from error

        models_dir = data_dir / "models"
        models_value = values.get("NEXT_MODELS_DIR")
        if models_value:
            models_dir = Path(models_value).expanduser()
            if not models_dir.is_absolute():
                models_dir = root / models_dir
            models_dir = models_dir.resolve()
        try:
            models_dir.relative_to(data_dir)
        except ValueError as error:
            raise ConfigurationError(
                "NEXT_MODELS_DIR должен находиться внутри NEXT_DATA_DIR"
            ) from error

        asr_manifest_path: Path | None = None
        manifest_value = values.get("NEXT_ASR_MANIFEST", "").strip()
        if manifest_value:
            asr_manifest_path = Path(manifest_value).expanduser()
            if not asr_manifest_path.is_absolute():
                asr_manifest_path = models_dir / asr_manifest_path
            asr_manifest_path = asr_manifest_path.resolve()
            try:
                asr_manifest_path.relative_to(models_dir)
            except ValueError as error:
                raise ConfigurationError(
                    "NEXT_ASR_MANIFEST должен находиться внутри NEXT_MODELS_DIR"
                ) from error

        ffmpeg_path: Path | None = None
        ffmpeg_value = values.get("NEXT_FFMPEG_PATH", "").strip()
        if ffmpeg_value:
            ffmpeg_path = Path(ffmpeg_value).expanduser()
            if not ffmpeg_path.is_absolute():
                ffmpeg_path = root / ffmpeg_path
            ffmpeg_path = ffmpeg_path.resolve()

        cleaner_model_path = _optional_path(
            values.get("NEXT_CLEANER_MODEL_PATH"),
            name="NEXT_CLEANER_MODEL_PATH",
            root=models_dir,
            required_parent=models_dir,
        )
        cleaner_llama_server_path = _optional_path(
            values.get("NEXT_CLEANER_LLAMA_SERVER_PATH"),
            name="NEXT_CLEANER_LLAMA_SERVER_PATH",
            root=root,
        )
        cleaner_endpoint = _optional_loopback_http_url(
            values.get("NEXT_CLEANER_ENDPOINT"),
            name="NEXT_CLEANER_ENDPOINT",
        )

        host = values.get("NEXT_HOST", "127.0.0.1").strip()
        if not host:
            raise ConfigurationError("NEXT_HOST не может быть пустым")
        instance_id = values.get("NEXT_INSTANCE_ID", "transcription-next-candidate").strip()
        if not instance_id:
            raise ConfigurationError("NEXT_INSTANCE_ID не может быть пустым")
        try:
            voice_matching_thresholds = MatchingThresholds(
                candidate_max_distance=_optional_non_negative_float(
                    values.get("NEXT_VOICE_CANDIDATE_MAX_DISTANCE"),
                    name="NEXT_VOICE_CANDIDATE_MAX_DISTANCE",
                ),
                auto_max_distance=_optional_non_negative_float(
                    values.get("NEXT_VOICE_AUTO_MAX_DISTANCE"),
                    name="NEXT_VOICE_AUTO_MAX_DISTANCE",
                ),
                min_margin=_optional_non_negative_float(
                    values.get("NEXT_VOICE_MIN_MARGIN"),
                    name="NEXT_VOICE_MIN_MARGIN",
                ),
                min_intervals=_as_positive_int(
                    values.get("NEXT_VOICE_MIN_INTERVALS", "1"),
                    name="NEXT_VOICE_MIN_INTERVALS",
                ),
                min_coverage=_as_non_negative_float(
                    values.get("NEXT_VOICE_MIN_COVERAGE", "0"),
                    name="NEXT_VOICE_MIN_COVERAGE",
                ),
                quality_policy=QualityPolicy(
                    min_duration_ms=_as_positive_int(
                        values.get("NEXT_VOICE_MIN_DURATION_MS", "1000"),
                        name="NEXT_VOICE_MIN_DURATION_MS",
                        minimum=0,
                    ),
                    min_quality_score=_as_non_negative_float(
                        values.get("NEXT_VOICE_MIN_QUALITY", "0.01"),
                        name="NEXT_VOICE_MIN_QUALITY",
                    ),
                    min_speech_ratio=_as_non_negative_float(
                        values.get("NEXT_VOICE_MIN_SPEECH_RATIO", "0"),
                        name="NEXT_VOICE_MIN_SPEECH_RATIO",
                    ),
                ),
                calibrated=_as_bool(
                    values.get("NEXT_VOICE_CALIBRATED", "false"),
                    name="NEXT_VOICE_CALIBRATED",
                ),
                auto_assign_enabled=_as_bool(
                    values.get("NEXT_VOICE_AUTO_ASSIGN_ENABLED", "false"),
                    name="NEXT_VOICE_AUTO_ASSIGN_ENABLED",
                ),
            )
        except ValueError as error:
            raise ConfigurationError(f"Некорректны параметры voice matching: {error}") from error
        voice_auto_assign_profile_ids = frozenset(
            profile_id.strip()
            for profile_id in values.get("NEXT_VOICE_AUTO_ASSIGN_PROFILE_IDS", "").split(",")
            if profile_id.strip()
        )
        if any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", profile_id)
               for profile_id in voice_auto_assign_profile_ids):
            raise ConfigurationError("Некорректный NEXT_VOICE_AUTO_ASSIGN_PROFILE_IDS")
        asr_device = values.get("NEXT_ASR_DEVICE", "cpu").strip()
        diarization_device = values.get("NEXT_DIARIZATION_DEVICE", "cpu").strip()
        if diarization_device not in {"cpu", "cuda"}:
            raise ConfigurationError("NEXT_DIARIZATION_DEVICE должен быть cpu или cuda")
        speaker_limits = {}
        for name in ("num_speakers", "min_speakers", "max_speakers"):
            key = "NEXT_DIARIZATION_" + name.upper()
            value = values.get(key, "").strip()
            speaker_limits[name] = _as_positive_int(value, name=key) if value else None
        exact, minimum, maximum = (
            speaker_limits["num_speakers"], speaker_limits["min_speakers"],
            speaker_limits["max_speakers"],
        )
        if minimum and maximum and minimum > maximum:
            raise ConfigurationError("Минимум спикеров превышает максимум")
        if exact and ((minimum and exact < minimum) or (maximum and exact > maximum)):
            raise ConfigurationError("Число спикеров находится вне заданного диапазона")
        allowed_asr_manifests = tuple(
            path for item in values.get("NEXT_ALLOWED_ASR_MANIFESTS", "").split(",")
            if item.strip()
            for path in [_optional_path(
                item.strip(), name="NEXT_ALLOWED_ASR_MANIFESTS", root=models_dir,
                required_parent=models_dir,
            )] if path is not None
        )
        asr_compute_type = values.get("NEXT_ASR_COMPUTE_TYPE", "int8").strip()
        if asr_device not in {"cpu", "cuda"}:
            raise ConfigurationError("NEXT_ASR_DEVICE должен быть cpu или cuda")
        if asr_compute_type not in {"int8", "float32", "float16", "int8_float16"}:
            raise ConfigurationError("Неподдерживаемый NEXT_ASR_COMPUTE_TYPE")
        if asr_device == "cpu" and asr_compute_type in {"float16", "int8_float16"}:
            raise ConfigurationError("CPU требует int8 или float32")
        return cls(
            data_dir=data_dir,
            database_path=database_path,
            host=host,
            port=_as_positive_int(values.get("NEXT_PORT", "8010"), name="NEXT_PORT"),
            instance_id=instance_id,
            asr_device=asr_device,
            allowed_asr_manifests=allowed_asr_manifests,
            diarization_device=diarization_device,
            diarization_threads=_as_positive_int(
                values.get("NEXT_DIARIZATION_THREADS", "4"), name="NEXT_DIARIZATION_THREADS"
            ),
            diarization_num_speakers=exact,
            diarization_min_speakers=minimum,
            diarization_max_speakers=maximum,
            asr_compute_type=asr_compute_type,
            asr_batch_size=_as_positive_int(
                values.get("NEXT_ASR_BATCH_SIZE", "4"), name="NEXT_ASR_BATCH_SIZE"
            ),
            asr_threads=_as_positive_int(
                values.get("NEXT_ASR_THREADS", "4"), name="NEXT_ASR_THREADS"
            ),
            cookie_secure=_as_bool(
                values.get("NEXT_COOKIE_SECURE", "false"), name="NEXT_COOKIE_SECURE"
            ),
            session_ttl_days=_as_positive_int(
                values.get("NEXT_SESSION_TTL_DAYS", "14"), name="NEXT_SESSION_TTL_DAYS"
            ),
            auth_rate_limit=_as_positive_int(
                values.get("NEXT_AUTH_RATE_LIMIT", "10"), name="NEXT_AUTH_RATE_LIMIT"
            ),
            max_upload_bytes=_as_positive_int(
                values.get("NEXT_MAX_UPLOAD_BYTES", "0"), name="NEXT_MAX_UPLOAD_BYTES", minimum=0,
            ),
            zeusdb_dir=zeusdb_dir,
            models_dir=models_dir,
            asr_manifest_path=asr_manifest_path,
            ffmpeg_path=ffmpeg_path,
            cleaner_enabled=_as_bool(
                values.get("NEXT_CLEANER_ENABLED", "false"),
                name="NEXT_CLEANER_ENABLED",
            ),
            cleaner_model_path=cleaner_model_path,
            cleaner_llama_server_path=cleaner_llama_server_path,
            cleaner_endpoint=cleaner_endpoint,
            analysis=_analysis_settings(
                values, root=root, data_dir=data_dir, models_dir=models_dir,
            ),
            voice_matching_thresholds=voice_matching_thresholds,
            voice_auto_assign_profile_ids=voice_auto_assign_profile_ids,
        )
