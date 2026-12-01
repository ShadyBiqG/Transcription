"""Compare actual embeddings from both GigaAM diarization choices."""
import numpy as np
from whisperx.audio import load_audio
from app import pipeline

audio = load_audio("/tmp/voice_canary_v1.wav")
for nemotron_model, pyannote_model in pipeline.nemotron_backend.ASR_MODELS.items():
    vectors = []
    for model, opts in ((pyannote_model, {"num_speakers": 1}), (nemotron_model, {})):
        result, embedding = pipeline.run_pipeline(audio, model_name=model, language="ru",
                                                   return_speaker_embeddings=True, **opts)
        assert result["_diarization"]["status"] == "ok"
        assert embedding and len(embedding) == 1, (model, list(embedding or {}))
        vector = np.asarray(next(iter(embedding.values())))
        assert vector.shape == (256,), (model, vector.shape)
        vectors.append(vector)
    a, b = vectors
    similarity = np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b))
    assert similarity >= 0.98, (pyannote_model, similarity)
    print(f"{pyannote_model}: cross-engine cosine similarity {similarity:.6f}", flush=True)
