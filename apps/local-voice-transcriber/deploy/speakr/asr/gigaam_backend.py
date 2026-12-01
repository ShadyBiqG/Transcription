"""Local GigaAM recognition with native word times."""
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
import wave

import numpy as np

from gigaam_runtime.adapter import LocalModelPack, OfflineAsrAdapter

MODEL_ID = "gigaam-v3-e2e-ctc"
V4_MODEL_ID = "gigaam-v4-rnnt"
MODEL_IDS = (MODEL_ID, V4_MODEL_ID)
SAMPLE_RATE = 16_000
MODEL_ROOT = Path("/gigaam-models")
MANIFEST = Path("/workspace/gigaam-model-pack.json")
_recognition_lock = Lock()


@lru_cache(maxsize=1)
def _load_recognizer(pack_name, pack_directory, vad_name, vad_directory):
    from onnx_asr.loader import Manager
    from onnxruntime import SessionOptions

    options = SessionOptions()
    options.intra_op_num_threads = int(os.environ.get("OMP_NUM_THREADS", "8"))
    options.inter_op_num_threads = 1
    manager = Manager(sess_options=options, providers=["CPUExecutionProvider"])
    model = manager.create_asr(pack_name, local_dir=pack_directory, offline=True)
    vad = manager.create_vad(vad_name, local_dir=vad_directory, offline=True)
    return model.with_vad(vad).with_timestamps()


def _cached_loader(pack, vad):
    return _load_recognizer(pack.model_name, pack.directory, vad.model_name, vad.directory)


@lru_cache(maxsize=1)
def _adapter():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))

    def pack(entry):
        return LocalModelPack(entry["pack_id"], entry["model_name"],
                              MODEL_ROOT / entry["directory"], entry["files"])

    return OfflineAsrAdapter(pack(manifest["asr"]), models_root=MODEL_ROOT, language="ru",
                             vad_pack=pack(manifest["vad"]), loader=_cached_loader)


@lru_cache(maxsize=1)
def _load_v4():
    import gigaam

    pack = json.loads(MANIFEST.read_text(encoding="utf-8"))["asr_v4"]
    directory = MODEL_ROOT / pack["directory"]
    for name, expected_hash in pack["files"].items():
        digest = sha256()
        with (directory / name).open("rb") as model_file:
            for block in iter(lambda: model_file.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != expected_hash:
            raise ValueError(f"GigaAM v4 model checksum mismatch: {name}")
    model = gigaam.load_model("v4_rnnt", device="cpu", download_root=str(directory))
    return model, directory / "vad.ckpt"


def transcribe(audio, *, language, task, model_name=MODEL_ID):
    v4 = model_name == V4_MODEL_ID
    languages = (None, "", "auto", "ru", "en") if v4 else (None, "", "auto", "ru")
    if task != "transcribe" or language not in languages:
        supported = "Russian or English" if v4 else "Russian"
        raise ValueError(f"GigaAM supports {supported} transcription. Select {supported} or Auto.")
    with TemporaryDirectory(prefix="gigaam-") as directory:
        wav_path = Path(directory) / "audio.wav"
        pcm = np.clip(audio * 32768, -32768, 32767).astype("<i2")
        with wave.open(str(wav_path), "wb") as output:
            output.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
            output.writeframes(pcm.tobytes())
        with _recognition_lock:
            if v4:
                return _transcribe_v4(wav_path, language or "ru")
            recognized = _adapter().transcribe(wav_path)

    segments = []
    for segment in recognized.segments:
        if not segment.text:
            continue
        words = [
            {"word": word.text, "start": word.start_ms / 1000, "end": word.end_ms / 1000}
            for word in segment.words if word.end_ms > word.start_ms
        ]
        segments.append({
            "text": segment.text,
            "start": segment.start_ms / 1000,
            "end": segment.end_ms / 1000,
            "words": words,
        })
    return _format_result(segments, recognized.language)


def _transcribe_v4(wav_path, language):
    model, vad_path = _load_v4()
    recognized = model.transcribe_longform(
        str(wav_path), word_timestamps=True, fr_batch_size=2, vad_model_path=str(vad_path)
    )["e2e"]
    segments = [
        {
            "text": segment.text,
            "start": segment.start,
            "end": segment.end,
            "words": [
                {"word": word.text, "start": word.start, "end": word.end}
                for word in segment.words or [] if word.end > word.start
            ],
        }
        for segment in recognized.segments if segment.text
    ]
    return _format_result(segments, "ru" if language == "auto" else language)


def _format_result(segments, language):
    return {"language": language, "segments": segments, "_asr_backend": "gigaam",
            "word_segments": [word for segment in segments for word in segment["words"]]}


def split_speaker_changes(result):
    from app.qwen3_backend import resegment_by_speaker

    segments = []
    for segment in result["segments"]:
        words = segment.get("words", [])
        speakers = {word["speaker"] for word in words if word.get("speaker")}
        if (len(speakers) > 1 and all(word.get("speaker") for word in words)
                and " ".join(word["word"] for word in words).split() == segment["text"].split()):
            split = resegment_by_speaker({"segments": [segment]})["segments"]
            if " ".join(row["text"] for row in split).split() == segment["text"].split():
                segments.extend(split)
                continue
        segments.append(segment)
    result["segments"] = segments
    return result
