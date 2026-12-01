"""Protect API credentials with the Windows service account's DPAPI key."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes


class SecretProtectionError(RuntimeError):
    pass


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(value: bytes, *, protect: bool) -> bytes:
    if os.name != "nt":
        raise SecretProtectionError("Хранилище ключей Kimi доступно в Windows")
    buffer = ctypes.create_string_buffer(value)
    source = _Blob(len(value), ctypes.cast(buffer, ctypes.c_void_p))
    output = _Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    operation.argtypes = (
        ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    )
    operation.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    description = ctypes.c_wchar_p("Transcription Next Kimi API key") if protect else None
    try:
        if not operation(ctypes.byref(source), description, None, None, None, 1,
                         ctypes.byref(output)):
            raise SecretProtectionError("Ключ Kimi недоступен учётной записи службы Windows")
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        if output.data:
            ctypes.memset(output.data, 0, output.size)
            kernel32.LocalFree(output.data)


def protect_secret(value: str) -> bytes:
    return _dpapi(value.encode("ascii"), protect=True)


def unprotect_secret(value: bytes) -> str:
    try:
        return _dpapi(value, protect=False).decode("ascii")
    except UnicodeError:
        raise SecretProtectionError("Повреждён сохранённый ключ Kimi") from None
