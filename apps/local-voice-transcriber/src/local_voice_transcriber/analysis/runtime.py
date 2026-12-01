"""Only application-owned CPU llama-server processes may hold analysis resources."""

from __future__ import annotations

import ctypes
import hashlib
import os
import socket
import subprocess
import threading
import time
from collections.abc import Callable

from .models import AnalysisInterrupted, AnalysisSettings, AnalysisUnavailableError


def _owned_listener(pid: int, port: int) -> bool:
    """Verify the loopback listener's PID rather than trust an unrelated HTTP server."""
    if os.name == "nt":
        from ctypes import wintypes

        library = ctypes.WinDLL("iphlpapi", use_last_error=True)
        query = library.GetExtendedTcpTable
        query.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.BOOL,
            wintypes.ULONG,
            ctypes.c_int,
            wintypes.ULONG,
        ]
        query.restype = wintypes.DWORD
        size = wintypes.DWORD(0)
        query(None, ctypes.byref(size), False, 2, 3, 0)
        if size.value <= 4:
            return False
        table = ctypes.create_string_buffer(size.value)
        if query(table, ctypes.byref(size), False, 2, 3, 0):
            raise AnalysisUnavailableError("Нельзя проверить владельца локального порта")
        count = int.from_bytes(table.raw[:4], "little")
        for index in range(count):
            row = table.raw[4 + index * 24 : 4 + (index + 1) * 24]
            values = [int.from_bytes(row[start : start + 4], "little") for start in range(0, 24, 4)]
            if (
                values[5] == pid
                and socket.ntohs(values[2] & 0xFFFF) == port
                and values[1] == int.from_bytes(socket.inet_aton("127.0.0.1"), "little")
            ):
                return True
        return False
    if os.name == "posix":
        from pathlib import Path

        inodes = set()
        try:
            for link in Path(f"/proc/{pid}/fd").iterdir():
                try:
                    target = os.readlink(link)
                    if target.startswith("socket:["):
                        inodes.add(target[8:-1])
                except FileNotFoundError:
                    continue
            for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
                fields = line.split()
                if (
                    fields[1] == f"0100007F:{port:04X}"
                    and fields[3] == "0A"
                    and fields[9] in inodes
                ):
                    return True
        except OSError as error:
            raise AnalysisUnavailableError("Нельзя проверить владельца локального порта") from error
        return False
    raise AnalysisUnavailableError("Проверка владельца runtime на этой ОС недоступна")


class ManagedLlamaRuntime:
    def __init__(self, settings: AnalysisSettings, arbiter, owner_id: str) -> None:
        self.settings = settings
        self.arbiter = arbiter
        self.owner_id = owner_id
        self._process: subprocess.Popen | None = None
        self._registered = False
        self._lock = threading.RLock()

    @property
    def endpoint(self) -> str:
        return self.settings.endpoint

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def start(self, cancellation_requested: Callable[[], bool] | None = None) -> None:
        with self._lock:
            self._start(cancellation_requested)

    def _start(self, cancellation_requested: Callable[[], bool] | None = None) -> None:
        self.settings.validate()
        if self._process is not None:
            raise AnalysisUnavailableError("Runtime уже запущен")
        deadline = time.monotonic() + self.settings.startup_timeout_seconds
        if self.settings.model_sha256 is not None:
            actual_hash = hashlib.sha256()
            with self.settings.model_path.open("rb") as model:
                while True:
                    if cancellation_requested is not None and cancellation_requested():
                        raise AnalysisInterrupted("Проверка модели прервана")
                    if time.monotonic() >= deadline:
                        raise AnalysisUnavailableError("Истёк срок проверки модели")
                    block = model.read(4 * 1024 * 1024)
                    if not block:
                        break
                    actual_hash.update(block)
            if actual_hash.hexdigest() != self.settings.model_sha256:
                raise AnalysisUnavailableError("Контрольная сумма локальной модели не совпала")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            if probe.connect_ex(("127.0.0.1", self.settings.port)) == 0:
                raise AnalysisUnavailableError("Порт локального runtime занят")
        command = [
            str(self.settings.runtime_executable),
            "--model",
            str(self.settings.model_path),
            "--alias",
            self.settings.model_id,
            "--host",
            "127.0.0.1",
            "--port",
            str(self.settings.port),
            "--ctx-size",
            str(self.settings.context_tokens),
            "--threads",
            str(self.settings.threads),
            "--threads-batch",
            str(self.settings.threads),
            "--parallel",
            "1",
            "--n-gpu-layers",
            "0",
            "--no-warmup",
            "--jinja",
        ]
        self.arbiter.begin_runtime_launch(self.owner_id)
        try:
            self._process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except BaseException:
            self.arbiter.abort_runtime_launch(self.owner_id)
            raise
        try:
            self.arbiter.register_runtime(self.owner_id, self._process.pid)
            self._registered = True
            while time.monotonic() < deadline:
                if cancellation_requested is not None and cancellation_requested():
                    raise AnalysisInterrupted("Запуск локального анализа прерван")
                if self._process.poll() is not None:
                    raise AnalysisUnavailableError("Локальный runtime не запустился")
                if _owned_listener(self._process.pid, self.settings.port):
                    from .local_api import LocalAnalysisClient

                    try:
                        LocalAnalysisClient(self.endpoint, timeout_seconds=1).health()
                        if self._process.poll() is None:
                            return
                    except AnalysisUnavailableError:
                        pass
                time.sleep(0.1)
            raise AnalysisUnavailableError("Истёк срок запуска локального runtime")
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        with self._lock:
            self._stop()

    def _stop(self) -> None:
        process = self._process
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=self.settings.shutdown_timeout_seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=self.settings.shutdown_timeout_seconds)
                except subprocess.TimeoutExpired as error:
                    raise AnalysisUnavailableError("Остановка runtime не подтверждена") from error
        if process.poll() is None:
            raise AnalysisUnavailableError("Остановка runtime не подтверждена")
        if self._registered:
            if not self.arbiter.unregister_runtime(self.owner_id, process.pid):
                raise AnalysisUnavailableError("Освобождение runtime не подтверждено")
        else:
            self.arbiter.abort_runtime_launch(self.owner_id)
        self._registered = False
        self._process = None


ManagedRuntime = ManagedLlamaRuntime
