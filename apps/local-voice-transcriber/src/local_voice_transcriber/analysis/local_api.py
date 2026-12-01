"""Bounded, literal-loopback HTTP with no proxies, redirects or fallback."""

from __future__ import annotations

import ipaddress
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .models import (
    AnalysisOutputLimitError,
    AnalysisTransientError,
    AnalysisUnavailableError,
    AnalysisValidationError,
)
from .validation import RESULT_SCHEMA, parse_result, validate_result


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise AnalysisUnavailableError("Перенаправление локального API запрещено")


def validate_endpoint(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    try:
        loopback = ipaddress.ip_address(parsed.hostname or "").is_loopback
        port = parsed.port
    except ValueError:
        loopback, port = False, None
    if (
        parsed.scheme != "http"
        or not loopback
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or port is None
    ):
        raise AnalysisUnavailableError("Допустим только HTTP literal loopback API")
    return endpoint.rstrip("/")


class LocalAnalysisClient:
    def __init__(
        self,
        endpoint: str,
        *,
        timeout_seconds: float = 120,
        model_id: str = "local-meeting-analysis",
    ) -> None:
        self.endpoint = validate_endpoint(endpoint)
        self.timeout_seconds = timeout_seconds
        self.model_id = model_id
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _request(self, path: str, payload: dict | None = None) -> dict:
        request = Request(
            self.endpoint + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None,
            headers={"Content-Type": "application/json"},
            method="POST" if payload is not None else "GET",
        )
        try:
            with self._opener.open(request, timeout=self.timeout_seconds) as response:
                body = response.read(4_000_001)
            if len(body) > 4_000_000:
                raise AnalysisValidationError("Слишком большой ответ локального API")
            value = json.loads(body.decode("utf-8", errors="strict"))
            if not isinstance(value, dict):
                raise AnalysisValidationError("Неверный ответ локального API")
            return value
        except HTTPError as error:
            if error.code in (408, 429, 500, 502, 503, 504):
                raise AnalysisTransientError("Локальный API временно недоступен") from error
            raise AnalysisUnavailableError("Локальный API не поддерживает запрос") from error
        except (URLError, TimeoutError, OSError) as error:
            raise AnalysisTransientError("Локальный API временно недоступен") from error
        except (UnicodeError, ValueError) as error:
            raise AnalysisValidationError("Неверная кодировка или JSON локального API") from error

    def health(self) -> None:
        try:
            self._request("/health")
        except (AnalysisTransientError, AnalysisValidationError) as error:
            raise AnalysisUnavailableError("Локальный runtime не готов") from error

    def count_tokens(self, messages: list[dict]) -> int:
        # Exact model tokenizer AND actual chat template, never a character heuristic.
        try:
            templated = self._request(
                "/apply-template",
                {
                    "messages": messages,
                    "add_generation_prompt": True,
                    "chat_template_kwargs": {"enable_thinking": False},
                },
            )
            prompt = templated.get("prompt")
            if not isinstance(prompt, str):
                raise AnalysisUnavailableError("Chat template не вернул prompt")
            tokenized = self._request("/tokenize", {"content": prompt, "add_special": True})
            tokens = tokenized.get("tokens")
            if not isinstance(tokens, list) or not all(type(token) is int for token in tokens):
                raise AnalysisUnavailableError("Точный tokenizer недоступен")
            return len(tokens)
        except AnalysisValidationError as error:
            raise AnalysisUnavailableError("Точный tokenizer недоступен") from error

    def complete(self, messages: list[dict], *, max_tokens: int) -> dict:
        raw = self._request(
            "/v1/chat/completions",
            {
                "model": self.model_id,
                "messages": messages,
                "temperature": 0,
                "stream": False,
                "max_tokens": max_tokens,
                "chat_template_kwargs": {"enable_thinking": False},
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "meeting_analysis_v1",
                        "strict": True,
                        "schema": RESULT_SCHEMA,
                    },
                },
            },
        )
        try:
            choice = raw["choices"][0]
            if choice.get("finish_reason") == "length":
                raise AnalysisOutputLimitError("Ответ модели превысил лимит выходных токенов")
            if choice.get("finish_reason") != "stop":
                raise AnalysisValidationError("Ответ модели не завершён")
            content = choice["message"]["content"]
            document = parse_result(content)
        except (KeyError, IndexError, TypeError) as error:
            raise AnalysisValidationError("Неверный Chat Completions ответ") from error
        return {"document": document, "usage": raw.get("usage"), "timings": raw.get("timings")}

    def probe_schema(self, *, max_tokens: int = 512) -> None:
        # Synthetic only: an unsupported grammar endpoint must fail before any user text.
        snapshot = {
            "groups": [],
            "segments": [
                {
                    "source_segment_id": "probe",
                    "text": "Синтетическая проверка формата. Поручений и решений нет.",
                }
            ],
        }
        messages = [
            {
                "role": "system",
                "content": "Проверка JSON Schema. Верни пустой объект "
                "summary: text пустая строка, evidence пустой список; остальные списки пусты. "
                "Никакого markdown или reasoning.",
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"schema": RESULT_SCHEMA, "segments": snapshot["segments"]}, ensure_ascii=False
                )
                + "\n/no_think",
            },
        ]
        try:
            result = self.complete(messages, max_tokens=max_tokens)
            validate_result(result["document"], snapshot)
        except AnalysisValidationError as error:
            raise AnalysisUnavailableError("Runtime не прошёл проверку JSON Schema") from error
