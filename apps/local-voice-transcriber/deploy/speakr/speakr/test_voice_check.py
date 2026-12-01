"""Regression checks for the local dual-engine voice canary."""
from src.services import voice_embedding_check as check
from unittest.mock import patch

original_probe, original_default, original_reference = check._probe_one, check.default_transcription_model, check.load_reference
try:
    for model, alternative in check.LOCAL_GIGAAM_ALTERNATIVES.items():
        seen = []
        check.default_transcription_model = lambda: model
        check.load_reference = lambda: {'clip_version': check.CANARY_CLIP_VERSION, 'embedding': [1.0, 0.0]}
        check._probe_one = lambda chosen: seen.append(chosen) or [1.0, 0.0]
        assert check.probe_backend() == [1.0, 0.0]
        assert seen == [model, alternative]
        check._probe_one = lambda chosen: [1.0, 0.0] if chosen == model else [0.0, 1.0]
        try:
            check.probe_backend()
        except check.CanaryUnavailable:
            pass
        else:
            raise AssertionError('An incompatible alternative was accepted')
        check._probe_one = lambda chosen: [1.0, 0.0]
        check.load_reference = lambda: {'clip_version': check.CANARY_CLIP_VERSION, 'embedding': [0.0, 1.0]}
        try:
            check.probe_backend()
        except check.CanaryUnavailable:
            pass
        else:
            raise AssertionError('An incompatible saved reference was accepted')
    print('OK: both choices checked; incompatible embeddings rejected')
finally:
    check._probe_one, check.default_transcription_model, check.load_reference = original_probe, original_default, original_reference

reference = {'clip_version': check.CANARY_CLIP_VERSION, 'embedding': [1.0, 0.0], 'status': check.STATUS_OK}
saved = []
with patch.object(check, 'embeddings_supported', return_value=True), \
     patch.object(check, 'load_reference', return_value=reference), \
     patch.object(check, 'backend_fingerprint', return_value='test'), \
     patch.object(check, '_spaces'), \
     patch.object(check, 'default_transcription_model', return_value=check.GIGAAM_PYANNOTE), \
     patch.object(check, 'probe_backend', side_effect=check.CanaryUnavailable('test failure')), \
     patch.object(check, 'save_reference', side_effect=lambda value: saved.append(dict(value))), \
     patch.object(check, 'get_status', side_effect=lambda app: dict(reference)):
    result = check.check_voice_embeddings(None, force=True)
    assert result['status'] == check.STATUS_UNKNOWN
    assert saved[0]['embedding'] == [1.0, 0.0]
    assert 'test failure' in saved[0]['detail']
print('OK: failed checks report unknown and preserve the reference')
