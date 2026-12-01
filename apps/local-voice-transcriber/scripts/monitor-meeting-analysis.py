"""Read-only Windows process/RAM sampler using only Python's standard library.

Usage: python monitor-meeting-analysis.py --pid 1234 --output monitor.json
Optional: --stop-file monitor.stop (the target process is never stopped).

--output names the final JSON summary. Samples are streamed to the adjacent
<output-stem>.samples.jsonl file. CPU seconds include all process threads;
100% of one core can exceed 100% when several cores are busy. Memory is bytes.
The requested PID is opened once, so PID reuse cannot switch the target.
Pass the runtime PID, not a launcher PID: child processes are not aggregated.
In particular a Windows venv python.exe can be a launcher for another Python PID.
Process CPU is user + kernel time; it is not percent of all host logical CPUs.
No I/O counters or physical disk traffic are measured. This tool does not use
WMI, psutil, networking, subprocesses, or process write/terminate permissions.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import time
from ctypes import wintypes
from datetime import UTC, datetime
from pathlib import Path


class MemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


class MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def checked(result: object) -> None:
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


def filetime_seconds(value: wintypes.FILETIME) -> float:
    return ((value.dwHighDateTime << 32) | value.dwLowDateTime) / 10_000_000


class ProcessSampler:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.psapi = ctypes.WinDLL("psapi", use_last_error=True)
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
            ctypes.POINTER(wintypes.FILETIME)
        ] * 4
        self.kernel.GetProcessTimes.restype = wintypes.BOOL
        self.kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.kernel.WaitForSingleObject.restype = wintypes.DWORD
        self.kernel.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MemoryStatus)]
        self.kernel.GlobalMemoryStatusEx.restype = wintypes.BOOL
        self.psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(MemoryCounters),
            wintypes.DWORD,
        ]
        self.psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        # QUERY_INFORMATION | VM_READ | SYNCHRONIZE; no write/terminate rights.
        self.handle = self.kernel.OpenProcess(0x0400 | 0x0010 | 0x00100000, False, pid)
        checked(self.handle)

    def close(self) -> None:
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None

    def alive(self) -> bool:
        status = self.kernel.WaitForSingleObject(self.handle, 0)
        if status == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        return status == 258  # WAIT_TIMEOUT; WAIT_OBJECT_0 means exited.

    def sample(self) -> dict[str, object]:
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        checked(
            self.kernel.GetProcessTimes(
                self.handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            )
        )
        memory = MemoryCounters()
        memory.cb = ctypes.sizeof(memory)
        memory_available = bool(
            self.psapi.GetProcessMemoryInfo(self.handle, ctypes.byref(memory), memory.cb)
        )
        memory_error = None if memory_available else ctypes.get_last_error()
        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(status)
        checked(self.kernel.GlobalMemoryStatusEx(ctypes.byref(status)))
        return {
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "pid": self.pid,
            "process_exists": self.alive(),
            "user_cpu_seconds": filetime_seconds(user),
            "kernel_cpu_seconds": filetime_seconds(kernel),
            "working_set_bytes": memory.WorkingSetSize if memory_available else None,
            "peak_working_set_bytes": memory.PeakWorkingSetSize if memory_available else None,
            "pagefile_usage_bytes": memory.PagefileUsage if memory_available else None,
            "peak_pagefile_usage_bytes": memory.PeakPagefileUsage if memory_available else None,
            "private_usage_bytes": memory.PrivateUsage if memory_available else None,
            "page_fault_count": memory.PageFaultCount if memory_available else None,
            "memory_winerror": memory_error,
            "system_total_physical_bytes": status.ullTotalPhys,
            "system_available_physical_bytes": status.ullAvailPhys,
            "system_memory_load_percent": status.dwMemoryLoad,
        }


def monitor(pid: int, output: Path, stop_file: Path | None) -> dict[str, object]:
    output.parent.mkdir(parents=True, exist_ok=True)
    samples_path = output.with_name(output.stem + ".samples.jsonl")
    if output.resolve() == samples_path.resolve():
        raise ValueError("Summary and samples paths must differ")
    sampler = None
    started = time.monotonic()
    first = last = None
    count = 0
    peaks: dict[str, int] = {}
    min_available = None
    reason = "process_exited"
    error = None
    previous = None
    try:
        sampler = ProcessSampler(pid)
        with samples_path.open("w", encoding="utf-8") as stream:
            next_tick = started
            while True:
                sample = sampler.sample()
                now = time.monotonic()
                sample["elapsed_seconds"] = now - started
                cpu = float(sample["user_cpu_seconds"]) + float(sample["kernel_cpu_seconds"])
                sample["cpu_percent_one_core"] = (
                    None
                    if previous is None
                    else (100 * (cpu - previous[1]) / max(now - previous[0], 1e-9))
                )
                previous = (now, cpu)
                first = first or sample
                last = sample
                count += 1
                for field in (
                    "working_set_bytes",
                    "peak_working_set_bytes",
                    "pagefile_usage_bytes",
                    "peak_pagefile_usage_bytes",
                    "private_usage_bytes",
                ):
                    value = sample[field]
                    if isinstance(value, int):
                        peaks[field] = max(peaks.get(field, 0), value)
                available = int(sample["system_available_physical_bytes"])
                min_available = (
                    available if min_available is None else min(min_available, available)
                )
                stream.write(json.dumps(sample, ensure_ascii=False) + "\n")
                stream.flush()
                if not sample["process_exists"]:
                    break
                if stop_file is not None and stop_file.exists():
                    reason = "stop_file"
                    break
                next_tick += 1.0
                time.sleep(max(0.0, next_tick - time.monotonic()))
    except KeyboardInterrupt:
        reason = "interrupted"
    except (OSError, ValueError) as exc:
        reason = "error"
        error = {"type": type(exc).__name__, "message": str(exc)}
    finally:
        if sampler is not None:
            sampler.close()
    observed_cpu = None
    if first is not None and last is not None:
        observed_cpu = sum(
            float(last[key]) - float(first[key])
            for key in ("user_cpu_seconds", "kernel_cpu_seconds")
        )
    summary = {
        "schema_version": 1,
        "pid": pid,
        "stop_reason": reason,
        "error": error,
        "sample_count": count,
        "wall_seconds": time.monotonic() - started,
        "sample_interval_seconds": 1.0,
        "host_logical_cpu_count": os.cpu_count(),
        "samples_path": str(samples_path.resolve()),
        "peak_observed": peaks,
        "min_system_available_physical_bytes": min_available,
        "observed_cpu_seconds": observed_cpu,
        "first_sample": first,
        "last_sample": last,
        "notes": [
            "Target process only; child processes are not aggregated.",
            "PeakWorkingSet/PeakPagefileUsage are process lifetime peaks, not only this interval.",
            "PagefileUsage is Windows process commit accounting, not measured disk swap traffic.",
            "One-second sampling can miss transient RSS peaks; "
            "lifetime peak counters supplement it.",
            "CPU percent uses one core as 100%; "
            "observed_cpu_seconds excludes time before first sample.",
        ],
    }
    temporary = output.with_name(output.name + ".tmp")
    temporary.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(output)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--stop-file", type=Path)
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("This monitor requires Windows")
    if args.pid <= 0:
        parser.error("PID must be positive")
    summary = monitor(args.pid, args.output, args.stop_file)
    print(
        json.dumps(
            {
                "output": str(args.output.resolve()),
                "samples": summary["sample_count"],
                "stop_reason": summary["stop_reason"],
                "error": summary["error"],
            },
            ensure_ascii=False,
        )
    )
    return 1 if summary["error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
