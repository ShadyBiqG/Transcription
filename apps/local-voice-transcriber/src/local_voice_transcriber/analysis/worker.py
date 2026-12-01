"""One asynchronous dispatcher; every SQLite/HTTP/process operation runs off-loop."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
import time
from functools import partial
from uuid import uuid4

from .chunking import (
    assert_material_coverage,
    fits,
    messages_for,
    plan_chunks,
    referenced_segments,
)
from .kimi import KimiConnectionStore
from .local_api import LocalAnalysisClient
from .models import (
    AnalysisConflictError,
    AnalysisInterrupted,
    AnalysisOutputLimitError,
    AnalysisSettings,
    AnalysisTransientError,
    AnalysisUnavailableError,
    AnalysisValidationError,
    canonical_json,
    digest,
)
from .publisher import AnalysisPublisher
from .repository import AnalysisRepository
from .runtime import ManagedLlamaRuntime
from .validation import validate_result

_LOGGER = logging.getLogger(__name__)


class AnalysisWorker:
    def __init__(
        self,
        repository: AnalysisRepository,
        settings: AnalysisSettings,
        arbiter,
        *,
        runtime_factory=ManagedLlamaRuntime,
        client_factory=LocalAnalysisClient,
        kimi: KimiConnectionStore | None = None,
    ) -> None:
        self.repository = repository
        self.settings = settings
        self.arbiter = arbiter
        self.runtime_factory = runtime_factory
        self.client_factory = client_factory
        self.kimi = kimi
        self.publisher = AnalysisPublisher(
            settings.artifact_root or repository.database_path.parent / "analysis"
        )
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._cancel = threading.Event()
        self._state = "stopped"
        self._last_heartbeat = 0.0
        self._cleanup_blocked = False

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def state(self) -> str:
        return self._state if self.running else "stopped"

    def start(self) -> None:
        if self.running or not self.settings.enabled:
            return
        self._stop = asyncio.Event()
        name = "next-kimi-analysis" if self.kimi is not None else "next-local-analysis"
        self._task = asyncio.create_task(self._loop(), name=name)
        self._task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.error("Analysis task stopped (%s)", type(task.exception()).__name__)

    async def stop(self) -> None:
        self._stop.set()
        self._cancel.set()
        if self._task is not None:
            # _call has a bounded wall timeout and always stops the owned child before release.
            try:
                await self._task
            except (Exception, asyncio.CancelledError):
                self._state = "degraded"
            self._task = None
        self._state = "stopped"

    async def _loop(self) -> None:
        self._state = "running"
        try:
            while not self._stop.is_set():
                try:
                    processed = await self.run_once()
                    if not self._cleanup_blocked:
                        self._state = "running"
                except Exception as error:
                    self._state = "degraded"
                    _LOGGER.error("Analysis dispatcher failure (%s)", type(error).__name__)
                    processed = False
                if not processed:
                    try:
                        await asyncio.wait_for(
                            self._stop.wait(), timeout=self.settings.poll_seconds
                        )
                    except TimeoutError:
                        pass
        finally:
            self._state = "stopped"

    async def _interrupted(self, run: dict, execution: str) -> bool:
        if self._stop.is_set() or self._cancel.is_set():
            return True
        return await asyncio.to_thread(
            self.repository.interrupted, run["id"], execution
        ) or (
            self.arbiter is not None
            and await asyncio.to_thread(self.arbiter.preemption_requested, execution)
        )

    async def _heartbeat(self, run: dict, execution: str) -> None:
        if time.monotonic() - self._last_heartbeat < self.settings.heartbeat_seconds:
            return
        self._last_heartbeat = time.monotonic()
        renewed = await asyncio.to_thread(
            self.repository.heartbeat, run["id"], execution, self.settings.lease_seconds
        )
        held = self.arbiter is None or await asyncio.to_thread(
            self.arbiter.heartbeat, execution, lease_seconds=self.settings.lease_seconds
        )
        if not renewed or not held:
            self._cancel.set()
            raise AnalysisInterrupted("Потеряно резервирование ресурсов")

    async def _call(self, operation, run: dict, execution: str, runtime, *, timeout=None):
        asynchronous = inspect.iscoroutinefunction(operation)
        if asynchronous and await self._interrupted(run, execution):
            raise AnalysisInterrupted("Анализ прерван до отправки запроса")
        task = asyncio.create_task(operation() if asynchronous else asyncio.to_thread(operation))
        deadline = time.monotonic() + (timeout or self.settings.request_timeout_seconds)
        try:
            while not task.done():
                await self._heartbeat(run, execution)
                if await self._interrupted(run, execution):
                    self._cancel.set()
                    raise AnalysisInterrupted("Анализ отменён или уступает ресурсы ASR")
                if time.monotonic() >= deadline:
                    self._cancel.set()
                    raise AnalysisTransientError("Истёк полный срок запроса анализа")
                await asyncio.wait({task}, timeout=0.1)
            return task.result()
        except BaseException:
            if task.done() and not self._cancel.is_set():
                # A completed HTTP validation/transient error is not cooperative cancellation.
                # Keep the admitted runtime alive for the one bounded JSON regeneration.
                raise
            self._cancel.set()
            if asynchronous:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            if runtime is not None:
                await asyncio.to_thread(runtime.stop)
            # Killing the owned server aborts its HTTP request; drain the client thread.
            try:
                await asyncio.wait_for(
                    asyncio.shield(task), timeout=self.settings.shutdown_timeout_seconds * 2 + 2
                )
            except (Exception, asyncio.CancelledError):
                if not task.done():
                    task.add_done_callback(
                        lambda completed: (
                            completed.exception() if not completed.cancelled() else None
                        )
                    )
            raise

    async def _document(self, messages, snapshot, run, execution, runtime, client, key):
        input_hash = digest(messages)
        cached = await asyncio.to_thread(
            self.repository.checkpoint, run["id"], key, run["profile_hash"], input_hash
        )
        if cached is not None:
            validate_result(cached["document"], snapshot)
            return cached["document"]
        request_messages = messages
        for attempt in range(2):
            response = None
            try:
                if inspect.iscoroutinefunction(getattr(client, "complete", None)):
                    operation = partial(
                        client.complete, request_messages, max_tokens=self.settings.output_tokens,
                    )
                else:
                    def operation(current=request_messages):
                        return client.complete(current, max_tokens=self.settings.output_tokens)

                response = await self._call(operation, run, execution, runtime)
                document = validate_result(response["document"], snapshot)
                await asyncio.to_thread(
                    self.repository.save_checkpoint, run["id"], execution, key, input_hash, response
                )
                return document
            except AnalysisOutputLimitError:
                # An identical deterministic request cannot repair a truncated response.
                raise
            except AnalysisValidationError as error:
                reason = "structure"
                if "Цитата" in str(error) or "свидетельства" in str(error):
                    reason = "evidence"
                elif "говорящего" in str(error) or "подтверждён" in str(error):
                    reason = "attribution"
                _LOGGER.warning(
                    "Analysis validation rejected (run=%s, block=%s, attempt=%s, category=%s)",
                    run["id"], key, attempt + 1, reason,
                )
                if isinstance(response, dict) and "document" in response:
                    # Private, fenced diagnostic checkpoint: never a valid map/reduce cache
                    # or a publication. Retain rejected text only in the existing owner DB.
                    try:
                        await asyncio.to_thread(
                            self.repository.save_checkpoint,
                            run["id"],
                            execution,
                            f"rejected-{key}-{attempt + 1}",
                            digest(request_messages),
                            {
                                "rejected": True,
                                "validation_category": reason,
                                "response": response,
                            },
                        )
                    except Exception as diagnostic_error:
                        _LOGGER.warning(
                            "Analysis diagnostic checkpoint unavailable "
                            "(run=%s, block=%s, error=%s)",
                            run["id"], key, type(diagnostic_error).__name__,
                        )
                if attempt:
                    raise
                # A second deterministic request needs corrective input, not an identical retry.
                # Only fixed validator guidance is sent back; never echo untrusted model output.
                guidance = (
                    "Исправь структуру JSON строго по схеме; "
                    "не добавляй неподтверждённые факты."
                )
                if "Цитата" in str(error) or "свидетельства" in str(error):
                    guidance = (
                        "quote копируй дословно из text той же source_segment_id; "
                        "неподтверждённое убери."
                    )
                elif "говорящего" in str(error) or "подтверждён" in str(error):
                    guidance = (
                        "Ответственный и срок должны дословно подтверждаться evidence; "
                        "если явного подтверждения нет, используй null."
                    )
                payload = json.loads(messages[-1]["content"].removesuffix("\n/no_think"))
                payload["validation_feedback"] = guidance
                request_messages = [dict(message) for message in messages]
                request_messages[-1]["content"] = canonical_json(payload) + "\n/no_think"
                if not await self._call(
                    lambda current=request_messages: fits(client, current, self.settings),
                    run,
                    execution,
                    runtime,
                ):
                    raise error
        raise AnalysisValidationError("Некорректный результат модели")

    async def _process(self, run, execution, runtime, client) -> tuple[dict, dict]:
        snapshot = json.loads(run["snapshot_json"])
        current_profile_hash = await asyncio.to_thread(lambda: self.settings.profile_hash)
        if digest(snapshot) != run["snapshot_hash"] or current_profile_hash != run["profile_hash"]:
            raise AnalysisUnavailableError("Закреплённый профиль или снимок изменён")
        plan_key = digest({"snapshot": run["snapshot_hash"], "profile": run["profile_hash"]})
        plan = await asyncio.to_thread(
            self.repository.checkpoint, run["id"], "plan", run["profile_hash"], plan_key
        )
        if plan is None:
            chunks = await self._call(
                lambda: plan_chunks(snapshot, self.settings, client, self._cancel.is_set),
                run,
                execution,
                runtime,
            )
            plan = {"chunks": chunks}
            await asyncio.to_thread(
                self.repository.save_checkpoint, run["id"], execution, "plan", plan_key, plan
            )
        chunks = plan["chunks"]
        if not chunks:
            raise AnalysisValidationError("Нет покрытых блоков транскрипции")
        await asyncio.to_thread(
            self.repository.progress, run["id"], execution, "map", total=len(chunks), completed=0
        )
        documents = []
        for index, chunk in enumerate(chunks):
            if await self._interrupted(run, execution):
                raise AnalysisInterrupted("Анализ прерван между блоками")
            local_snapshot = {**snapshot, "segments": chunk["segments"]}
            document = await self._document(
                messages_for(snapshot, chunk["segments"], self.settings),
                local_snapshot,
                run,
                execution,
                runtime,
                client,
                f"map-{index}",
            )
            documents.append(document)
            await asyncio.to_thread(
                self.repository.progress, run["id"], execution, "map", completed=index + 1
            )
        await asyncio.to_thread(self.repository.progress, run["id"], execution, "reconcile")
        originals, candidates = documents, documents
        for level in range(8):
            if len(candidates) == 1:
                break
            batches, current = [], []
            for document in candidates:
                proposed = current + [document]
                segments = referenced_segments(snapshot, proposed)
                messages = messages_for(snapshot, segments, self.settings, candidates=proposed)
                if not await self._call(
                    lambda messages=messages: fits(client, messages, self.settings),
                    run,
                    execution,
                    runtime,
                ):
                    if not current:
                        raise AnalysisUnavailableError("Факты не помещаются в reduce budget")
                    batches.append(current)
                    current = [document]
                else:
                    current = proposed
            if current:
                batches.append(current)
            if len(batches) >= len(candidates):
                raise AnalysisUnavailableError("Нельзя уменьшить reduce без потери фактов")
            reduced = []
            for batch_index, batch in enumerate(batches):
                messages = messages_for(
                    snapshot, referenced_segments(snapshot, batch), self.settings, candidates=batch
                )
                if not await self._call(
                    lambda messages=messages: fits(client, messages, self.settings),
                    run,
                    execution,
                    runtime,
                ):
                    raise AnalysisUnavailableError("Факты не помещаются в reduce budget")
                combined = await self._document(
                    messages,
                    snapshot,
                    run,
                    execution,
                    runtime,
                    client,
                    f"reduce-{level}-{batch_index}",
                )
                assert_material_coverage(batch, combined)
                reduced.append(combined)
            candidates = reduced
        if len(candidates) != 1:
            raise AnalysisUnavailableError("Объединение не уложилось в число уровней")
        assert_material_coverage(originals, candidates[0])
        result = validate_result(candidates[0], snapshot, enrich=True)
        result["coverage"] = {
            "completed_chunks": len(chunks),
            "total_chunks": len(chunks),
            "source_segment_ids": [
                segment["source_segment_id"] for segment in snapshot["segments"]
            ],
        }
        result["model_id"] = self.settings.model_id
        result["profile_hash"] = run["profile_hash"]
        await asyncio.to_thread(self.repository.progress, run["id"], execution, "render")
        publication = await self._call(
            lambda: self.publisher.publish(run, snapshot, result), run, execution, runtime
        )
        return result, publication

    async def run_once(self) -> bool:
        if not self.settings.enabled or self._stop.is_set():
            return False
        await asyncio.to_thread(self.repository.recover_expired)
        execution = "analysis:" + uuid4().hex
        run = await asyncio.to_thread(
            self.repository.claim_next, execution, self.arbiter, self.settings.lease_seconds,
            provider="kimi" if self.kimi is not None else "local",
        )
        if run is None:
            return False
        runtime, publication, error, interrupted = None, None, None, False
        self._cancel = threading.Event()
        self._last_heartbeat = 0
        try:
            if self.kimi is not None:
                connection = await asyncio.to_thread(self.kimi.get)
                if connection is None or not await asyncio.to_thread(
                    self.kimi.authorizes, connection, run["owner_id"],
                ):
                    raise AnalysisUnavailableError("Профиль Kimi недоступен")
                settings = self.kimi.settings(connection)
                settings.validate()
                self.settings = settings
                client = self.kimi.client(settings, owner_id=run["owner_id"])
            else:
                self.settings.validate()
                runtime = self.runtime_factory(self.settings, self.arbiter, execution)
                await self._call(
                    lambda: runtime.start(self._cancel.is_set),
                    run,
                    execution,
                    runtime,
                    timeout=self.settings.startup_timeout_seconds + 2,
                )
                client = self.client_factory(
                    runtime.endpoint,
                    timeout_seconds=self.settings.request_timeout_seconds,
                    model_id=self.settings.model_id,
                )
                await self._call(
                    lambda: client.probe_schema(max_tokens=min(512, self.settings.output_tokens)),
                    run,
                    execution,
                    runtime,
                )
            _, publication = await self._process(run, execution, runtime, client)
        except AnalysisInterrupted as caught:
            error, interrupted = caught, True
        except BaseException as caught:
            error = caught
        finally:
            stopped = True
            if runtime is not None:
                try:
                    await asyncio.to_thread(runtime.stop)
                except BaseException:
                    stopped = False
                    error = AnalysisUnavailableError("Остановка runtime не подтверждена")
            released = (
                stopped and (self.arbiter is None
                             or await asyncio.to_thread(self.arbiter.release, execution))
            )
            if not released:
                error = AnalysisUnavailableError("Освобождение ресурсов не подтверждено")
                self._state = "degraded"
                self._cleanup_blocked = True
            status, delay = "completed", 0
            if interrupted and released:
                status = "waiting_resources"
            elif error is not None:
                status = "failed"
                if (
                    isinstance(error, AnalysisTransientError)
                    and run["attempt"] < run["max_attempts"]
                ):
                    status = "queued"
                    delay = self.settings.retry_backoff_seconds * (2 ** (run["attempt"] - 1))
            try:
                await asyncio.to_thread(
                    self.repository.finish,
                    run["id"],
                    execution,
                    status=status,
                    publication=publication if not error else None,
                    error_code=getattr(error, "code", "analysis_internal_error") if error else None,
                    retry_seconds=delay,
                )
            except AnalysisConflictError:
                pass  # Deleted job or a revoked execution cannot publish.
        return True
