"""Owner-scoped durable analysis runs and fenced immutable checkpoints."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .models import AnalysisConflictError, canonical_json, digest


def now() -> str:
    return datetime.now(UTC).isoformat()


PUBLIC_FIELDS = (
    "id",
    "status",
    "stage",
    "revision_id",
    "revision_number",
    "profile_id",
    "created_at",
    "started_at",
    "completed_at",
    "completed_chunks",
    "total_chunks",
    "error_code",
    "attempt",
    "cancel_requested",
)


class AnalysisRepository:
    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def migrate(self) -> None:
        with self.connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS next_analysis_runs (
                    id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    job_id TEXT NOT NULL REFERENCES next_jobs(id) ON DELETE CASCADE,
                    job_run_id TEXT NOT NULL REFERENCES next_job_runs(id) ON DELETE CASCADE,
                    revision_id TEXT NOT NULL
                        REFERENCES next_transcript_revisions(id) ON DELETE CASCADE,
                    revision_number INTEGER NOT NULL,
                    profile_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    snapshot_hash TEXT NOT NULL,
                    profile_json TEXT NOT NULL,
                    profile_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('queued','running','waiting_resources','completed','failed','cancelled')),
                    stage TEXT,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    completed_chunks INTEGER NOT NULL DEFAULT 0,
                    total_chunks INTEGER NOT NULL DEFAULT 0,
                    lease_owner TEXT,
                    lease_expires_at TEXT,
                    retry_after TEXT,
                    error_code TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    UNIQUE(owner_id,job_id,idempotency_key)
                );
                CREATE INDEX IF NOT EXISTS next_analysis_pending_idx
                    ON next_analysis_runs(status,retry_after,created_at);
                CREATE TABLE IF NOT EXISTS next_analysis_chunks (
                    run_id TEXT NOT NULL REFERENCES next_analysis_runs(id) ON DELETE CASCADE,
                    checkpoint_key TEXT NOT NULL,
                    profile_hash TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(run_id,checkpoint_key)
                );
                CREATE TABLE IF NOT EXISTS next_analysis_artifacts (
                    run_id TEXT PRIMARY KEY REFERENCES next_analysis_runs(id) ON DELETE CASCADE,
                    manifest_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
            """)

    @staticmethod
    def public(row: dict) -> dict:
        return {**{key: row.get(key) for key in PUBLIC_FIELDS}, "review_status": "unreviewed"}

    @staticmethod
    def _owned_job(connection, owner_id: str, job_id: str) -> None:
        if not connection.execute(
            "SELECT id FROM next_jobs WHERE id=? AND owner_id=?", (job_id, owner_id)
        ).fetchone():
            raise KeyError("Задание не найдено")

    def create(
        self,
        *,
        owner_id: str,
        job_id: str,
        snapshot: dict,
        profile: dict,
        idempotency_key: str,
        max_attempts: int,
    ) -> dict:
        request_hash = digest({"revision_id": snapshot["revision_id"], "profile": profile})
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._owned_job(connection, owner_id, job_id)
            existing = connection.execute(
                "SELECT * FROM next_analysis_runs WHERE owner_id=? AND job_id=? "
                "AND idempotency_key=?",
                (owner_id, job_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise AnalysisConflictError("Ключ уже использован с другими параметрами")
                return dict(existing)
            # Serialize the check and insert across tabs/processes. A different key,
            # profile or revision must not enqueue another run for the same meeting.
            if connection.execute(
                "SELECT id FROM next_analysis_runs WHERE owner_id=? AND job_id=? "
                "AND status IN ('queued','running','waiting_resources') LIMIT 1",
                (owner_id, job_id),
            ).fetchone():
                raise AnalysisConflictError(
                    "Анализ этой встречи уже в очереди или выполняется. "
                    "Дождитесь завершения или отмените текущий анализ."
                )
            source = connection.execute(
                "SELECT r.id FROM next_transcript_revisions r "
                "JOIN next_job_runs jr ON jr.id=r.job_run_id "
                "WHERE r.id=? AND r.job_id=? AND r.owner_id=? AND jr.job_id=? "
                "AND jr.status='ready'",
                (snapshot["revision_id"], job_id, owner_id, job_id),
            ).fetchone()
            if source is None:
                raise AnalysisConflictError("Нужна готовая сохранённая ревизия транскрипции")
            run_id = str(uuid4())
            connection.execute(
                "INSERT INTO next_analysis_runs(id,owner_id,job_id,job_run_id,revision_id,"
                "revision_number,profile_id,idempotency_key,request_hash,snapshot_json,"
                "snapshot_hash,profile_json,profile_hash,status,max_attempts,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?)",
                (
                    run_id,
                    owner_id,
                    job_id,
                    snapshot["job_run_id"],
                    snapshot["revision_id"],
                    snapshot["revision_number"],
                    profile["profile_id"],
                    idempotency_key,
                    request_hash,
                    canonical_json(snapshot),
                    digest(snapshot),
                    canonical_json(profile),
                    digest(profile),
                    max_attempts,
                    now(),
                ),
            )
            return dict(
                connection.execute(
                    "SELECT * FROM next_analysis_runs WHERE id=?", (run_id,)
                ).fetchone()
            )

    def get(self, *, owner_id: str, job_id: str, analysis_id: str) -> dict:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM next_analysis_runs WHERE id=? AND owner_id=? AND job_id=?",
                (analysis_id, owner_id, job_id),
            ).fetchone()
            if row is None:
                raise KeyError("Анализ не найден")
            return dict(row)

    def list(self, *, owner_id: str, job_id: str) -> list[dict]:
        with self.connection() as connection:
            self._owned_job(connection, owner_id, job_id)
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM next_analysis_runs WHERE owner_id=? AND job_id=? "
                    "ORDER BY created_at DESC",
                    (owner_id, job_id),
                )
            ]

    def has_history(self, owner_id: str) -> bool:
        with self.connection() as connection:
            return connection.execute(
                "SELECT 1 FROM next_analysis_runs WHERE owner_id=? LIMIT 1", (owner_id,),
            ).fetchone() is not None

    def cancel(self, *, owner_id: str, job_id: str, analysis_id: str) -> dict:
        self.get(owner_id=owner_id, job_id=job_id, analysis_id=analysis_id)
        with self.connection() as connection:
            connection.execute(
                "UPDATE next_analysis_runs SET cancel_requested=1, "
                "status=CASE WHEN status IN ('queued','waiting_resources') THEN 'cancelled' "
                "ELSE status END, completed_at=CASE WHEN status IN ('queued','waiting_resources') "
                "THEN ? ELSE completed_at END WHERE id=? AND owner_id=? AND job_id=? "
                "AND status NOT IN ('completed','failed','cancelled')",
                (now(), analysis_id, owner_id, job_id),
            )
        return self.get(owner_id=owner_id, job_id=job_id, analysis_id=analysis_id)

    def claim_next(
        self, execution_id: str, arbiter, lease_seconds: int, *, provider: str | None = None,
    ) -> dict | None:
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if provider == "kimi" and connection.execute(
                "SELECT 1 FROM next_analysis_runs WHERE status='running' "
                "AND json_extract(profile_json,'$.provider')='kimi' LIMIT 1"
            ).fetchone():
                return None
            row = connection.execute(
                "SELECT * FROM next_analysis_runs WHERE status IN ('queued','waiting_resources') "
                "AND cancel_requested=0 AND (retry_after IS NULL OR retry_after<=?) "
                "AND (? IS NULL OR COALESCE(json_extract(profile_json,'$.provider'),'local')=?) "
                "ORDER BY created_at LIMIT 1",
                (now(), provider, provider),
            ).fetchone()
            if row is None:
                return None
            if arbiter is not None and not arbiter.try_acquire(
                "analysis", execution_id, lease_seconds=lease_seconds, connection=connection
            ):
                connection.execute(
                    "UPDATE next_analysis_runs SET status='waiting_resources' WHERE id=?",
                    (row["id"],),
                )
                return None
            connection.execute(
                "UPDATE next_analysis_runs SET status='running',stage='preparing',"
                "attempt=attempt+1,lease_owner=?,lease_expires_at=?,"
                "started_at=COALESCE(started_at,?),error_code=NULL "
                "WHERE id=?",
                (
                    execution_id,
                    (datetime.now(UTC) + timedelta(seconds=lease_seconds)).isoformat(),
                    now(),
                    row["id"],
                ),
            )
            return dict(
                connection.execute(
                    "SELECT * FROM next_analysis_runs WHERE id=?", (row["id"],)
                ).fetchone()
            )

    def heartbeat(self, run_id: str, execution_id: str, lease_seconds: int) -> bool:
        with self.connection() as connection:
            return (
                connection.execute(
                    "UPDATE next_analysis_runs SET lease_expires_at=? WHERE id=? "
                    "AND lease_owner=? AND status='running'",
                    (
                        (datetime.now(UTC) + timedelta(seconds=lease_seconds)).isoformat(),
                        run_id,
                        execution_id,
                    ),
                ).rowcount
                == 1
            )

    def interrupted(self, run_id: str, execution_id: str) -> bool:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT status,cancel_requested,lease_owner FROM next_analysis_runs WHERE id=?",
                (run_id,),
            ).fetchone()
            return (
                row is None
                or row["status"] != "running"
                or bool(row["cancel_requested"])
                or row["lease_owner"] != execution_id
            )

    @staticmethod
    def _fence(connection, run_id: str, execution_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM next_analysis_runs WHERE id=? AND lease_owner=? "
            "AND status='running' AND cancel_requested=0",
            (run_id, execution_id),
        ).fetchone()
        if row is None:
            raise AnalysisConflictError("Запуск анализа больше не принадлежит worker")
        return row

    def progress(
        self,
        run_id: str,
        execution_id: str,
        stage: str,
        *,
        total: int | None = None,
        completed: int | None = None,
    ) -> None:
        if stage not in {"preparing", "map", "reconcile", "render"}:
            raise ValueError("Неизвестный этап анализа")
        with self.connection() as connection:
            self._fence(connection, run_id, execution_id)
            connection.execute(
                "UPDATE next_analysis_runs SET stage=?,total_chunks=COALESCE(?,total_chunks),"
                "completed_chunks=COALESCE(?,completed_chunks) WHERE id=? AND lease_owner=?",
                (stage, total, completed, run_id, execution_id),
            )

    def checkpoint(self, run_id: str, key: str, profile_hash: str, input_hash: str) -> dict | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT result_json FROM next_analysis_chunks WHERE run_id=? AND checkpoint_key=? "
                "AND profile_hash=? AND input_hash=?",
                (run_id, key, profile_hash, input_hash),
            ).fetchone()
            return json.loads(row[0]) if row else None

    def save_checkpoint(
        self, run_id: str, execution_id: str, key: str, input_hash: str, result: dict
    ) -> None:
        with self.connection() as connection:
            row = self._fence(connection, run_id, execution_id)
            connection.execute(
                "INSERT INTO next_analysis_chunks VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(run_id,checkpoint_key) DO NOTHING",
                (run_id, key, row["profile_hash"], input_hash, canonical_json(result), now()),
            )
            existing = connection.execute(
                "SELECT input_hash,profile_hash FROM next_analysis_chunks "
                "WHERE run_id=? AND checkpoint_key=?",
                (run_id, key),
            ).fetchone()
            if tuple(existing) != (input_hash, row["profile_hash"]):
                raise AnalysisConflictError("Checkpoint не соответствует входу и профилю")

    def finish(
        self,
        run_id: str,
        execution_id: str,
        *,
        status: str,
        error_code: str | None = None,
        retry_seconds: float = 0,
        publication: dict | None = None,
    ) -> None:
        if status not in {"completed", "failed", "cancelled", "queued", "waiting_resources"}:
            raise ValueError("Некорректное состояние анализа")
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM next_analysis_runs WHERE id=? "
                "AND lease_owner=? AND status='running'",
                (run_id, execution_id),
            ).fetchone()
            if row is None:
                raise AnalysisConflictError("Устаревший worker анализа")
            if row["cancel_requested"]:
                status, publication = "cancelled", None
            if status == "completed":
                if publication is None or row["completed_chunks"] != row["total_chunks"]:
                    raise AnalysisConflictError("Неполный результат нельзя публиковать")
                connection.execute(
                    "INSERT INTO next_analysis_artifacts VALUES(?,?,?)",
                    (run_id, canonical_json(publication), now()),
                )
            connection.execute(
                "UPDATE next_analysis_runs SET status=?,stage=NULL,error_code=?,lease_owner=NULL,"
                "lease_expires_at=NULL,retry_after=?,completed_at=?,"
                "attempt=CASE WHEN ?='waiting_resources' THEN MAX(0,attempt-1) ELSE attempt END "
                "WHERE id=? AND lease_owner=?",
                (
                    status,
                    error_code,
                    (datetime.now(UTC) + timedelta(seconds=retry_seconds)).isoformat()
                    if status in {"queued", "waiting_resources"}
                    else None,
                    now() if status in {"completed", "failed", "cancelled"} else None,
                    status,
                    run_id,
                    execution_id,
                ),
            )

    def recover_expired(self) -> int:
        with self.connection() as connection:
            return connection.execute(
                "UPDATE next_analysis_runs SET status=CASE "
                "WHEN cancel_requested=1 THEN 'cancelled' "
                "WHEN attempt>=max_attempts THEN 'failed' ELSE 'queued' END,stage=NULL,"
                "error_code='analysis_worker_restarted',lease_owner=NULL,lease_expires_at=NULL "
                "WHERE status='running' AND lease_expires_at<=?",
                (now(),),
            ).rowcount

    def artifact(self, *, owner_id: str, job_id: str, analysis_id: str) -> dict:
        row = self.get(owner_id=owner_id, job_id=job_id, analysis_id=analysis_id)
        if row["status"] != "completed":
            raise AnalysisConflictError("Результат анализа ещё не опубликован")
        with self.connection() as connection:
            artifact = connection.execute(
                "SELECT manifest_json FROM next_analysis_artifacts WHERE run_id=?", (analysis_id,)
            ).fetchone()
            if artifact is None:
                raise AnalysisConflictError("Публикация анализа недоступна")
            return json.loads(artifact[0])
