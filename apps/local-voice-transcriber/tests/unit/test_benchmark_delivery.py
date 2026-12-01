from __future__ import annotations

import builtins
import copy
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import wave
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

APP = Path(__file__).parents[2]


def load_script(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, APP / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


delivery = load_script("delivery", "deploy/install-whisperx-models.py")
benchmark = load_script("benchmark", "scripts/benchmark-local.py")


def tiny_lock():
    content = b"pinned test model"
    files = [
        {
            "path": "model.bin",
            "url": "https://huggingface.co/test/model/resolve/" + "a" * 40 + "/model.bin",
            "sha256": hashlib.sha256(content).hexdigest(),
            "size": len(content),
        }
    ]
    return {
        "schema_version": 1,
        "engine": "whisperx",
        "language": "ru",
        "profile_id": "whisperx-turbo",
        "packages": {
            name: {
                "pack_id": name,
                "directory": name,
                "model_name": name,
                "files": copy.deepcopy(files),
            }
            for name in ("asr", "vad", "alignment", "tokenizer")
        },
    }, content


def test_pinned_delivery_reuses_verified_files_without_network(tmp_path):
    lock, content = tiny_lock()
    calls = []

    def downloader(url, path):
        calls.append(url)
        path.write_bytes(content)

    manifest = delivery.install(lock, tmp_path, downloader=downloader)
    assert len(calls) == 4
    assert manifest["asr"]["files"]["model.bin"] == hashlib.sha256(content).hexdigest()
    calls.clear()
    delivery.install(lock, tmp_path, downloader=downloader)
    assert calls == []
    assert not list(tmp_path.glob(".whisperx-delivery-*"))


def test_delivery_rejects_corrupt_download_without_publishing(tmp_path):
    lock, _ = tiny_lock()
    with pytest.raises(ValueError, match="checksum"):
        delivery.install(lock, tmp_path, downloader=lambda url, path: path.write_bytes(b"bad"))
    assert not (tmp_path / "asr").exists()
    assert not list(tmp_path.glob(".whisperx-delivery-*"))


@pytest.mark.parametrize(
    "field,value",
    [
        ("path", "../escape.bin"),
        ("path", "C:/escape.bin"),
        ("url", "https://huggingface.co/test/model/resolve/main/model.bin"),
        ("sha256", "not-a-hash"),
    ],
)
def test_delivery_rejects_unpinned_or_escaping_files(field, value):
    lock, _ = tiny_lock()
    lock["packages"]["asr"]["files"][0][field] = value
    with pytest.raises(ValueError):
        delivery.validate_lock(lock)


def test_delivery_extracts_only_hashed_archive_member(tmp_path):
    lock, content = tiny_lock()
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr("wanted.bin", content)
        archive.writestr("../outside.bin", b"must not extract")
    archive_bytes = raw.getvalue()
    for pack in lock["packages"].values():
        pack["files"][0].update(
            archive_member="wanted.bin", archive_sha256=hashlib.sha256(archive_bytes).hexdigest()
        )
    delivery.install(lock, tmp_path, downloader=lambda url, path: path.write_bytes(archive_bytes))
    assert not (tmp_path.parent / "outside.bin").exists()
    assert (tmp_path / "tokenizer/model.bin").read_bytes() == content


def test_committed_lock_is_complete_and_pinned():
    lock = json.loads((APP / "deploy/whisperx-models.lock.json").read_text("utf-8"))
    delivery.validate_lock(lock)
    assert {
        "tokenizers/punkt_tab/russian/ortho_context.tab",
        "tokenizers/punkt_tab/english/ortho_context.tab",
    }.issubset({item["path"] for item in lock["packages"]["tokenizer"]["files"]})


class DownloadResponse(io.BytesIO):
    def __init__(self, data, status, headers):
        super().__init__(data)
        self.status, self.headers = status, headers


def test_downloader_uses_validated_ranges_and_retries_a_chunk(tmp_path, monkeypatch):
    content = b"0123456789"
    calls = []

    def urlopen(request, timeout):
        requested = request.get_header("Range")
        calls.append(requested)
        start = int(requested.split("=")[1].split("-")[0])
        if len(calls) == 2:
            raise TimeoutError("temporary gateway failure")
        end = min(start + 3, len(content) - 1)
        return DownloadResponse(
            content[start : end + 1],
            206,
            {
                "Content-Range": f"bytes {start}-{end}/{len(content)}",
            },
        )

    monkeypatch.setattr(delivery, "_DOWNLOAD_CHUNK_BYTES", 4)
    monkeypatch.setattr(delivery.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(delivery.time, "sleep", lambda seconds: None)
    output = tmp_path / "model"
    delivery._download("https://example.test/model", output)
    assert output.read_bytes() == content
    assert calls == ["bytes=0-3", "bytes=4-7", "bytes=4-7", "bytes=8-11"]


def test_downloader_rejects_wrong_range_and_bounds_retries(tmp_path, monkeypatch):
    calls = []

    def urlopen(request, timeout):
        calls.append(request)
        return DownloadResponse(b"x", 206, {"Content-Range": "bytes 5-5/10"})

    monkeypatch.setattr(delivery.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(delivery.time, "sleep", lambda seconds: None)
    with pytest.raises(OSError, match="byte range"):
        delivery._download("https://example.test/model", tmp_path / "model")
    assert len(calls) == 3


def test_downloader_accepts_full_response_when_range_is_unsupported(tmp_path, monkeypatch):
    monkeypatch.setattr(
        delivery.urllib.request,
        "urlopen",
        lambda request, timeout: DownloadResponse(b"complete", 200, {"Content-Length": "8"}),
    )
    output = tmp_path / "model"
    delivery._download("https://example.test/model", output)
    assert output.read_bytes() == b"complete"


def test_benchmark_wer_uses_actual_reference_and_reports_unknown_quality():
    assert benchmark.word_error_rate("Привет, МИР!", "привет мир") == 0
    assert benchmark.word_error_rate("раз два", "раз три четыре") == 1
    assert benchmark.word_error_rate("", "anything") is None
    result = benchmark.summarize([{"text": ""}, {"text": "да"}], 30, None)
    assert result["empty_segment_count"] == 1
    assert result["one_word_segment_count"] == 1
    assert result["wer"] is None
    assert result["speaker_accuracy"] == "manual_review_required"


def test_benchmark_pause_markers_are_not_missing_speech():
    result = benchmark.summarize(
        [
            {"text": ""},
            {"text": "  "},
            {"text": "(.)"},
            {"text": "(...)"},
            {"text": "(1.5)"},
            {"text": "да"},
        ],
        30,
        None,
    )
    assert result["empty_segment_count"] == 2
    assert result["pause_marker_segment_count"] == 3
    assert result["word_count"] == 1
    assert result["one_word_segment_count"] == 1


def test_benchmark_worker_network_guard_blocks_connections_and_restores_functions(monkeypatch):
    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex
    create_connection = socket.create_connection

    def unexpected_dns(*args, **kwargs):
        raise AssertionError("create_connection must be blocked before DNS resolution")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_dns)
    with benchmark.block_python_sockets(), socket.socket() as connection:
        with pytest.raises(PermissionError, match="offline benchmark"):
            connection.connect(("127.0.0.1", 1))
        with pytest.raises(PermissionError, match="offline benchmark"):
            connection.connect_ex(("127.0.0.1", 1))
        with pytest.raises(PermissionError, match="offline benchmark"):
            socket.create_connection(("not-used.invalid", 443))
    assert socket.socket.connect is connect
    assert socket.socket.connect_ex is connect_ex
    assert socket.create_connection is create_connection
    assert benchmark.NETWORK_POLICY == "blocked_python_sockets"


def test_worker_blocks_network_before_optional_runtime_import(monkeypatch):
    original_import = builtins.__import__

    def unsafe_connection(*args, **kwargs):
        raise AssertionError("Worker reached a network function before installing its guard")

    def importing(name, *args, **kwargs):
        if name == "local_voice_transcriber.asr":
            socket.create_connection(("unused.invalid", 443))
        return original_import(name, *args, **kwargs)

    for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_DATASETS_OFFLINE"):
        monkeypatch.setenv(name, "0")
    monkeypatch.setattr(socket, "create_connection", unsafe_connection)
    monkeypatch.setattr(builtins, "__import__", importing)
    with pytest.raises(PermissionError, match="offline benchmark"):
        benchmark._worker(None)
    assert socket.create_connection is unsafe_connection


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher guard")
def test_windows_profile_guard_blocks_active_service_and_occupied_port(tmp_path):
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    if powershell is None:
        pytest.skip("PowerShell is unavailable")
    guard = str(APP / "deploy/assert-candidate-stopped.ps1").replace("'", "''")
    config = str(tmp_path / "candidate.env.ps1").replace("'", "''")
    script = tmp_path / "verify-guard.ps1"
    script.write_text(
        f"""
$ErrorActionPreference = 'Stop'
$guard = '{guard}'
$config = '{config}'
Set-Content -LiteralPath $config -Value '$env:NEXT_PORT = "12345"'
function Get-Service {{ return [pscustomobject]@{{Status='Running'}} }}
try {{
    & $guard -EnvironmentFile $config
    throw 'Expected a running-service rejection'
}} catch {{
    if ($_.Exception.Message -notlike 'Stop TranscriptionNextCandidateService*') {{ throw }}
}}
function Get-Service {{ return $null }}
$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
$listener.Start()
try {{
    $port = $listener.LocalEndpoint.Port
    Set-Content -LiteralPath $config -Value ('$env:NEXT_PORT = "' + $port + '"')
    $env:NEXT_PORT = '54321'
    try {{
        & $guard -EnvironmentFile $config
        throw 'Expected an occupied-port rejection'
    }} catch {{
        if ($_.Exception.Message -notlike 'Candidate port * is in use.*') {{ throw }}
    }}
    if ($env:NEXT_PORT -ne '54321') {{ throw 'Caller environment was changed' }}
}} finally {{ $listener.Stop() }}
& $guard -EnvironmentFile $config
if ($env:NEXT_PORT -ne '54321') {{ throw 'Caller environment was changed on success' }}
Write-Output 'Guard behavior verified'
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-File", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Guard behavior verified" in result.stdout


def test_benchmark_missing_profiles_and_imported_baseline_are_explicit(tmp_path):
    wav = tmp_path / "sample.wav"
    with wave.open(str(wav), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 16000)
    html = tmp_path / "noscribe.html"
    html.write_text('<a name="ts_0_1000_S00">S00: [00:00] Привет, мир!</a>', "utf-8")
    output = tmp_path / "report"
    result = subprocess.run(
        [
            sys.executable,
            str(APP / "scripts/benchmark-local.py"),
            "--wav",
            str(wav),
            "--profile",
            f"gigaam={tmp_path / 'missing.json'}",
            "--profile-root",
            f"gigaam={tmp_path / 'models'}",
            "--output",
            str(output),
            "--noscribe-html",
            str(html),
            "--noscribe-source-sha256",
            benchmark.sha256(wav),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads((output / "report.json").read_text("utf-8"))
    assert report["results"][0]["status"] == "unavailable"
    assert report["results"][1]["status"] == "imported"
    assert report["results"][1]["elapsed_seconds"] is None
    assert report["results"][1]["wer"] is None
    assert report["results"][1]["noscribe_speaker_group_count"] == 1
    baseline = json.loads((output / "noscribe.json").read_text("utf-8"))
    assert baseline[0]["text"] == "Привет, мир!"


@pytest.mark.parametrize(
    "measured,groups,expected",
    [
        (False, ["a"], None),
        (True, [], 0),
        (True, ["a", "a", "b"], 2),
    ],
)
def test_worker_report_counts_only_measured_unique_speaker_groups(
    tmp_path, monkeypatch, measured, groups, expected
):
    import local_voice_transcriber.asr as asr
    import local_voice_transcriber.diarization as diarization
    import local_voice_transcriber.runtime as runtime

    manifest = tmp_path / "pack.json"
    manifest.write_text("{}", "utf-8")
    args = SimpleNamespace(
        manifest=manifest,
        models_root=tmp_path,
        device="cpu",
        compute_type="int8",
        threads=4,
        batch_size=4,
        wav=tmp_path / "sample.wav",
        diarize=measured,
        worker_output=tmp_path / "worker.json",
    )
    monkeypatch.setattr(runtime, "load_asr_model_packs", lambda *a, **kw: SimpleNamespace(
        diarization_engine="sherpa", diarization=object(),
        community_diarization=None, nemotron_diarization=None,
    ))
    monkeypatch.setattr(
        asr,
        "create_asr_adapter",
        lambda *a, **kw: SimpleNamespace(
            transcribe=lambda wav: asr.AsrRecognition(language="ru", segments=()),
        ),
    )
    intervals = [
        diarization.DiarizationInterval(str(index), index, index + 1, group, group)
        for index, group in enumerate(groups)
    ]
    monkeypatch.setattr(
        diarization,
        "SherpaDiarizationAdapter",
        lambda *a, **kw: SimpleNamespace(diarize=lambda wav: intervals),
    )
    for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_DATASETS_OFFLINE"):
        monkeypatch.setenv(name, "0")
    benchmark._worker(args)
    artifact = json.loads(args.worker_output.read_text("utf-8"))
    assert artifact["local_speaker_group_count"] == expected
    assert (artifact["diarization_seconds"] is not None) == measured
    assert artifact["network_policy"] == "blocked_python_sockets"


def test_diarization_scoring_counts_silence_overlap_and_global_label_mapping():
    reference = [(0, 1000, "a"), (800, 1600, "b"), (1800, 2200, "a")]
    hypothesis = [(0, 950, "x"), (800, 1600, "y"), (1800, 2200, "y"), (2400, 2600, "x")]
    strict = benchmark.diarization_score(reference, hypothesis, 3000)
    assert strict == {
        "der": 650 / 2200, "reference_speaker_ms": 2200,
        "missed_speaker_ms": 50, "false_alarm_speaker_ms": 200,
        "false_alarm_in_silence_ms": 200, "speaker_confusion_ms": 400, "collar_ms": 0,
    }
    collar = benchmark.diarization_score(reference, hypothesis, 3000, collar_ms=250)
    assert collar["missed_speaker_ms"] == 0
    assert collar["false_alarm_in_silence_ms"] == 200
    assert collar["speaker_confusion_ms"] == 150
    assert benchmark.diarization_score([], hypothesis, 3000)["der"] is None


def test_scribe_import_keeps_word_time_and_ignores_non_speech_annotations(tmp_path):
    imported = tmp_path / "scribe.json"
    imported.write_text(json.dumps({
        "text": "Проверим.",
        "words": [
            {"type": "word", "text": "Проверим.", "speaker_id": "speaker_0",
             "start": 0.12, "end": 0.65},
            {"type": "audio_event", "text": "(шум)", "start": 0.8, "end": 1.0},
        ],
    }), encoding="utf-8")
    assert benchmark.scribe_import(imported) == (
        "Проверим.", [{"speaker": "speaker_0", "start_ms": 120, "end_ms": 650}],
    )
