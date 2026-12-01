"""Register local GigaAM and Nemotron pipelines in the pinned WhisperX ASR service."""
from pathlib import Path


def replace_once(source, before, after):
    if source.count(before) != 1:
        raise RuntimeError(f"Unexpected WhisperX implementation at {before!r}")
    return source.replace(before, after, 1)


path = Path("/workspace/app/pipeline.py")
source = path.read_text(encoding="utf-8")
changes = (
    (
        "import whisperx\n",
        "import whisperx\n\nfrom app import gigaam_backend, nemotron_backend\n",
    ),
    (
        "        name in set(get_canonical_models())\n",
        "        name in gigaam_backend.MODEL_IDS\n"
        "        or name in nemotron_backend.ASR_MODELS\n"
        "        or name in set(get_canonical_models())\n",
    ),
    (
        "    model_name = resolve_model_name(model_name)\n"
        "    transcribe_options: Dict[str, Any] = {\n",
        "    model_name = resolve_model_name(model_name)\n"
        "    asr_model = nemotron_backend.ASR_MODELS.get(model_name, model_name)\n"
        "    if asr_model in gigaam_backend.MODEL_IDS:\n"
        "        logger.info(\"Starting %s transcription on local CPU\", model_name)\n"
        "        return gigaam_backend.transcribe(audio, language=language, task=task, model_name=asr_model)\n"
        "    transcribe_options: Dict[str, Any] = {\n",
    ),
    (
        '    if result.get("_asr_backend") == "qwen3" or result.get("_qwen_align"):\n',
        '    if result.get("_asr_backend") == "gigaam":\n'
        "        return result\n"
        '    if result.get("_asr_backend") == "qwen3" or result.get("_qwen_align"):\n',
    ),
    (
        '    if (\n        result.get("_asr_backend") == "qwen3"\n',
        '    if result.get("_asr_backend") == "gigaam":\n'
        "        result = gigaam_backend.split_speaker_changes(result)\n"
        '    elif (\n        result.get("_asr_backend") == "qwen3"\n',
    ),
    (
        '        result.get("_asr_backend") == "qwen3" or result.get("_qwen_align")\n',
        '        result.get("_asr_backend") in ("qwen3", "gigaam") or result.get("_qwen_align")\n',
    ),
)
for before, after in changes:
    source = replace_once(source, before, after)

source = replace_once(
    source,
    '    result = transcribe(\n        audio,\n        model_name=model_name,\n',
    '    use_nemotron = model_name in nemotron_backend.ASR_MODELS\n'
    '    if use_nemotron and should_diarize and any(\n'
    '        value is not None for value in (num_speakers, min_speakers, max_speakers)\n'
    '    ):\n'
    '        raise ValueError("Nemotron determines the number of speakers automatically; leave speaker counts empty")\n'
    '    result = transcribe(\n        audio,\n        model_name=model_name,\n',
)
source = replace_once(
    source,
    '            return_speaker_embeddings=return_speaker_embeddings,\n        )\n\n    # Non-whisper',
    '            return_speaker_embeddings=return_speaker_embeddings,\n'
    '            engine="nemotron" if use_nemotron else "pyannote",\n'
    '        )\n\n    # Non-whisper',
)
source = replace_once(
    source,
    '    return_speaker_embeddings: bool = False,\n) -> Tuple[dict, Optional[dict]]:\n    """\n    Run pyannote',
    '    return_speaker_embeddings: bool = False,\n    engine: str = "pyannote",\n) -> Tuple[dict, Optional[dict]]:\n    """\n    Run pyannote',
)
source = replace_once(
    source,
    '                                                       return_speaker_embeddings)\n',
    '                                                       return_speaker_embeddings, engine)\n',
)
source = replace_once(
    source,
    '    if DIARIZE_ON_ERROR == "fail":\n        raise DiarizationError',
    '    if DIARIZE_ON_ERROR == "fail" or engine == "nemotron":\n        raise DiarizationError',
)
source = replace_once(
    source,
    '    if not HF_TOKEN:\n        logger.warning("Speaker diarization requested but HF_TOKEN not set")',
    '    if not HF_TOKEN:\n'
    '        if engine == "nemotron":\n'
    '            raise DiarizationError("WeSpeaker is unavailable: HF_TOKEN is not set")\n'
    '        logger.warning("Speaker diarization requested but HF_TOKEN not set")',
)
source = replace_once(
    source,
    'def _diarize_once(audio, result, diarize_params, return_speaker_embeddings):\n'
    '    speaker_embeddings = None\n'
    '    diarize_model = load_diarize_pipeline()\n'
    '    diarize_output = diarize_model(audio, **diarize_params)\n',
    'def _diarize_once(audio, result, diarize_params, return_speaker_embeddings, engine="pyannote"):\n'
    '    speaker_embeddings = None\n'
    '    if engine == "nemotron":\n'
    '        embedder = load_diarize_pipeline().model._embedding if return_speaker_embeddings else None\n'
    '        diarize_output = nemotron_backend.run(audio, embedder)\n'
    '        if not return_speaker_embeddings:\n'
    '            diarize_output = diarize_output[0]\n'
    '    else:\n'
    '        diarize_model = load_diarize_pipeline()\n'
    '        diarize_output = diarize_model(audio, **diarize_params)\n',
)
source = replace_once(
    source,
    '        logger.info(f"Received speaker embeddings for {len(speaker_embeddings)} speakers")\n',
    '        logger.info(f"Received speaker embeddings for {len(speaker_embeddings or {})} speakers")\n',
)
compile(source, str(path), "exec")
path.write_text(source, encoding="utf-8")
