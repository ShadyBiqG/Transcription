"""Offline A/B harness: same immutable PCM, isolated processes, no service writes."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import re
import socket
import subprocess
import sys
import time
import unicodedata
import wave
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

NETWORK_POLICY = "blocked_python_sockets"
NETWORK_POLICY_LIMITS = (
    "Blocks Python connect/connect_ex/create_connection in engine workers; "
    "native sockets, DNS, UDP sendto and external subprocesses are not intercepted"
)
PAUSE_MARKER = re.compile(r"\((?:\.{1,3}|\d+(?:[.,]\d+)?)\)")


def _reject_network(*args, **kwargs):
    raise PermissionError("Python socket connections are disabled in the offline benchmark")


@contextmanager
def block_python_sockets():
    """Scope the network guard to an isolated harness worker, never the service."""
    with (
        patch.object(socket.socket, "connect", _reject_network),
        patch.object(socket.socket, "connect_ex", _reject_network),
        patch.object(socket, "create_connection", _reject_network),
    ):
        yield


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def words(text: str) -> list[str]:
    return re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold(), re.UNICODE)


def word_error_rate(reference: str, hypothesis: str) -> float | None:
    """Case/punctuation-insensitive Levenshtein WER; may exceed 1 for insertions."""
    expected, actual = words(reference), words(hypothesis)
    if not expected:
        return None
    previous = list(range(len(actual) + 1))
    for row, token in enumerate(expected, 1):
        current = [row]
        for column, candidate in enumerate(actual, 1):
            current.append(
                min(
                    previous[column] + 1,
                    current[-1] + 1,
                    previous[column - 1] + (token != candidate),
                )
            )
        previous = current
    return previous[-1] / len(expected)


def summarize(segments: list[dict], duration: float, reference: str | None) -> dict:
    texts = [str(segment["text"]).strip() for segment in segments]
    pause_markers = [PAUSE_MARKER.fullmatch(text) is not None for text in texts]
    text = " ".join(item for item, pause in zip(texts, pause_markers, strict=True) if not pause)
    return {
        "segment_count": len(segments),
        "empty_segment_count": sum(not str(item["text"]).strip() for item in segments),
        "pause_marker_segment_count": sum(pause_markers),
        "one_word_segment_count": sum(
            len(words(item)) == 1 and not pause
            for item, pause in zip(texts, pause_markers, strict=True)
        ),
        "word_count": len(words(text)),
        "wer": None if reference is None else word_error_rate(reference, text),
        "wer_normalization": "NFKC, casefold, Unicode word tokens, punctuation ignored",
        "audio_duration_seconds": duration,
        "punctuation_quality": "manual_review_required",
        "speaker_accuracy": "manual_review_required",
        "timestamp_accuracy": "manual_review_required",
    }


def _speaker_spans(rows: list[dict], duration_ms: int) -> list[tuple[int, int, str]]:
    spans = []
    for row in rows:
        start, end, label = row["start_ms"], row["end_ms"], row["speaker"]
        if (type(start) is not int or type(end) is not int or not 0 <= start < end
                or not isinstance(label, str) or not label.strip()):
            raise ValueError("Expected positive integer millisecond spans with a speaker label")
        if start < duration_ms:
            spans.append((start, min(end, duration_ms), label))
    return spans


def _optimal_labels(overlap: Counter) -> dict[str, str]:
    """Hungarian assignment of hypothesized labels to reference labels by overlap."""
    reference = sorted({pair[0] for pair in overlap})
    hypothesis = sorted({pair[1] for pair in overlap})
    size = max(len(reference), len(hypothesis))
    if not size:
        return {}
    cost = [[0] * size for _ in range(size)]
    for i, speaker in enumerate(reference):
        for j, candidate in enumerate(hypothesis):
            cost[i][j] = -overlap[speaker, candidate]
    row_dual, column_dual = [0] * (size + 1), [0] * (size + 1)
    matched_row, predecessor = [0] * (size + 1), [0] * (size + 1)
    for row in range(1, size + 1):
        matched_row[0] = row
        reachable = [False] * (size + 1)
        slack = [float("inf")] * (size + 1)
        column = 0
        while matched_row[column]:
            reachable[column] = True
            active_row = matched_row[column]
            delta, next_column = float("inf"), 0
            for candidate in range(1, size + 1):
                if reachable[candidate]:
                    continue
                reduced = cost[active_row - 1][candidate - 1] - (
                    row_dual[active_row] + column_dual[candidate]
                )
                if reduced < slack[candidate]:
                    slack[candidate], predecessor[candidate] = reduced, column
                if slack[candidate] < delta:
                    delta, next_column = slack[candidate], candidate
            for index, used in enumerate(reachable):
                if used:
                    row_dual[matched_row[index]] += delta
                    column_dual[index] -= delta
                else:
                    slack[index] -= delta
            column = next_column
        while column:
            previous = predecessor[column]
            matched_row[column] = matched_row[previous]
            column = previous
    return {
        hypothesis[column - 1]: reference[row - 1]
        for column, row in enumerate(matched_row)
        if 0 < column <= len(hypothesis) and 0 < row <= len(reference)
    }


def diarization_score(reference, hypothesis, duration_ms: int, *, collar_ms: int = 0) -> dict:
    """Count DER components over the full WAV, including overlap and reference silence."""
    events = defaultdict(list)
    events[0], events[duration_ms] = [], []
    for track, spans in enumerate((reference, hypothesis)):
        for start, end, speaker in spans:
            events[start].append((track, speaker, 1))
            events[end].append((track, speaker, -1))
            if track == 0 and collar_ms:
                for boundary in (start, end):
                    events[max(0, boundary - collar_ms // 2)].append((2, "collar", 1))
                    events[min(duration_ms, boundary + collar_ms // 2)].append((2, "collar", -1))
    active = [Counter(), Counter(), Counter()]
    overlap = Counter()
    total = missed = false_alarm = false_alarm_in_silence = shared_speaker_time = 0
    points = sorted(events)
    for start, end in zip(points, points[1:], strict=False):
        for track, speaker, delta in events[start]:
            counts = active[track]
            counts[speaker] += delta
            if counts[speaker] == 0:
                del counts[speaker]
        if active[2]:
            continue
        width = end - start
        expected, predicted = active[:2]
        total += len(expected) * width
        missed += max(0, len(expected) - len(predicted)) * width
        false_alarm += max(0, len(predicted) - len(expected)) * width
        if not expected and predicted:
            false_alarm_in_silence += width
        shared_speaker_time += min(len(expected), len(predicted)) * width
        for expected_label in expected:
            for predicted_label in predicted:
                overlap[expected_label, predicted_label] += width
    mapping = _optimal_labels(overlap)
    correct = sum(overlap[expected, predicted] for predicted, expected in mapping.items())
    confusion = shared_speaker_time - correct
    return {
        "der": (missed + false_alarm + confusion) / total if total else None,
        "reference_speaker_ms": total,
        "missed_speaker_ms": missed,
        "false_alarm_speaker_ms": false_alarm,
        "false_alarm_in_silence_ms": false_alarm_in_silence,
        "speaker_confusion_ms": confusion,
        "collar_ms": collar_ms,
    }


def speaker_metrics(reference, hypothesis, duration: float) -> dict | None:
    if reference is None or hypothesis is None:
        return None
    duration_ms = round(duration * 1000)
    spans = _speaker_spans(hypothesis, duration_ms)
    return {
        "strict": diarization_score(reference, spans, duration_ms),
        "with_collar": diarization_score(reference, spans, duration_ms, collar_ms=250),
    }


@block_python_sockets()
def _worker(arguments: argparse.Namespace) -> None:
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1")
    from local_voice_transcriber.asr import create_asr_adapter
    from local_voice_transcriber.diarization import (
        CommunityDiarizationAdapter,
        NemotronDiarizationAdapter,
        SherpaDiarizationAdapter,
    )
    from local_voice_transcriber.runtime import load_asr_model_packs

    manifest = arguments.manifest.resolve(strict=True)
    root = arguments.models_root.resolve(strict=True)
    packs = load_asr_model_packs(manifest, models_root=root)
    start = time.perf_counter()
    adapter = create_asr_adapter(
        packs,
        models_root=root,
        device=arguments.device,
        compute_type=arguments.compute_type,
        threads=arguments.threads,
        batch_size=arguments.batch_size,
    )
    result = adapter.transcribe(arguments.wav)
    asr_seconds = time.perf_counter() - start
    diarization = None
    diarization_seconds = None
    diarization_sources = {
        "sherpa": (SherpaDiarizationAdapter, packs.diarization),
        "community-1": (CommunityDiarizationAdapter, packs.community_diarization),
        "nemotron-3": (NemotronDiarizationAdapter, packs.nemotron_diarization),
    }
    diarizer_type, diarization_pack = diarization_sources[packs.diarization_engine]
    if arguments.diarize and diarization_pack is not None:
        start = time.perf_counter()
        diarizer = diarizer_type(
            diarization_pack, models_root=root, audio_root=arguments.wav.resolve().parent
        )
        intervals = diarizer.diarize(arguments.wav)
        if packs.diarization_engine != "sherpa":
            intervals = diarizer.last_result.regular_intervals
        diarization = [asdict(item) for item in intervals]
        diarization_seconds = time.perf_counter() - start
    versions = {}
    for name in ("onnx-asr", "whisperx", "faster-whisper", "torch", "sherpa-onnx"):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            pass
    arguments.worker_output.write_text(
        json.dumps(
            {
                "segments": [asdict(item) for item in result.segments],
                "language": result.language,
                "manifest_sha256": sha256(manifest),
                "manifest": json.loads(manifest.read_text("utf-8")),
                "asr_seconds": asr_seconds,
                "diarization_seconds": diarization_seconds,
                "diarization_engine": packs.diarization_engine if diarization is not None else None,
                "diarization": diarization,
                "local_speaker_group_count": (
                    len({item["speaker_group_id"] for item in diarization})
                    if diarization is not None
                    else None
                ),
                "versions": versions,
                "device": arguments.device,
                "compute_type": arguments.compute_type,
                "threads": arguments.threads,
                "batch_size": arguments.batch_size,
                "network_policy": NETWORK_POLICY,
                "network_policy_limits": NETWORK_POLICY_LIMITS,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


class NoScribeParser(HTMLParser):
    """Read timestamp anchors for an explicitly imported, separately timed baseline."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.current = None
        self.fragments: list[str] = []
        self.segments: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a" or self.current is not None:
            return
        attrs = dict(attrs)
        match = re.fullmatch(r"ts_(\d+)_(\d+)_(S\d+)", attrs.get("name") or attrs.get("id") or "")
        if match:
            start, end, speaker = match.groups()
            if int(end) <= int(start):
                raise ValueError("Invalid noScribe interval")
            self.current = {"start_ms": int(start), "end_ms": int(end), "speaker": speaker}
            self.fragments = []

    def handle_data(self, data):
        if self.current:
            self.fragments.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.current:
            text = " ".join("".join(self.fragments).split())
            self.current["text"] = re.sub(r"^S\d+:\s*(?:\[[0-9:.,]+\]\s*)?", "", text)
            self.segments.append(self.current)
            self.current = None


