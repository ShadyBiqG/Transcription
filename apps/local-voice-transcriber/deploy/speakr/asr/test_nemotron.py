"""Offline smoke test of the actual ASR + Nemotron + WeSpeaker pipeline."""
from whisperx.audio import load_audio
from app import pipeline

audio = load_audio("/analysis/ru-two-speakers.wav")
result, vectors = pipeline.run_pipeline(
    audio, model_name="gigaam-v3-e2e-ctc-nemotron", language="ru",
    return_speaker_embeddings=True,
)
speakers = {segment.get("speaker") for segment in result["segments"] if segment.get("speaker")}
assert result["_diarization"]["status"] == "ok", result["_diarization"]
assert len(speakers) >= 2, speakers
assert vectors and all(len(vector) == 256 for vector in vectors.values())
assert set(vectors).issubset(speakers)
try:
    pipeline.run_pipeline(audio, model_name="gigaam-v3-e2e-ctc-nemotron", num_speakers=3)
except ValueError:
    pass
else:
    raise AssertionError("Nemotron must not silently ignore an exact speaker count")
print(f"OK: {len(speakers)} speakers, {len(vectors)} 256-dimensional WeSpeaker vectors")
