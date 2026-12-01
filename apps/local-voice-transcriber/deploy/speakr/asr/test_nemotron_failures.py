"""Verify that unsupported options and failed diarization are never silent."""
from types import SimpleNamespace

import numpy as np
import pandas as pd
from app import pipeline

audio = np.zeros(16000, dtype=np.float32)
for model in pipeline.nemotron_backend.ASR_MODELS:
    for parameter in ("num_speakers", "min_speakers", "max_speakers"):
        try:
            pipeline.run_pipeline(audio, model_name=model, **{parameter: 3})
        except ValueError as error:
            assert "leave speaker counts empty" in str(error)
        else:
            raise AssertionError(f"{model} silently ignored {parameter}")

pipeline.HF_TOKEN = "offline-test"
def fail(*args, **kwargs):
    raise RuntimeError("simulated failure")
pipeline.nemotron_backend.run = fail
try:
    pipeline.diarize(audio, {"segments": []}, engine="nemotron")
except pipeline.DiarizationError:
    pass
else:
    raise AssertionError("Nemotron failure was silently ignored")
print("OK: unsupported counts and diarization failures are reported")

pipeline.load_diarize_pipeline = lambda: SimpleNamespace(model=SimpleNamespace(_embedding=object()))
tracks = pd.DataFrame([{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"}])
pipeline.nemotron_backend.run = lambda *_: (tracks, None)
transcript = {"segments": [{"start": 0.0, "end": 1.0, "text": "Да"}]}
result, embeddings = pipeline.diarize(audio, transcript, return_speaker_embeddings=True, engine="nemotron")
assert result["_diarization"]["status"] == "ok"
assert result["segments"][0]["speaker"] == "SPEAKER_00"
assert embeddings is None
print("OK: speech is labelled when no segment is long enough for an embedding")
