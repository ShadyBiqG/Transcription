"""Adapt Speakr's bundled canary to the local GigaAM and diarization pairs."""
from pathlib import Path

path = Path('/app/src/services/voice_embedding_check.py')
source = path.read_text(encoding='utf-8')


def replace_once(before, after):
    global source
    if source.count(before) != 1:
        raise RuntimeError(f'Unexpected Speakr voice check: {before!r}')
    source = source.replace(before, after, 1)


replace_once(
    'def probe_backend():\n',
    'GIGAAM_PYANNOTE = "gigaam-v3-e2e-ctc"\n'
    'GIGAAM_NEMOTRON = "gigaam-v3-e2e-ctc-nemotron"\n'
    'GIGAAM_V4_PYANNOTE = "gigaam-v4-rnnt"\n'
    'GIGAAM_V4_NEMOTRON = "gigaam-v4-rnnt-nemotron"\n'
    'NEMOTRON_MODELS = (GIGAAM_NEMOTRON, GIGAAM_V4_NEMOTRON)\n'
    'LOCAL_GIGAAM_ALTERNATIVES = {\n'
    '    GIGAAM_PYANNOTE: GIGAAM_NEMOTRON,\n'
    '    GIGAAM_NEMOTRON: GIGAAM_PYANNOTE,\n'
    '    GIGAAM_V4_PYANNOTE: GIGAAM_V4_NEMOTRON,\n'
    '    GIGAAM_V4_NEMOTRON: GIGAAM_V4_PYANNOTE,\n'
    '}\n\n\n'
    'def _probe_one(model):\n',
)
replace_once(
    "                language='en',\n                diarize=True,\n"
    "                min_speakers=1,\n                max_speakers=1,\n"
    "                model=default_transcription_model(),\n",
    "                language='ru' if model in LOCAL_GIGAAM_ALTERNATIVES else 'en',\n"
    "                diarize=True,\n"
    "                min_speakers=None if model in NEMOTRON_MODELS else 1,\n"
    "                max_speakers=None if model in NEMOTRON_MODELS else 1,\n"
    "                model=model,\n",
)
replace_once(
    "task_key=audio_task_key('speakr-voice-check', CANARY_PATH),",
    "task_key=audio_task_key('speakr-voice-check-' + str(model), CANARY_PATH),",
)
replace_once(
    '    return [float(x) for x in vector]\n\n\ndef load_reference():',
    '''    return [float(x) for x in vector]


def probe_backend():
    """Validate the selected pipeline and the other local GigaAM pipeline.

    Both must match the existing reference before Speakr changes its current
    space. A failed or inconclusive check never creates a new reference.
    """
    model = default_transcription_model()
    vector = _probe_one(model)
    if model in LOCAL_GIGAAM_ALTERNATIVES:
        other = LOCAL_GIGAAM_ALTERNATIVES[model]
        other_vector = _probe_one(other)
        pairs = [('between GigaAM diarizers', vector, other_vector)]
        reference = load_reference() or {}
        if reference.get('clip_version') == CANARY_CLIP_VERSION and reference.get('embedding'):
            pairs.append((f'{other} against the saved reference', other_vector, reference['embedding']))
        for name, first, second in pairs:
            sim = cosine_similarity(first, second)
            if sim is None or not math.isfinite(sim) or sim < SIMILARITY_THRESHOLD:
                formatted = f'{sim:.6f}' if sim is not None and math.isfinite(sim) else 'invalid'
                raise CanaryUnavailable(f'voice embedding compatibility check {name} failed '
                                        f'(similarity {formatted}, expected {SIMILARITY_THRESHOLD})')
            logger.info('Voice embedding compatibility %s: %.6f', name, sim)
    return vector


def load_reference():''',
)
replace_once(
    "    if reference and not force and reference.get('backend_fingerprint') == fingerprint:\n",
    "    if (reference and not force and default_transcription_model() not in LOCAL_GIGAAM_ALTERNATIVES\n"
    "            and reference.get('backend_fingerprint') == fingerprint):\n",
)
replace_once(
    "        status = get_status(app)\n        status['detail'] = f'check could not run: {e}'\n        return status\n",
    "        if reference and reference.get('status') != STATUS_CHANGED:\n"
    "            reference.update(status=STATUS_UNKNOWN, detail=f'check could not run: {e}',\n"
    "                             checked_at=datetime.utcnow().isoformat())\n"
    "            save_reference(reference)\n"
    "        status = get_status(app)\n"
    "        status['status'] = STATUS_CHANGED if status['status'] == STATUS_CHANGED else STATUS_UNKNOWN\n"
    "        status['detail'] = f'check could not run: {e}'\n"
    "        return status\n",
)
compile(source, str(path), 'exec')
path.write_text(source, encoding='utf-8')
