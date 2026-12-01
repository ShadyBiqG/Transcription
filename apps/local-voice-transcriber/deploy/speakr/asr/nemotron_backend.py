"""Nemotron diarization with Community-1's WeSpeaker embedding space."""
import hashlib
import json
import os
import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np
import pandas as pd
import torch

from app import gigaam_backend

ASR_MODELS = {
    "gigaam-v3-e2e-ctc-nemotron": gigaam_backend.MODEL_ID,
    "gigaam-v4-rnnt-nemotron": gigaam_backend.V4_MODEL_ID,
}
MODEL = Path("/nemotron-model/model.gguf")
SHA256 = "08456d9e22cd9a323c0364d98375f3746d6e68507ebb705cd46438c534c7a3a1"


def run(audio, embedding_model=None):
    digest = hashlib.sha256()
    with MODEL.open("rb") as model_file:
        for block in iter(lambda: model_file.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != SHA256:
        raise RuntimeError("Nemotron model checksum mismatch")
    with tempfile.TemporaryDirectory(prefix="nemotron-") as directory:
        audio_path = Path(directory) / "input.wav"
        out_path = Path(directory) / "diarization.json"
        with wave.open(str(audio_path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
        env = dict(os.environ, HF_HUB_OFFLINE="1", LD_LIBRARY_PATH="/opt/nemo/lib")
        subprocess.run(
            ["/opt/nemo/bin/nemo-speech", "diarize", str(audio_path),
             "--model", str(MODEL), "--device", "cpu", "--preset", "v3-offline",
             "--format", "json", "--output", str(out_path)],
            check=True, timeout=3600, env=env, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        rows = json.loads(out_path.read_text(encoding="utf-8"))["segments"]
    segments = []
    for row in rows:
        start, end = float(row["start"]), float(row["end"])
        if 0 <= start < end <= len(audio) / 16000 + 0.1:
            segments.append({"start": start, "end": end,
                             "speaker": f"SPEAKER_{int(row['speaker']):02d}"})
    frame = pd.DataFrame(segments, columns=["start", "end", "speaker"])
    vectors = {}
    if embedding_model is not None:
        for speaker in sorted({row["speaker"] for row in segments}):
            chunks = []
            for row in segments:
                if row["speaker"] != speaker:
                    continue
                a, b = int(row["start"] * 16000), min(len(audio), int(row["end"] * 16000))
                while b - a >= 32000 and len(chunks) < 20:
                    end = min(a + 80000, b)
                    overlap = any(other["speaker"] != speaker and other["start"] < end / 16000
                                  and other["end"] > a / 16000 for other in segments)
                    if not overlap:
                        chunks.append(audio[a:end])
                    a = end
            values = []
            for chunk in chunks:
                with torch.inference_mode():
                    vector = embedding_model(torch.from_numpy(chunk[None, None, :]))
                if np.isfinite(vector).all():
                    values.append(vector[0])
            if values:
                vectors[speaker] = np.mean(values, axis=0).tolist()
    return frame, vectors or None
