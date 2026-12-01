"""Write-only Kimi credentials, configurable by the Transcription Next administrator."""

from __future__ import annotations

import asyncio
import ipaddress
import re
from dataclasses import replace

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from ..analysis.kimi import KimiConnection, KimiModel, KimiRequestError, KimiTemporaryError
from ..analysis.models import AnalysisError
from ..analysis.secret_protection import SecretProtectionError
from ..auth import AdminDependency, ApiError, CsrfSessionDependency, require_admin

KIMI_SETTINGS_PATH = "/api/v1/admin/analysis/kimi"
router = APIRouter(prefix=KIMI_SETTINGS_PATH, tags=["admin"])


class KimiSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: KimiModel = "kimi-k3.1-pro"
    api_key: SecretStr | None = Field(default=None, max_length=512)
    allow_users: bool = Field(default=False, strict=True)


def _require_private_transport(request: Request) -> None:
    if request.url.scheme == "https":
        return
    try:
        peer_loopback = ipaddress.ip_address(request.client.host).is_loopback
    except (AttributeError, ValueError):
        peer_loopback = False
    if not peer_loopback or request.url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ApiError(403, "https_required", "Откройте настройки через HTTPS или localhost")


def _view(connection: KimiConnection | None) -> dict:
    return {
        "configured": connection is not None,
        "model_id": connection.model_id if connection is not None else "kimi-k3.1-pro",
        "allow_users": bool(connection and connection.allow_users),
    }


@router.get("")
def get_kimi_settings(request: Request, session: AdminDependency) -> dict:
    return _view(request.app.state.kimi_connection.get())


@router.put("")
def set_kimi_settings(
    request: Request, session: CsrfSessionDependency, payload: KimiSettingsRequest,
) -> dict:
    require_admin(session)
    _require_private_transport(request)
    key = payload.api_key.get_secret_value().strip() if payload.api_key is not None else None
    if key is not None and not re.fullmatch(r"[!-~]{1,512}", key):
        raise ApiError(422, "invalid_kimi_key", "Проверьте формат API-ключа Kimi")
    try:
        connection = request.app.state.kimi_connection.save(
            payload.model_id, key, allow_users=payload.allow_users,
        )
    except (SecretProtectionError, OSError):
        raise ApiError(
            503, "key_store_unavailable",
            "Windows не смогла сохранить ключ для учётной записи службы",
        ) from None
    except ValueError:
        raise ApiError(422, "kimi_key_required", "Введите API-ключ Kimi") from None
    return _view(connection)


@router.delete("")
def delete_kimi_settings(request: Request, session: CsrfSessionDependency) -> dict:
    require_admin(session)
    _require_private_transport(request)
    request.app.state.kimi_connection.delete()
    return _view(None)


@router.post("/check")
async def check_kimi_settings(request: Request, session: CsrfSessionDependency) -> dict:
    require_admin(session)
    _require_private_transport(request)
    store = request.app.state.kimi_connection
    saved = await asyncio.to_thread(store.get)
    if saved is None:
        raise ApiError(409, "kimi_not_configured", "Сначала сохраните API-ключ Kimi")
    settings = replace(store.settings(saved), request_timeout_seconds=60)
    try:
        await store.client(settings, owner_id=session.user_id).check()
    except KimiTemporaryError as error:
        status = 504 if error.code == "kimi_timed_out" else 503
        raise ApiError(status, error.code, str(error)) from None
    except KimiRequestError as error:
        raise ApiError(502, error.code, str(error)) from None
    except AnalysisError:
        raise ApiError(
            502, "kimi_check_failed", "Проверьте ключ и доступ к выбранной модели Kimi",
        ) from None
    current = await asyncio.to_thread(store.get)
    if current is None or current.id != settings.connection_id:
        raise ApiError(409, "kimi_settings_changed", "Настройки изменились. Повторите проверку")
    return {**_view(current), "connected": True}
