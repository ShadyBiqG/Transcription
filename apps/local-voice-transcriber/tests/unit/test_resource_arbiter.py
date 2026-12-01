from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from local_voice_transcriber.cleaning.deletion import CleanDraftCandidate
from local_voice_transcriber.cleaning.local_llm import (
    FallbackTranscriptCleaner,
    ResourceAwareCleaner,
)
from local_voice_transcriber.jobs import JobRepository, JobStatus, OneWorkerDispatcher
from local_voice_transcriber.jobs.repository import InvalidRunState
from local_voice_transcriber.resources import (
    ResourceArbiter,
    ResourceBusyError,
    current_resource_owner,
    resource_lease_context,
)


@pytest.fixture
def arbiter(tmp_path: Path) -> ResourceArbiter:
    result = ResourceArbiter(tmp_path / "jobs.sqlite3")
    result.migrate()
    return result


def queue_job(arbiter: ResourceArbiter, suffix: str = "1") -> JobRepository:
    repository = JobRepository(arbiter.database_path, resource_arbiter=arbiter)
    repository.migrate()
    repository.create_job(
        job_id=f"job-{suffix}", owner_id="user", source_name="test.webm", source_path="test.webm"
    )
    repository.create_run(
        run_id=f"run-{suffix}", job_id=f"job-{suffix}", request_id="request", asr_pack_id="asr"
    )
    return repository


def expire_resource(arbiter: ResourceArbiter, *, dead_controller: bool = False) -> None:
    with sqlite3.connect(arbiter.database_path) as connection:
        connection.execute("UPDATE next_resource_lease SET expires_at=0")
        if dead_controller:
            connection.execute(
                "UPDATE next_resource_lease SET controller_pid=999999, controller_identity='old'"
            )


def test_cross_instance_exclusion_preemption_and_priority(arbiter: ResourceArbiter) -> None:
    second = ResourceArbiter(arbiter.database_path)
    assert arbiter.try_acquire("analysis", "analysis-1")
    repository = queue_job(second)
    assert repository.claim_next_run(worker_id="worker", lease_seconds=10) is None
    assert arbiter.preemption_requested("analysis-1")
    assert repository.get_run("run-1").attempt == 0
    assert arbiter.release("analysis-1")
    assert not second.try_acquire("analysis", "analysis-2")
    assert not second.try_acquire("cleaner", "standalone")
    assert repository.claim_next_run(worker_id="worker", lease_seconds=10) is not None
    assert not arbiter.try_acquire("analysis", "analysis-2")
    repository.mark_ready(run_id="run-1", worker_id="worker")
    assert arbiter.try_acquire("analysis", "analysis-2")


