import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from local_voice_transcriber.analysis.local_api import LocalAnalysisClient
from local_voice_transcriber.analysis.models import AnalysisOutputLimitError
from local_voice_transcriber.analysis.worker import AnalysisWorker


def test_truncated_completion_has_specific_failure_and_never_parses_partial_json(monkeypatch):
    client = LocalAnalysisClient("http://127.0.0.1:18084")
    monkeypatch.setattr(client, "_request", lambda *args: {
        "choices": [{"finish_reason": "length", "message": {"content": '{"summary":'}}]
    })
    with pytest.raises(AnalysisOutputLimitError) as raised:
        client.complete([], max_tokens=1536)
    assert raised.value.code == "analysis_output_limit"


def test_worker_does_not_repeat_an_identical_truncated_generation():
    from types import SimpleNamespace

    instance = object.__new__(AnalysisWorker)
    instance.repository = SimpleNamespace(checkpoint=lambda *args: None)
    instance._call = AsyncMock(side_effect=AnalysisOutputLimitError())
    instance.settings = SimpleNamespace(output_tokens=1536)
    with pytest.raises(AnalysisOutputLimitError):
        asyncio.run(instance._document([], {}, {"id": "run", "profile_hash": "hash"},
                                       "execution", None, None, "map-0"))
    assert instance._call.await_count == 1


@pytest.mark.parametrize("repair_fits", [True, False])
def test_invalid_quote_retry_adds_feedback_and_checks_exact_token_budget(repair_fits):
    from types import SimpleNamespace

    from local_voice_transcriber.analysis.models import AnalysisValidationError

    empty = {"summary": {"text": "", "evidence": []}, "topics": [], "decisions": [],
             "action_items": [], "open_questions": [], "key_moments": [], "warnings": []}
    invalid = {**empty, "summary": {"text": "claim", "evidence": [
        {"source_segment_id": "s1", "quote": "invented quote"}]}}
    calls = []
    checkpoints = []

    class Client:
        def count_tokens(self, messages):
            assert "validation_feedback" in json.loads(messages[-1]["content"].split("\n")[0])
            return 100 if repair_fits else 1000

        def complete(self, messages, **kwargs):
            calls.append(messages)
            return {"document": invalid if len(calls) == 1 else empty}

    instance = object.__new__(AnalysisWorker)
    instance.repository = SimpleNamespace(checkpoint=lambda *args: None,
                                          save_checkpoint=lambda *args: checkpoints.append(args))
    instance.settings = SimpleNamespace(output_tokens=100, input_tokens=500,
                                       context_tokens=1000, token_reserve=32)

    async def invoke(operation, *args):
        return operation()

    instance._call = invoke
    messages = [{"role": "user", "content": '{"segments":[]}\n/no_think'}]
    operation = instance._document(messages, {"segments": [{"source_segment_id": "s1",
        "text": "actual quote"}], "groups": []}, {"id": "run", "profile_hash": "hash"},
        "execution", None, Client(), "map-0")
    if repair_fits:
        assert asyncio.run(operation) == empty
        assert len(calls) == 2
        assert calls[0] != calls[1]
        assert "invented quote" not in calls[1][-1]["content"]
    else:
        with pytest.raises(AnalysisValidationError):
            asyncio.run(operation)
        assert len(calls) == 1
    rejected = [saved for saved in checkpoints if saved[2].startswith("rejected-")]
    assert len(rejected) == 1
    assert rejected[0][2] == "rejected-map-0-1"
    assert rejected[0][4]["validation_category"] == "evidence"
    assert rejected[0][4]["response"]["document"] == invalid
    # A rejected response is stored under a separate private key, never as a valid cache.
    accepted = [saved for saved in checkpoints if saved[2] == "map-0"]
    assert len(accepted) == int(repair_fits)
    if accepted:
        assert accepted[0][4]["document"] == empty


def test_failed_diagnostic_capture_keeps_original_validation_failure():
    from types import SimpleNamespace

    from local_voice_transcriber.analysis.models import AnalysisValidationError

    invalid = {"summary": {"text": "unsupported", "evidence": []}, "topics": [],
               "decisions": [], "action_items": [], "open_questions": [],
               "key_moments": [], "warnings": []}

    def unavailable(*args):
        raise OSError("diagnostic write unavailable")

    async def invoke(operation, *args):
        return operation()

    instance = object.__new__(AnalysisWorker)
    instance.repository = SimpleNamespace(checkpoint=lambda *args: None,
                                          save_checkpoint=unavailable)
    instance.settings = SimpleNamespace(output_tokens=100, input_tokens=500,
                                       context_tokens=1000, token_reserve=32)
    instance._call = invoke
    client = SimpleNamespace(complete=lambda *args, **kwargs: {"document": invalid},
                             count_tokens=lambda *args: 1000)
    messages = [{"role": "user", "content": '{"segments":[]}\n/no_think'}]
    with pytest.raises(AnalysisValidationError, match="без свидетельства"):
        asyncio.run(instance._document(messages, {"groups": [], "segments": []},
                                       {"id": "run", "profile_hash": "hash"},
                                       "execution", None, client, "map-0"))