def scribe_import(path: Path) -> tuple[str, list[dict] | None]:
    """Read the batch API's single-channel JSON export without calling the provider."""
    data = json.loads(path.read_text("utf-8"))
    if (not isinstance(data, dict) or not isinstance(data.get("text"), str)
            or not isinstance(data.get("words"), list)):
        raise ValueError("Expected a single transcription with word timestamps from Scribe")
    spans = []
    for word in data["words"]:
        if not isinstance(word, dict):
            raise ValueError("Expected object entries in the Scribe word list")
        if word.get("type") != "word":
            continue
        label, start, end = word.get("speaker_id"), word.get("start"), word.get("end")
        if (not isinstance(label, str) or not label.strip()
                or not all(type(value) in (int, float) and math.isfinite(value)
                           for value in (start, end))
                or not 0 <= start <= end):
            return data["text"], None
        first, last = round(start * 1000), round(end * 1000)
        if last > first:
            spans.append({"speaker": label, "start_ms": first, "end_ms": last})
    return data["text"], spans


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wav", required=True, type=Path, help="Same PCM WAV 16kHz mono for all engines"
    )
    parser.add_argument(
        "--models-root", type=Path, help="Default model root; otherwise manifest parent"
    )
    parser.add_argument(
        "--profile-root",
        action="append",
        default=[],
        metavar="NAME=ROOT",
        help="Override model root for one profile",
    )
    parser.add_argument("--profile", action="append", default=[], metavar="NAME=MANIFEST")
    parser.add_argument(
        "--output", type=Path, help="New report directory; existing directory is refused"
    )
    parser.add_argument("--reference", type=Path, help="Human verified text for this exact WAV")
    parser.add_argument(
        "--speaker-reference", type=Path, help="Manual speaker timeline in millisecond JSON",
    )
    parser.add_argument("--speaker-reference-source-sha256", help="Hash of the annotated WAV")
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--compute-type", default="int8")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("--diarize", action="store_true")
    parser.add_argument(
        "--noscribe-html", type=Path, help="Import a noScribe run on the exact same WAV"
    )
    parser.add_argument(
        "--noscribe-source-sha256", help="Required source hash attestation for imported baseline"
    )
    parser.add_argument(
        "--noscribe-seconds", type=float, help="Measured total of imported run, never inferred"
    )
    parser.add_argument("--scribe-json", type=Path, help="Import an existing Scribe batch response")
    parser.add_argument("--scribe-source-sha256", help="Hash of the exact WAV sent to Scribe")
    parser.add_argument("--scribe-seconds", type=float, help="Measured end-to-end Scribe time")
    parser.add_argument("--manifest", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--worker-output", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker_output:
        _worker(args)
        return
    if args.output is None or args.threads < 1 or args.batch_size < 1 or args.timeout < 1:
        parser.error("New --output directory and positive resource/time limits are required")
    wav = args.wav.resolve(strict=True)
    with wave.open(str(wav), "rb") as audio:
        if (
            audio.getframerate(),
            audio.getnchannels(),
            audio.getsampwidth(),
            audio.getcomptype(),
        ) != (16000, 1, 2, "NONE"):
            parser.error("Input must be uncompressed PCM16 WAV 16kHz mono")
        duration = audio.getnframes() / 16000
    audio_hash = sha256(wav)
    profiles = []
    for item in args.profile:
        name, separator, manifest = item.partition("=")
        if not separator or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
            parser.error("Profiles must be NAME=MANIFEST with a safe unique name")
        profiles.append((name, Path(manifest).resolve()))
    names = {name.casefold() for name, _ in profiles}
    if len(names) != len(profiles) or names.intersection({"noscribe", "scribe", "report"}):
        parser.error("Profile names must be unique and distinct from noscribe, scribe and report")
    roots = {}
    for item in args.profile_root:
        name, separator, root = item.partition("=")
        if not separator or not root or name not in {name for name, _ in profiles} or name in roots:
            parser.error("Profile roots must be unique NAME=ROOT entries for requested profiles")
        roots[name] = Path(root).resolve()
    if args.noscribe_html and args.noscribe_source_sha256 != audio_hash:
        parser.error("Imported noScribe baseline must attest the exact WAV SHA-256")
    if args.scribe_json and args.scribe_source_sha256 != audio_hash:
        parser.error("Imported Scribe baseline must attest the exact WAV SHA-256")
    for seconds in (args.noscribe_seconds, args.scribe_seconds):
        if seconds is not None and (seconds <= 0 or not math.isfinite(seconds)):
            parser.error("Elapsed time must be a positive finite measurement")
    reference = args.reference.read_text("utf-8") if args.reference else None
    speaker_reference = None
    if args.speaker_reference:
        if args.speaker_reference_source_sha256 != audio_hash:
            parser.error("Speaker reference must attest the annotated WAV SHA-256")
        rows = json.loads(args.speaker_reference.read_text("utf-8"))
        duration_ms = round(duration * 1000)
        if not isinstance(rows, list) or any(row["end_ms"] > duration_ms for row in rows):
            parser.error("Reference speaker intervals must fit within the exact WAV timeline")
        speaker_reference = _speaker_spans(rows, duration_ms)
    scribe = scribe_import(args.scribe_json) if args.scribe_json else None
    args.output.mkdir(parents=True, exist_ok=False)
    report = {
        "schema_version": 1,
        "created_at": datetime.now(UTC).isoformat(),
        "source_sha256": audio_hash,
        "audio_duration_seconds": duration,
        "reference_sha256": sha256(args.reference) if args.reference else None,
        "speaker_reference_sha256": (
            sha256(args.speaker_reference) if args.speaker_reference else None
        ),
        "host": {
            "platform": platform.platform(),
            "processor": platform.processor(),
            "python": platform.python_version(),
        },
        "timing_policy": (
            "sequential isolated fresh processes; includes model loading and verification"
        ),
        "results": [],
    }
    for name, manifest in profiles:
        result = {"profile": name, "status": "unavailable"}
        if manifest.is_file():
            artifact = args.output / f"{name}.json"
            command = [
                sys.executable,
                str(Path(__file__).resolve()),
                "--wav",
                str(wav),
                "--models-root",
                str(roots.get(name, args.models_root or manifest.parent).resolve()),
                "--manifest",
                str(manifest),
                "--worker-output",
                str(artifact.resolve()),
                "--device",
                args.device,
                "--compute-type",
                args.compute_type,
                "--threads",
                str(args.threads),
                "--batch-size",
                str(args.batch_size),
            ]
            if args.diarize:
                command.append("--diarize")
            start = time.perf_counter()
            with (args.output / f"{name}.log").open("wb") as log:
                try:
                    completed = subprocess.run(
                        command,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=args.timeout,
                        check=False,
                    )
                    result["status"] = "completed" if completed.returncode == 0 else "failed"
                    result["exit_code"] = completed.returncode
                except subprocess.TimeoutExpired:
                    result["status"] = "timeout"
            result["elapsed_seconds"] = time.perf_counter() - start
            if result["status"] == "completed":
                data = json.loads(artifact.read_text("utf-8"))
                result.update(summarize(data["segments"], duration, reference))
                result.update(
                    {
                        key: data[key]
                        for key in (
                            "asr_seconds",
                            "diarization_seconds",
                            "diarization_engine",
                            "manifest_sha256",
                            "versions",
                            "network_policy",
                            "network_policy_limits",
                            "local_speaker_group_count",
                        )
                    }
                )
                result["real_time_factor"] = (
                    result["elapsed_seconds"] / duration if duration else None
                )
                result["artifact"] = artifact.name
                intervals = data["diarization"]
                result["diarization_metrics"] = speaker_metrics(
                    speaker_reference,
                    [{**row, "speaker": row["speaker_group_id"]} for row in intervals]
                    if intervals is not None else None,
                    duration,
                )
        report["results"].append(result)
    baseline = {"profile": "noscribe", "status": "unavailable"}
    if args.noscribe_html:
        html_parser = NoScribeParser()
        html_parser.feed(args.noscribe_html.read_text("utf-8"))
        html_parser.close()
        if html_parser.current or not html_parser.segments:
            raise ValueError("No complete timestamp anchors in noScribe HTML")
        baseline.update(
            status="imported",
            source_attestation="operator_provided",
            elapsed_seconds=args.noscribe_seconds,
            artifact_sha256=sha256(args.noscribe_html),
            noscribe_speaker_group_count=len({item["speaker"] for item in html_parser.segments}),
        )
        baseline.update(summarize(html_parser.segments, duration, reference))
        baseline["diarization_metrics"] = speaker_metrics(speaker_reference, [
            row for row in html_parser.segments
            if row["text"].strip() and not PAUSE_MARKER.fullmatch(row["text"])
        ], duration)
        (args.output / "noscribe.json").write_text(
            json.dumps(html_parser.segments, ensure_ascii=False, indent=2), "utf-8"
        )
    report["results"].append(baseline)
    if scribe is not None:
        transcript, spans = scribe
        report["results"].append({
            "profile": "scribe", "status": "imported", "source_attestation": "operator_provided",
            "elapsed_seconds": args.scribe_seconds, "artifact_sha256": sha256(args.scribe_json),
            "audio_duration_seconds": duration,
            "word_count": len(words(transcript)),
            "wer": word_error_rate(reference, transcript) if reference is not None else None,
            "diarization_engine": "scribe_word_timestamps",
            "diarization_metrics": speaker_metrics(speaker_reference, spans, duration),
        })
    (args.output / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), "utf-8"
    )
    print(f"Report: {args.output / 'report.json'}")


if __name__ == "__main__":
    main()
