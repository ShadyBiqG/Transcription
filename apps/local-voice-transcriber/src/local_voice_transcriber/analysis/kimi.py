"""Server-side connection and bounded JSON requests for the Kimi API Platform."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

import httpx

from ..database import Database
from .models import (
    AnalysisOutputLimitError,
    AnalysisSettings,
    AnalysisTransientError,
    AnalysisUnavailableError,
    AnalysisValidationError,
)
from .secret_protection import SecretProtectionError, protect_secret, unprotect_secret
from .validation import parse_result

KIMI_PROFILE_ID = "kimi-cloud"
KIMI_ENDPOINT = "https://api.moonshot.ai/v1/chat/completions"
KIMI_MODELS_ENDPOINT = "https://api.moonshot.ai/v1/models"
KimiModel = Literal["kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"]

KIMI_FAILURE_MESSAGES = {
    "kimi_authentication_failed": "Kimi отклонила ключ. Проверьте ключ Kimi API Platform.",
    "kimi_access_denied": "Kimi отказала в доступе. Проверьте права ключа и разрешённые IP.",
    "kimi_model_unavailable": "Выбранная модель недоступна для этого ключа Kimi.",
    "kimi_quota_exhausted": "Квота Kimi исчерпана. Проверьте баланс и лимиты проекта.",
    "kimi_rate_limited": "Kimi ограничила частоту запросов. Повторите позже.",
    "kimi_overloaded": "Модель Kimi сейчас перегружена. Повторите позже.",
    "kimi_service_unavailable": "Kimi временно недоступна. Повторите позже.",
    "kimi_timed_out": "Ответ Kimi не получен вовремя. Повторите проверку или анализ.",
    "kimi_connection_failed": "Сервер не смог подключиться к Kimi по HTTPS.",
    "kimi_request_rejected": "Kimi отклонила запрос к выбранной модели.",
    "kimi_key_unavailable": "Windows не смогла открыть сохранённый ключ. Сохраните ключ повторно.",
}


class KimiRequestError(AnalysisUnavailableError):
    def __init__(self, code: str) -> None:
        super().__init__(KIMI_FAILURE_MESSAGES[code])
        self.code = code


class KimiTemporaryError(AnalysisTransientError):
    def __init__(self, code: str) -> None:
        super().__init__(KIMI_FAILURE_MESSAGES[code])
        self.code = code


@dataclass(frozen=True, slots=True)
class KimiAnalysisSettings(AnalysisSettings):
    enabled: bool = True
    provider: str = "kimi"
    connection_id: str = ""
    profile_id: str = KIMI_PROFILE_ID
    model_id: str = "kimi-k3.1-pro"
    resource_policy_acknowledged: bool = True
    context_tokens: int = 65_536
    input_tokens: int = 40_000
    output_tokens: int = 8_192
    poll_seconds: float = 1.0

    def validate(self, *, require_files: bool = True) -> None:
        if not self.connection_id:
            raise AnalysisUnavailableError("Подключение Kimi не настроено")
        AnalysisSettings.validate(self, require_files=False)


@dataclass(frozen=True, slots=True)
class KimiConnection:
    id: str
    model_id: str
    allow_users: bool


class KimiConnectionStore:
    def __init__(self, database: Database, artifact_root: Path | None) -> None:
        self.database = database
        self.artifact_root = artifact_root

    def migrate(self) -> None:
        with self.database.connection() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS next_kimi_connection ("
                "singleton INTEGER PRIMARY KEY CHECK (singleton=1), "
                "id TEXT NOT NULL, model_id TEXT NOT NULL, encrypted_key BLOB NOT NULL, "
                "allow_users INTEGER NOT NULL CHECK (allow_users IN (0,1)))"
            )

    def get(self) -> KimiConnection | None:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT id, model_id, allow_users FROM next_kimi_connection WHERE singleton=1"
            ).fetchone()
        if row is None:
            return None
        return KimiConnection(row["id"], row["model_id"], bool(row["allow_users"]))

    def settings(self, connection: KimiConnection) -> KimiAnalysisSettings:
        return KimiAnalysisSettings(
            artifact_root=self.artifact_root, connection_id=connection.id,
            model_id=connection.model_id,
        )

    def save(self, model_id: KimiModel, token: str | None, *, allow_users: bool) -> KimiConnection:
        encrypted_key = protect_secret(token) if token is not None else None
        saved = KimiConnection(uuid4().hex, model_id, allow_users)
        with self.database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if encrypted_key is None:
                current = connection.execute(
                    "SELECT id, model_id, allow_users FROM next_kimi_connection WHERE singleton=1"
                ).fetchone()
                if current is None:
                    raise ValueError("Введите API-ключ Kimi")
                if current["model_id"] == model_id and bool(current["allow_users"]) == allow_users:
                    return KimiConnection(current["id"], model_id, allow_users)
                connection.execute(
                    "UPDATE next_kimi_connection SET id=?,model_id=?,allow_users=? "
                    "WHERE singleton=1",
                    (saved.id, saved.model_id, allow_users),
                )
            else:
                connection.execute(
                    "INSERT INTO next_kimi_connection("
                    "singleton,id,model_id,encrypted_key,allow_users) VALUES(1,?,?,?,?) "
                    "ON CONFLICT(singleton) DO UPDATE SET id=excluded.id, "
                    "model_id=excluded.model_id, "
                    "encrypted_key=excluded.encrypted_key,allow_users=excluded.allow_users",
                    (saved.id, saved.model_id, encrypted_key, allow_users),
                )
        return saved

    def authorizes(self, connection: KimiConnection, user_id: str) -> bool:
        with self.database.connection() as database:
            row = database.execute(
                "SELECT role FROM users WHERE id=? AND is_active=1", (user_id,),
            ).fetchone()
        return row is not None and (connection.allow_users or row["role"] == "admin")

    def delete(self) -> None:
        with self.database.connection() as connection:
            connection.execute("DELETE FROM next_kimi_connection WHERE singleton=1")

    def _token(self, connection_id: str, owner_id: str | None) -> str:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT encrypted_key FROM next_kimi_connection WHERE singleton=1 AND id=? "
                "AND (? IS NULL OR EXISTS (SELECT 1 FROM users "
                "WHERE users.id=? AND is_active=1 AND (allow_users=1 OR role='admin')))",
                (connection_id, owner_id, owner_id),
            ).fetchone()
        if row is None:
            raise AnalysisUnavailableError("Подключение Kimi изменилось. Запустите анализ заново")
        try:
            return unprotect_secret(row["encrypted_key"])
        except (SecretProtectionError, OSError):
            raise KimiRequestError("kimi_key_unavailable") from None

    def client(
        self, settings: KimiAnalysisSettings, *, owner_id: str | None = None,
    ) -> KimiAnalysisClient:
        return KimiAnalysisClient(
            model_id=settings.model_id,
            timeout_seconds=settings.request_timeout_seconds,
            credential=lambda: self._token(settings.connection_id, owner_id),
        )


class KimiAnalysisClient:
    def __init__(
        self, *, model_id: str, credential: Callable[[], str], timeout_seconds: float,
    ) -> None:
        self.model_id = model_id
        self.timeout_seconds = timeout_seconds
        self._credential = credential

    def count_tokens(self, messages: list[dict]) -> int:
        # Deliberately over-budget multilingual messages so planning stays local.
        return 256 + len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))

    @staticmethod
    async def _read_json(response: httpx.Response, limit: int) -> dict:
        body = bytearray()
        async for block in response.aiter_bytes(chunk_size=min(65_536, limit)):
            if len(body) + len(block) > limit:
                raise AnalysisValidationError("Слишком большой ответ Kimi")
            body.extend(block)
        try:
            data = json.loads(body.decode("utf-8"))
        except ValueError:
            raise AnalysisValidationError("Неверный JSON ответа Kimi") from None
        if not isinstance(data, dict):
            raise AnalysisValidationError("Неверный JSON ответа Kimi")
        return data

    async def _request(self, method: str, endpoint: str, payload: dict | None = None) -> dict:
        token = await asyncio.to_thread(self._credential)
        try:
            async with asyncio.timeout(self.timeout_seconds), httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_seconds, connect=min(10, self.timeout_seconds)),
                trust_env=False,
                follow_redirects=False,
            ) as client, client.stream(
                method, endpoint, json=payload,
                headers={"Authorization": "Bearer " + token, "Accept-Encoding": "identity"},
            ) as response:
                status = response.status_code
                if status == 401:
                    raise KimiRequestError("kimi_authentication_failed")
                if status == 403:
                    raise KimiRequestError("kimi_access_denied")
                if status == 404:
                    raise KimiRequestError("kimi_model_unavailable")
                if status == 429:
                    try:
                        error = (await self._read_json(response, 16_384)).get("error")
                    except AnalysisValidationError:
                        error = None
                    error_type = error.get("type") if isinstance(error, dict) else None
                    if error_type == "exceeded_current_quota_error":
                        raise KimiRequestError("kimi_quota_exhausted")
                    if error_type == "engine_overloaded_error":
                        raise KimiTemporaryError("kimi_overloaded")
                    raise KimiTemporaryError("kimi_rate_limited")
                if status in (408, 504):
                    raise KimiTemporaryError("kimi_timed_out")
                if status >= 500:
                    raise KimiTemporaryError("kimi_service_unavailable")
                if not response.is_success:
                    raise KimiRequestError("kimi_request_rejected")
                return await self._read_json(response, 4_000_000)
        except (httpx.TimeoutException, TimeoutError):
            raise KimiTemporaryError("kimi_timed_out") from None
        except httpx.HTTPError:
            raise KimiTemporaryError("kimi_connection_failed") from None

    async def _content(self, messages: list[dict], max_tokens: int) -> tuple[str, dict]:
        payload = {
            "model": self.model_id,
            "messages": [
                {**message, "content": message["content"].removesuffix("\n/no_think")}
                for message in messages
            ],
            "max_tokens": max_tokens,
            "reasoning_effort": "low",
            "response_format": {"type": "json_object"},
            "stream": False,
        }
        raw = await self._request("POST", KIMI_ENDPOINT, payload)
        try:
            choice = raw["choices"][0]
            finish_reason = choice["finish_reason"]
            content = choice["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError):
            raise AnalysisValidationError("Неверный ответ Kimi") from None
        if finish_reason == "length":
            raise AnalysisOutputLimitError("Ответ Kimi превысил лимит выходных токенов")
        if finish_reason != "stop" or not isinstance(content, str):
            raise AnalysisValidationError("Kimi не вернул завершённый JSON")
        usage = raw.get("usage")
        safe_usage = {
            name: usage[name]
            for name in ("prompt_tokens", "completion_tokens", "total_tokens")
            if isinstance(usage, dict) and type(usage.get(name)) is int
        }
        return content, safe_usage

    async def complete(self, messages: list[dict], *, max_tokens: int) -> dict:
        content, usage = await self._content(messages, max_tokens)
        return {"document": parse_result(content), "usage": usage}

    async def check(self) -> None:
        models = (await self._request("GET", KIMI_MODELS_ENDPOINT)).get("data")
        if not isinstance(models, list):
            raise AnalysisValidationError("Kimi не вернула каталог моделей")
        if not any(
            isinstance(model, dict) and model.get("id") == self.model_id for model in models
        ):
            raise KimiRequestError("kimi_model_unavailable")
        content, _ = await self._content(
            [{"role": "user", "content": 'Проверка подключения. Верни JSON {"ok": true}.'}],
            1024,
        )
        if parse_result(content) != {"ok": True}:
            raise AnalysisValidationError("Kimi не прошёл проверку JSON-ответа")