def test_atomic_claim_rollback_does_not_leave_resource_reservation(
    arbiter: ResourceArbiter,
) -> None:
    repository = queue_job(arbiter)
    with sqlite3.connect(arbiter.database_path) as connection:
        connection.execute("""
            CREATE TRIGGER fail_claim BEFORE UPDATE ON next_jobs
            WHEN NEW.status='processing' BEGIN SELECT RAISE(ABORT, 'injected failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError):
        repository.claim_next_run(worker_id="worker", lease_seconds=10)
    assert repository.get_run("run-1").status is JobStatus.QUEUED
    assert not arbiter.owns(repository.resource_owner_id("run-1", "worker"))


def test_empty_claim_does_not_reserve_resources(arbiter: ResourceArbiter) -> None:
    repository = JobRepository(arbiter.database_path, resource_arbiter=arbiter)
    repository.migrate()
    assert repository.claim_next_run(worker_id="worker", lease_seconds=10) is None
    assert arbiter.try_acquire("analysis", "analysis")


def test_concurrent_asr_claims_have_one_common_owner(arbiter: ResourceArbiter) -> None:
    first = queue_job(arbiter, "1")
    second = queue_job(ResourceArbiter(arbiter.database_path), "2")
    barrier = threading.Barrier(2)

    def claim(repository: JobRepository, worker: str):
        barrier.wait(timeout=3)
        return repository.claim_next_run(worker_id=worker, lease_seconds=10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda pair: claim(*pair), [(first, "one"), (second, "two")]))
    assert sum(result is not None for result in results) == 1
    assert (
        len(
            [
                run
                for run in (first.get_run("run-1"), second.get_run("run-2"))
                if run.status is JobStatus.PROCESSING
            ]
        )
        == 1
    )


def test_same_database_external_transaction_rolls_back_admission(arbiter: ResourceArbiter) -> None:
    with sqlite3.connect(arbiter.database_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        assert arbiter.try_acquire("analysis", "owner", connection=connection)
        connection.rollback()
    assert not arbiter.owns("owner")
    with sqlite3.connect(arbiter.database_path.with_name("other.sqlite3")) as connection:
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="same SQLite"):
            arbiter.try_acquire("analysis", "owner", connection=connection)


def test_expired_lease_keeps_live_controller_fail_closed(arbiter: ResourceArbiter) -> None:
    assert arbiter.try_acquire("analysis", "owner")
    expire_resource(arbiter)
    assert not arbiter.try_acquire("asr", "replacement")
    assert arbiter.recovery_blocked("owner")
    assert arbiter.release("owner")
    assert arbiter.try_acquire("asr", "replacement")


def test_runtime_identity_prevents_expired_reclaim_until_child_exits(
    arbiter: ResourceArbiter, monkeypatch: pytest.MonkeyPatch
) -> None:
    identities = {os.getpid(): "controller", 12345: "child-one"}
    monkeypatch.setattr(
        "local_voice_transcriber.resources._process_identity", lambda pid: identities.get(pid)
    )
    assert arbiter.try_acquire("analysis", "owner")
    arbiter.begin_runtime_launch("owner")
    assert arbiter.register_runtime("owner", 12345) == "child-one"
    expire_resource(arbiter, dead_controller=True)
    assert not arbiter.try_acquire("asr", "replacement")
    assert not arbiter.release("owner")
    assert not arbiter.unregister_runtime("owner", 12345)
    # PID reuse is not the original child and must not protect or be killed.
    identities[12345] = "different-process"
    assert arbiter.unregister_runtime("owner", 12345)
    assert arbiter.try_acquire("asr", "replacement")


def test_unobservable_child_is_not_assumed_dead(
    arbiter: ResourceArbiter, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert arbiter.try_acquire("analysis", "owner")
    arbiter.register_runtime("owner", os.getpid())

    def inaccessible(_pid: int):
        raise PermissionError("Access denied")

    monkeypatch.setattr("local_voice_transcriber.resources._process_identity", inaccessible)
    expire_resource(arbiter, dead_controller=True)
    assert not arbiter.release("owner")
    assert not arbiter.try_acquire("asr", "replacement")


def test_launch_crash_window_stays_blocked_without_pid_killing(
    arbiter: ResourceArbiter, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert arbiter.try_acquire("analysis", "owner")
    arbiter.begin_runtime_launch("owner")
    expire_resource(arbiter, dead_controller=True)
    monkeypatch.setattr("local_voice_transcriber.resources._process_identity", lambda _pid: None)
    assert not arbiter.try_acquire("asr", "replacement")
    assert not arbiter.release("owner")


@pytest.mark.parametrize("observation", ["alive", "unknown", "dead", "reused"])
def test_orphan_runtime_without_lease_is_fail_closed_until_identity_is_stale(
    arbiter: ResourceArbiter, monkeypatch: pytest.MonkeyPatch, observation: str
) -> None:
    with sqlite3.connect(arbiter.database_path) as connection:
        connection.execute(
            "INSERT INTO next_resource_runtimes(owner_id,pid,creation_identity) VALUES(?,?,?)",
            ("previous-analysis", 12345, "original-child"),
        )

    def identity(pid: int):
        if pid == os.getpid():
            return "current-controller"
        if observation == "unknown":
            raise PermissionError("Cannot inspect orphan PID")
        return {"alive": "original-child", "dead": None, "reused": "unrelated-new-pid"}[
            observation
        ]

    monkeypatch.setattr("local_voice_transcriber.resources._process_identity", identity)
    second = ResourceArbiter(arbiter.database_path)
    admitted = second.try_acquire("asr", "new-asr")
    assert admitted is (observation in {"dead", "reused"})
    with sqlite3.connect(arbiter.database_path) as connection:
        rows = connection.execute("SELECT * FROM next_resource_runtimes").fetchall()
    if admitted:
        assert rows == []
        assert second.owns("new-asr")
    else:
        assert len(rows) == 1
        assert not second.owns("new-asr")


@pytest.mark.parametrize("terminal", ["mark_ready", "mark_failed", "mark_cancelled"])
def test_terminal_paths_release_resource_atomically(
    arbiter: ResourceArbiter, terminal: str
) -> None:
    repository = queue_job(arbiter)
    assert repository.claim_next_run(worker_id="worker", lease_seconds=5)
    kwargs = {"run_id": "run-1", "worker_id": "worker"}
    if terminal == "mark_failed":
        kwargs["error_code"] = "test_error"
    getattr(repository, terminal)(**kwargs)
    assert not arbiter.owns(repository.resource_owner_id("run-1", "worker"))
    assert arbiter.try_acquire("analysis", "analysis")


def test_finish_with_live_runtime_rolls_back_terminal_status(arbiter: ResourceArbiter) -> None:
    repository = queue_job(arbiter)
    assert repository.claim_next_run(worker_id="worker", lease_seconds=5)
    arbiter.register_runtime(repository.resource_owner_id("run-1", "worker"), os.getpid())
    with pytest.raises(InvalidRunState):
        repository.mark_cancelled(run_id="run-1", worker_id="worker")
    assert repository.get_run("run-1").status is JobStatus.PROCESSING


def test_stale_asr_recovery_never_requeues_live_child(
    arbiter: ResourceArbiter, monkeypatch: pytest.MonkeyPatch
) -> None:
    identities = {os.getpid(): "controller", 12345: "child"}
    monkeypatch.setattr(
        "local_voice_transcriber.resources._process_identity", lambda pid: identities.get(pid)
    )
    repository = queue_job(arbiter)
    assert repository.claim_next_run(worker_id="worker", lease_seconds=1)
    owner = repository.resource_owner_id("run-1", "worker")
    arbiter.register_runtime(owner, 12345)
    expire_resource(arbiter, dead_controller=True)
    future = datetime.now(UTC) + timedelta(seconds=60)
    assert repository.mark_expired_as_stalled(now=future) == []
    assert repository.get_run("run-1").status is JobStatus.PROCESSING
    identities.pop(12345)
    assert repository.mark_expired_as_stalled(now=future) == ["run-1"]
    assert repository.requeue_stalled() == (["run-1"], [])
    assert repository.claim_next_run(worker_id="new", lease_seconds=5)


class CountingCleaner:
    def __init__(self, *, raises: bool = False) -> None:
        self.calls = 0
        self.raises = raises
        self.owner = None

    def clean(self, _segments):
        self.calls += 1
        self.owner = current_resource_owner()
        if self.raises:
            raise RuntimeError("fake inference failed")
        return CleanDraftCandidate(segment_texts={})


def test_cleaner_busy_does_not_call_inference_or_fallback(arbiter: ResourceArbiter) -> None:
    assert arbiter.try_acquire("analysis", "busy")
    primary, fallback = CountingCleaner(), CountingCleaner()
    cleaner = ResourceAwareCleaner(
        FallbackTranscriptCleaner(fallback, primary), arbiter, wait_timeout_seconds=0
    )
    with pytest.raises(ResourceBusyError):
        cleaner.clean([])
    assert primary.calls == fallback.calls == 0


def test_cleaner_inference_error_still_uses_fallback_and_releases(arbiter: ResourceArbiter) -> None:
    primary, fallback = CountingCleaner(raises=True), CountingCleaner()
    cleaner = ResourceAwareCleaner(FallbackTranscriptCleaner(fallback, primary), arbiter)
    assert cleaner.clean([]).segment_texts == {}
    assert primary.calls == fallback.calls == 1
    assert primary.owner.startswith("cleaner:")
    assert current_resource_owner() is None
    assert arbiter.try_acquire("analysis", "after-cleaner")


def test_cleaner_waits_before_starting_inference_timeout(arbiter: ResourceArbiter) -> None:
    assert arbiter.try_acquire("analysis", "busy")
    primary = CountingCleaner()
    cleaner = ResourceAwareCleaner(primary, arbiter, wait_timeout_seconds=2, poll_seconds=0.01)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(cleaner.clean, [])
        time.sleep(0.05)
        assert primary.calls == 0
        assert arbiter.release("busy")
        assert result.result(timeout=2).segment_texts == {}
    assert primary.calls == 1


def test_dispatcher_context_reuses_asr_lease_in_cleaner_thread(arbiter: ResourceArbiter) -> None:
    repository = queue_job(arbiter)
    primary = CountingCleaner()
    cleaner = ResourceAwareCleaner(primary, arbiter, wait_timeout_seconds=0)

    class Processor:
        async def process(self, _job, _run, _cancel):
            await asyncio.to_thread(cleaner.clean, [])

    dispatcher = OneWorkerDispatcher(repository, Processor(), worker_id="worker")
    assert asyncio.run(dispatcher.run_once())
    assert primary.owner == repository.resource_owner_id("run-1", "worker")
    assert repository.get_run("run-1").status is JobStatus.READY
    assert arbiter.try_acquire("analysis", "after")


def test_inherited_cleaner_rejects_missing_admission(arbiter: ResourceArbiter) -> None:
    primary = CountingCleaner()
    with resource_lease_context("lost-asr"):
        with pytest.raises(ResourceBusyError):
            ResourceAwareCleaner(primary, arbiter).clean([])
    assert primary.calls == 0


@pytest.mark.parametrize("mode", ["cancel", "error"])
def test_dispatcher_terminal_cleanup_releases_admission(
    arbiter: ResourceArbiter, mode: str
) -> None:
    repository = queue_job(arbiter)

    class Processor:
        async def process(self, _job, run, _cancel):
            if mode == "cancel":
                repository.request_cancel(run.id)
            else:
                raise RuntimeError("fake processing failure")

    assert asyncio.run(OneWorkerDispatcher(repository, Processor(), worker_id="worker").run_once())
    expected = JobStatus.CANCELLED if mode == "cancel" else JobStatus.FAILED
    assert repository.get_run("run-1").status is expected
    assert arbiter.try_acquire("analysis", "after")


def test_resource_heartbeat_is_updated_with_asr_heartbeat(arbiter: ResourceArbiter) -> None:
    repository = queue_job(arbiter)
    assert repository.claim_next_run(worker_id="worker", lease_seconds=1)
    expire_resource(arbiter)
    assert repository.heartbeat(run_id="run-1", worker_id="worker", lease_seconds=30)
    with sqlite3.connect(arbiter.database_path) as connection:
        assert connection.execute("SELECT expires_at FROM next_resource_lease").fetchone()[0] > (
            time.time() + 20
        )
    assert not repository.heartbeat(run_id="run-1", worker_id="other", lease_seconds=30)


def test_local_cleaner_rejects_external_or_credentialed_urls() -> None:
    from local_voice_transcriber.cleaning.local_llm import LocalLlamaCppDeletionCleaner

    for endpoint in (
        "https://127.0.0.1",
        "http://example.com",
        "http://user@127.0.0.1",
        "http://127.0.0.1?key=secret",
        "http://127.0.0.1#fragment",
        "http://127.0.0.1\n@evil.example",
        "http://[::1%scope]",
    ):
        with pytest.raises(ValueError):
            LocalLlamaCppDeletionCleaner(endpoint)
    assert LocalLlamaCppDeletionCleaner("http://localhost:18080")._endpoint == (
        "http://127.0.0.1:18080/v1/chat/completions"
    )
    assert LocalLlamaCppDeletionCleaner("http://[::1]:18080")._endpoint == (
        "http://[::1]:18080/v1/chat/completions"
    )


def test_local_cleaner_disables_proxy_discovery_and_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.request
    from urllib.error import URLError

    from local_voice_transcriber.cleaning.local_llm import (
        LocalLlamaCppDeletionCleaner,
        _NoRedirect,
    )

    def unexpected_proxy_lookup():
        raise AssertionError("Environment/system proxy discovery was invoked")

    monkeypatch.setattr(urllib.request, "getproxies", unexpected_proxy_lookup)
    monkeypatch.setenv("HTTP_PROXY", "http://external.invalid:1234")
    LocalLlamaCppDeletionCleaner("http://127.0.0.1:18080")
    with pytest.raises(URLError, match="redirects are disabled"):
        _NoRedirect().redirect_request(None, None, 302, "", {}, "http://external.invalid")


def test_local_cleaner_request_timeout_starts_inside_admission(
    arbiter: ResourceArbiter,
) -> None:
    from local_voice_transcriber.cleaning.local_llm import LocalLlamaCppDeletionCleaner

    primary = LocalLlamaCppDeletionCleaner("http://127.0.0.1:18080", timeout_seconds=0.25)

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _size):
            return b'{"choices":[{"message":{"content":"{\\"segment_texts\\":{}}"}}]}'

    class FakeOpener:
        def open(self, request, *, timeout):
            assert timeout == 0.25
            assert request.full_url == "http://127.0.0.1:18080/v1/chat/completions"
            assert arbiter.owns(current_resource_owner())
            return FakeResponse()

    primary._opener = FakeOpener()
    assert ResourceAwareCleaner(primary, arbiter).clean([]).segment_texts == {}


@pytest.mark.parametrize("failure", ["false", "sqlite_error"])
def test_lost_heartbeat_keeps_admission_until_safe_pipeline_boundary(
    arbiter: ResourceArbiter, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    repository = queue_job(arbiter)
    competitor = queue_job(ResourceArbiter(arbiter.database_path), "2")

    def failed_heartbeat(**_kwargs):
        if failure == "sqlite_error":
            raise sqlite3.OperationalError("injected unavailable SQLite")
        return False

    monkeypatch.setattr(repository, "heartbeat", failed_heartbeat)

    async def scenario():
        entered = asyncio.Event()
        boundary = asyncio.Event()
        lost_seen = asyncio.Event()

        class Processor:
            async def process(self, _job, _run, cancelled):
                entered.set()
                # Simulates a running inference: it must not lose protection
                # just because the heartbeat task failed or TTL expired.
                while not cancelled():
                    await asyncio.sleep(0.01)
                lost_seen.set()
                await boundary.wait()

        dispatcher = OneWorkerDispatcher(
            repository, Processor(), worker_id="worker", lease_seconds=1
        )
        processing = asyncio.create_task(dispatcher.run_once())
        await asyncio.wait_for(entered.wait(), timeout=2)
        await asyncio.wait_for(lost_seen.wait(), timeout=2)
        expire_resource(arbiter)
        assert (
            repository.mark_expired_as_stalled(now=datetime.now(UTC) + timedelta(seconds=60)) == []
        )
        assert competitor.claim_next_run(worker_id="other", lease_seconds=1) is None
        assert not arbiter.try_acquire("analysis", "analysis")
        assert repository.get_run("run-1").status is JobStatus.PROCESSING
        boundary.set()
        assert await asyncio.wait_for(processing, timeout=2)
        assert repository.get_run("run-1").status is JobStatus.FAILED
        assert repository.get_run("run-1").error_code == "resource_heartbeat_lost"
        assert competitor.claim_next_run(worker_id="other", lease_seconds=1) is not None

    asyncio.run(scenario())
