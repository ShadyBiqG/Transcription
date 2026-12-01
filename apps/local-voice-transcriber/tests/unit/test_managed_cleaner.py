from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from local_voice_transcriber.analysis.models import AnalysisSettings, AnalysisUnavailableError
from local_voice_transcriber.cleaning.deletion import CleanDraftCandidate
from local_voice_transcriber.cleaning.local_llm import (
    FallbackTranscriptCleaner,
    ResourceAwareCleaner,
)
from local_voice_transcriber.cleaning.managed import ManagedTranscriptCleaner
from local_voice_transcriber.jobs import JobRepository, JobStatus, OneWorkerDispatcher
from local_voice_transcriber.resources import (
    ResourceArbiter,
    ResourceBusyError,
    current_resource_owner,
    resource_lease_context,
)


@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    arbiter = ResourceArbiter(tmp_path / "test.sqlite3")
    arbiter.migrate()
    identities = {os.getpid(): "controller"}
    calls = []
    control = {"failure": None}
    monkeypatch.setattr(
        "local_voice_transcriber.resources._process_identity", lambda pid: identities.get(pid)
    )

    class FakeRuntime:
        endpoint = "http://127.0.0.1:18084"

        def __init__(self, _settings, resource_arbiter, *, owner_id):
            self.arbiter = resource_arbiter
            self.owner = owner_id
            self.started = False
            calls.append(("construct", owner_id))

        def start(self):
            calls.append(("start", self.owner))
            self.arbiter.begin_runtime_launch(self.owner)
            if control["failure"] == "start_before_spawn":
                self.arbiter.abort_runtime_launch(self.owner)
                raise AnalysisUnavailableError("Fake spawn failed")
            identities[12345] = "owned-runtime"
            self.arbiter.register_runtime(self.owner, 12345)
            self.started = True
            if control["failure"] == "start_after_spawn":
                raise AnalysisUnavailableError("Fake load failed")

        def stop(self):
            calls.append(("stop", self.owner))
            if control["failure"] == "stop":
                raise AnalysisUnavailableError("Fake stop unconfirmed")
            if self.started:
                identities.pop(12345)
                assert self.arbiter.unregister_runtime(self.owner, 12345)
                self.started = False

    class FakeClient:
        def __init__(self, endpoint, *, timeout_seconds):
            assert endpoint == FakeRuntime.endpoint
            assert timeout_seconds == 0.25

        def clean(self, _segments):
            owner = current_resource_owner()
            assert owner is not None and arbiter.owns(owner)
            assert identities[12345] == "owned-runtime"
            calls.append(("request", owner))
            if control["failure"] == "request":
                raise RuntimeError("Fake request failure")
            return CleanDraftCandidate(segment_texts={"noise": ""})

    monkeypatch.setattr("local_voice_transcriber.analysis.runtime.ManagedLlamaRuntime", FakeRuntime)
    monkeypatch.setattr(
        "local_voice_transcriber.cleaning.managed.LocalLlamaCppDeletionCleaner", FakeClient
    )
    return arbiter, calls, control


class Fallback:
    def __init__(self):
        self.calls = 0

    def clean(self, _segments):
        self.calls += 1
        return CleanDraftCandidate(segment_texts={})


def configured(arbiter, fallback):
    return ResourceAwareCleaner(
        FallbackTranscriptCleaner(
            fallback,
            primary=ManagedTranscriptCleaner(
                AnalysisSettings(), arbiter, request_timeout_seconds=0.25
            ),
        ),
        arbiter,
        wait_timeout_seconds=0,
    )


def test_managed_cleaner_success_stops_owned_runtime_before_release(environment):
    arbiter, calls, _control = environment
    fallback = Fallback()
    assert configured(arbiter, fallback).clean([]).segment_texts == {"noise": ""}
    assert [event for event, _owner in calls] == ["construct", "start", "request", "stop"]
    assert fallback.calls == 0
    assert arbiter.try_acquire("analysis", "next")


@pytest.mark.parametrize("failure", ["start_before_spawn", "start_after_spawn", "request"])
def test_managed_cleaner_failure_still_stops_then_falls_back(environment, failure):
    arbiter, calls, control = environment
    control["failure"] = failure
    fallback = Fallback()
    assert configured(arbiter, fallback).clean([]).segment_texts == {}
    assert calls[-1][0] == "stop"
    assert fallback.calls == 1
    assert arbiter.try_acquire("analysis", "next")


def test_stop_failure_is_resource_error_and_never_successful_fallback(environment):
    arbiter, _calls, control = environment
    control["failure"] = "stop"
    fallback = Fallback()
    with pytest.raises(ResourceBusyError):
        configured(arbiter, fallback).clean([])
    assert fallback.calls == 0
    assert not arbiter.try_acquire("analysis", "next")


def test_managed_cleaner_refuses_context_without_actual_admission(environment):
    arbiter, calls, _control = environment
    fallback = Fallback()
    with resource_lease_context("no-admission"):
        with pytest.raises(ResourceBusyError):
            configured(arbiter, fallback).clean([])
    assert fallback.calls == 0
    assert calls == []


def test_managed_cleaner_requires_context_before_constructing_runtime(environment):
    arbiter, calls, _control = environment
    with pytest.raises(RuntimeError, match="допуск"):
        ManagedTranscriptCleaner(AnalysisSettings(), arbiter).clean([])
    assert calls == []


def test_inherited_asr_cleanup_failure_prevents_publication_and_terminal_success(environment):
    arbiter, _calls, control = environment
    control["failure"] = "stop"
    fallback = Fallback()
    cleaner = configured(arbiter, fallback)
    jobs = JobRepository(arbiter.database_path, resource_arbiter=arbiter)
    jobs.migrate()
    jobs.create_job(job_id="job", owner_id="user", source_name="fake", source_path="fake")
    jobs.create_run(run_id="run", job_id="job", request_id="req", asr_pack_id="asr")
    published = []

    class Processor:
        async def process(self, _job, _run, _cancel):
            await asyncio.to_thread(cleaner.clean, [])
            published.append(True)

    # Dispatcher tries safe failure finalization; a still-live owned child
    # prevents releasing admission or reporting a terminal run.
    with pytest.raises(RuntimeError):
        asyncio.run(OneWorkerDispatcher(jobs, Processor(), worker_id="worker").run_once())
    assert published == []
    assert fallback.calls == 0
    assert jobs.get_run("run").status is JobStatus.PROCESSING
    assert not arbiter.try_acquire("analysis", "next")
