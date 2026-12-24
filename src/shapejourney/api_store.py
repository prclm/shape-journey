from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Callable, Iterator
import uuid

from .reference_images import ReferenceError


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class StoredResponse:
    status_code: int
    body: dict[str, object]
    operation_id: str | None = None


class IdempotencyConflict(Exception):
    pass


class IdempotencyExpired(Exception):
    pass


class IdempotencyResourceDeleted(Exception):
    pass


class GenerationStateConflict(Exception):
    pass


class SessionNotFound(Exception):
    pass


class ArtifactNotFound(Exception):
    pass


class StaleSession(Exception):
    pass


class CandidateNotReady(Exception):
    pass


class ProcessingRunActive(Exception):
    pass


class ImageProviderUnavailable(Exception):
    pass


class RefinementProviderUnavailable(Exception):
    pass


class RefinementStateConflict(Exception):
    pass


class RefinementReferenceError(Exception):
    pass


class OperationNotFound(Exception):
    pass


class OperationStateConflict(Exception):
    pass


class ProviderOutcomeNotUnknown(Exception):
    pass


class StaleOperation(Exception):
    pass


class SessionDeleting(Exception):
    pass


class DeletionConflict(Exception):
    pass


class SQLiteStore:
    def __init__(self, database_path: Path, idempotency_retention: timedelta = timedelta(days=30)) -> None:
        self.database_path = database_path
        self.idempotency_retention = idempotency_retention
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        self.recover_interrupted_operations()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA synchronous = FULL")
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    idea TEXT NOT NULL,
                    current_revision INTEGER NOT NULL,
                    session_version INTEGER NOT NULL,
                    deletion_state TEXT NOT NULL DEFAULT 'active',
                    deletion_operation_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS brief_revisions (
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    revision INTEGER NOT NULL,
                    brief_json TEXT NOT NULL,
                    approval_state TEXT NOT NULL,
                    approved_at TEXT,
                    work_title_json TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (session_id, revision)
                );

                CREATE TABLE IF NOT EXISTS generations (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    brief_revision INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT '',
                    operation_id TEXT,
                    state TEXT NOT NULL DEFAULT 'completed',
                    candidate_count INTEGER NOT NULL DEFAULT 0,
                    settings_json TEXT NOT NULL DEFAULT '{}',
                    error_code TEXT,
                    error_message TEXT,
                    FOREIGN KEY (session_id, brief_revision)
                        REFERENCES brief_revisions(session_id, revision)
                );

                CREATE TRIGGER IF NOT EXISTS generation_revision_is_immutable
                BEFORE UPDATE OF session_id, brief_revision ON generations
                WHEN NEW.session_id != OLD.session_id
                  OR NEW.brief_revision != OLD.brief_revision
                BEGIN
                    SELECT RAISE(ABORT, 'generation brief revision is immutable');
                END;

                CREATE TABLE IF NOT EXISTS idempotency_records (
                    key TEXT PRIMARY KEY,
                    method TEXT NOT NULL,
                    target_path TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    operation_id TEXT,
                    response_status INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idempotency_expiry_idx
                    ON idempotency_records(expires_at);

                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    method TEXT NOT NULL,
                    target_path TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    session_id TEXT,
                    state TEXT NOT NULL CHECK (
                        state IN ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'outcome_unknown')
                    ),
                    stage TEXT NOT NULL,
                    provider_handoff_started INTEGER NOT NULL DEFAULT 0,
                    cancellation_requested INTEGER NOT NULL DEFAULT 0,
                    provider_request_id TEXT,
                    result_resource_id TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    operation_version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS operations_state_idx ON operations(state);

                CREATE TABLE IF NOT EXISTS candidates (
                    id TEXT PRIMARY KEY,
                    generation_id TEXT NOT NULL REFERENCES generations(id),
                    ordinal INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    intermediate INTEGER NOT NULL DEFAULT 0,
                    raw_artifact_id TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (generation_id, ordinal)
                );

                CREATE INDEX IF NOT EXISTS candidates_generation_idx
                    ON candidates(generation_id, ordinal);

                CREATE TABLE IF NOT EXISTS processing_runs (
                    id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL REFERENCES candidates(id),
                    generation_id TEXT NOT NULL REFERENCES generations(id),
                    brief_revision INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    settings_json TEXT NOT NULL,
                    report_json TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS processing_runs_candidate_idx
                    ON processing_runs(candidate_id, created_at);

                CREATE TABLE IF NOT EXISTS artifacts (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    generation_id TEXT NOT NULL REFERENCES generations(id),
                    candidate_id TEXT NOT NULL REFERENCES candidates(id),
                    run_id TEXT REFERENCES processing_runs(id),
                    brief_revision INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS artifacts_candidate_idx
                    ON artifacts(candidate_id, created_at);
                CREATE INDEX IF NOT EXISTS artifacts_run_idx
                    ON artifacts(run_id, created_at);

                CREATE TABLE IF NOT EXISTS deletion_operations (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL CHECK (kind IN ('session', 'artifact')),
                    session_id TEXT,
                    artifact_id TEXT,
                    state TEXT NOT NULL CHECK (
                        state IN ('queued', 'waiting', 'blocked', 'running', 'succeeded', 'failed')
                    ),
                    stage TEXT NOT NULL,
                    blockers_json TEXT NOT NULL DEFAULT '[]',
                    error_code TEXT,
                    error_message TEXT,
                    operation_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS deletion_operations_state_idx
                    ON deletion_operations(state);
                CREATE INDEX IF NOT EXISTS deletion_operations_session_idx
                    ON deletion_operations(session_id, state);
                CREATE TABLE IF NOT EXISTS deleted_resources (
                    kind TEXT NOT NULL,
                    resource_id TEXT NOT NULL,
                    deletion_operation_id TEXT NOT NULL,
                    deleted_at TEXT NOT NULL,
                    PRIMARY KEY (kind, resource_id)
                );

                CREATE TABLE IF NOT EXISTS reference_images (
                    sha256 TEXT PRIMARY KEY,
                    content BLOB NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    size_bytes INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_references (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    image_sha256 TEXT NOT NULL REFERENCES reference_images(sha256),
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS session_references_session_idx
                    ON session_references(session_id, created_at, id);
                CREATE TABLE IF NOT EXISTS generation_references (
                    generation_id TEXT NOT NULL REFERENCES generations(id),
                    ordinal INTEGER NOT NULL,
                    reference_id TEXT NOT NULL,
                    image_sha256 TEXT NOT NULL REFERENCES reference_images(sha256),
                    PRIMARY KEY (generation_id, ordinal)
                );
                CREATE TABLE IF NOT EXISTS operation_references (
                    operation_id TEXT NOT NULL REFERENCES operations(id),
                    reference_id TEXT NOT NULL,
                    reference_index INTEGER NOT NULL,
                    PRIMARY KEY (operation_id, reference_id),
                    UNIQUE (operation_id, reference_index)
                );
                """
            )
            idempotency_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(idempotency_records)")
            }
            if "operation_id" not in idempotency_columns:
                connection.execute("ALTER TABLE idempotency_records ADD COLUMN operation_id TEXT")
            generation_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(generations)")
            }
            generation_migrations = {
                "updated_at": "TEXT NOT NULL DEFAULT ''",
                "operation_id": "TEXT",
                "state": "TEXT NOT NULL DEFAULT 'completed'",
                "candidate_count": "INTEGER NOT NULL DEFAULT 0",
                "settings_json": "TEXT NOT NULL DEFAULT '{}'",
                "error_code": "TEXT",
                "error_message": "TEXT",
                "reference_instruction": "TEXT",
                "reference_route_id": "TEXT",
            }
            for name, definition in generation_migrations.items():
                if name not in generation_columns:
                    connection.execute(f"ALTER TABLE generations ADD COLUMN {name} {definition}")
            artifact_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(artifacts)")
            }
            artifact_migrations = {
                "availability_state": "TEXT NOT NULL DEFAULT 'available'",
                "integrity_json": "TEXT",
            }
            for name, definition in artifact_migrations.items():
                if name not in artifact_columns:
                    connection.execute(f"ALTER TABLE artifacts ADD COLUMN {name} {definition}")
            self._migrate_shared_artifact_paths(connection)
            session_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(sessions)")
            }
            for name, definition in {
                "deletion_state": "TEXT NOT NULL DEFAULT 'active'",
                "deletion_operation_id": "TEXT",
            }.items():
                if name not in session_columns:
                    connection.execute(f"ALTER TABLE sessions ADD COLUMN {name} {definition}")
            operation_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(operations)")
            }
            if "session_id" not in operation_columns:
                connection.execute("ALTER TABLE operations ADD COLUMN session_id TEXT")
            connection.execute(
                """
                UPDATE operations SET session_id = (
                    SELECT g.session_id FROM generations g
                    WHERE g.operation_id = operations.id
                )
                WHERE session_id IS NULL AND EXISTS (
                    SELECT 1 FROM generations g WHERE g.operation_id = operations.id
                )
                """
            )
            connection.execute(
                """
                UPDATE operations SET session_id = (
                    SELECT s.id FROM sessions s
                    WHERE operations.target_path = '/api/v1/sessions/' || s.id || '/refinement'
                )
                WHERE session_id IS NULL AND kind = 'refinement'
                """
            )
            run_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(processing_runs)")
            }
            if "cancel_requested" not in run_columns:
                connection.execute(
                    "ALTER TABLE processing_runs ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0"
                )

    @staticmethod
    def _migrate_shared_artifact_paths(connection: sqlite3.Connection) -> None:
        for index in connection.execute("PRAGMA index_list(artifacts)").fetchall():
            if not index["unique"]:
                continue
            index_name = str(index["name"]).replace('"', '""')
            columns = [
                row["name"]
                for row in connection.execute(f'PRAGMA index_info("{index_name}")')
            ]
            if columns == ["relative_path"]:
                break
        else:
            return

        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                """
                CREATE TABLE artifacts_without_unique_path (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    generation_id TEXT NOT NULL REFERENCES generations(id),
                    candidate_id TEXT NOT NULL REFERENCES candidates(id),
                    run_id TEXT REFERENCES processing_runs(id),
                    brief_revision INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    availability_state TEXT NOT NULL DEFAULT 'available',
                    integrity_json TEXT
                )
                """
            )
            connection.execute(
                """
                INSERT INTO artifacts_without_unique_path (
                    id, session_id, generation_id, candidate_id, run_id, brief_revision,
                    kind, content_type, size_bytes, sha256, relative_path, created_at,
                    availability_state, integrity_json
                )
                SELECT
                    id, session_id, generation_id, candidate_id, run_id, brief_revision,
                    kind, content_type, size_bytes, sha256, relative_path, created_at,
                    availability_state, integrity_json
                FROM artifacts
                """
            )
            connection.execute("DROP TABLE artifacts")
            connection.execute(
                "ALTER TABLE artifacts_without_unique_path RENAME TO artifacts"
            )
            connection.execute(
                "CREATE INDEX artifacts_candidate_idx ON artifacts(candidate_id, created_at)"
            )
            connection.execute(
                "CREATE INDEX artifacts_run_idx ON artifacts(run_id, created_at)"
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")

    def recover_interrupted_operations(self) -> None:
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    UPDATE operations
                    SET state = 'cancelled',
                        stage = 'cancelled_after_restart_before_handoff',
                        error_code = 'service_restarted_before_handoff',
                        error_message = 'The service restarted before provider handoff; the request was not retried.',
                        operation_version = operation_version + 1,
                        updated_at = ?
                    WHERE state = 'queued' AND provider_handoff_started = 0
                    """,
                    (now,),
                )
                connection.execute(
                    """
                    UPDATE operations
                    SET state = 'succeeded', stage = 'succeeded',
                        result_resource_id = (
                            SELECT g.id FROM generations g
                            WHERE g.operation_id = operations.id AND g.state = 'completed'
                        ),
                        operation_version = operation_version + 1,
                        updated_at = ?
                    WHERE state = 'running' AND EXISTS (
                        SELECT 1 FROM generations g
                        WHERE g.operation_id = operations.id AND g.state = 'completed'
                    )
                    """,
                    (now,),
                )
                connection.execute(
                    """
                    UPDATE operations
                    SET state = 'failed', stage = 'failed',
                        error_code = 'invalid_provider_response',
                        error_message = 'The image provider returned an unexpected number of candidates.',
                        operation_version = operation_version + 1,
                        updated_at = ?
                    WHERE state = 'running' AND EXISTS (
                        SELECT 1 FROM generations g
                        WHERE g.operation_id = operations.id AND g.state = 'failed'
                    )
                    """,
                    (now,),
                )
                connection.execute(
                    """
                    UPDATE operations
                    SET state = 'succeeded', stage = 'succeeded',
                        operation_version = operation_version + 1, updated_at = ?
                    WHERE state = 'running' AND kind = 'refinement'
                      AND result_resource_id IS NOT NULL
                    """,
                    (now,),
                )
                connection.execute(
                    """
                    UPDATE operations
                    SET state = 'outcome_unknown',
                        stage = 'outcome_unknown_after_restart',
                        error_code = 'provider_outcome_unknown',
                        error_message = 'The service restarted after possible provider handoff; the request was not retried.',
                        operation_version = operation_version + 1,
                        updated_at = ?
                    WHERE state = 'running' AND provider_handoff_started = 1
                    """,
                    (now,),
                )
                interrupted_generations = connection.execute(
                    """
                    SELECT g.id, g.session_id, o.state
                    FROM generations g
                    JOIN operations o ON o.id = g.operation_id
                    WHERE g.state IN ('generating', 'processing')
                      AND o.state IN ('cancelled', 'failed', 'outcome_unknown')
                    """
                ).fetchall()
                for generation in interrupted_generations:
                    state = generation["state"]
                    error_code = (
                        "provider_outcome_unknown"
                        if state == "outcome_unknown"
                        else "generation_cancelled"
                        if state == "cancelled"
                        else "provider_request_failed"
                    )
                    message = (
                        "The provider result could not be confirmed after restart."
                        if state == "outcome_unknown"
                        else "The generation was cancelled before provider handoff."
                        if state == "cancelled"
                        else "The provider rejected or failed the generation request."
                    )
                    connection.execute(
                        """
                        UPDATE generations
                        SET state = ?, error_code = ?, error_message = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (state, error_code, message, now, generation["id"]),
                    )
                    self._bump_session_version(connection, generation["session_id"], now)
                interrupted_runs = connection.execute(
                    """
                    SELECT DISTINCT g.session_id
                    FROM processing_runs r
                    JOIN generations g ON g.id = r.generation_id
                    WHERE r.state IN ('queued', 'processing')
                    """
                ).fetchall()
                connection.execute(
                    """
                    UPDATE processing_runs
                    SET state = 'failed', stage = 'service_restarted',
                        error_code = 'service_restarted',
                        error_message = 'The service restarted before local processing completed.',
                        updated_at = ?
                    WHERE state IN ('queued', 'processing')
                    """,
                    (now,),
                )
                connection.execute(
                    """
                    UPDATE candidates
                    SET state = 'failed', error_code = 'service_restarted',
                        error_message = 'The service restarted before local processing completed.',
                        updated_at = ?
                    WHERE state = 'processing' AND EXISTS (
                        SELECT 1 FROM processing_runs r
                        WHERE r.candidate_id = candidates.id AND r.error_code = 'service_restarted'
                    )
                    """,
                    (now,),
                )
                for session in interrupted_runs:
                    self._bump_session_version(connection, session["session_id"], now)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def reserve_operation(
        self,
        key: str,
        method: str,
        target_path: str,
        fingerprint: str,
        operation_id: str,
        kind: str = "provider_request",
    ) -> tuple[StoredResponse, bool]:
        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            now = _timestamp(_utc_now())
            connection.execute(
                """
                INSERT INTO operations (
                    id, kind, method, target_path, request_fingerprint, idempotency_key,
                    state, stage, operation_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', 'queued', 1, ?, ?)
                """,
                (operation_id, kind, method, target_path, fingerprint, key, now, now),
            )
            return StoredResponse(202, {
                "operation_id": operation_id,
                "state": "queued",
                "operation_version": 1,
            })

        return self.execute_idempotently(key, method, target_path, fingerprint, mutation)

    def reserve_refinement(
        self,
        key: str,
        target_path: str,
        fingerprint: str,
        session_id: str,
        expected_session_version: int,
        answer: str | None,
        finish_early: bool,
        provider_available: bool,
        reference_ids: list[str] | None = None,
    ) -> tuple[StoredResponse, bool]:
        operation_id = f"op_{uuid.uuid4().hex}"

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            session = connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,),
            ).fetchone()
            if session is None:
                raise SessionNotFound
            if session["session_version"] != expected_session_version:
                raise StaleSession
            if session["deletion_state"] != "active":
                raise SessionDeleting
            revision = connection.execute(
                """
                SELECT brief_json, approval_state FROM brief_revisions
                WHERE session_id = ? AND revision = ?
                """,
                (session_id, session["current_revision"]),
            ).fetchone()
            if revision is None:
                raise RefinementStateConflict
            brief = json.loads(revision["brief_json"])
            refinement = brief.get("refinement")
            if not isinstance(refinement, dict) or refinement.get("completed") is True:
                raise RefinementStateConflict
            if revision["approval_state"] == "approved":
                raise RefinementStateConflict
            pending_question = refinement.get("pending_question")
            if pending_question and answer is None and not finish_early:
                raise RefinementStateConflict
            if not pending_question and answer is not None:
                raise RefinementStateConflict
            if not provider_available:
                raise RefinementProviderUnavailable
            
            # Validate reference_ids if provided
            if reference_ids is not None:
                if not isinstance(reference_ids, list):
                    raise RefinementReferenceError(422, "invalid_reference_selection", "reference_ids must be an array.")
                if len(reference_ids) == 0:
                    raise RefinementReferenceError(422, "invalid_reference_selection", "reference_ids array is empty.")
                if len(reference_ids) != len(set(reference_ids)):
                    raise RefinementReferenceError(422, "invalid_reference_selection", "reference_ids contains duplicate IDs.")
                
                # Check each reference_id is valid and distinct
                for ref_id in reference_ids:
                    if not isinstance(ref_id, str) or not ref_id.strip():
                        raise RefinementReferenceError(422, "invalid_reference_selection", "Each reference_id must be a non-empty string.")
                    row = connection.execute(
                        "SELECT 1 FROM session_references WHERE id = ? AND session_id = ?",
                        (ref_id, session_id),
                    ).fetchone()
                    if row is None:
                        raise RefinementReferenceError(422, "invalid_reference_selection", f"Reference '{ref_id}' is not linked to this session.")
                
                # Verify image integrity for all references
                images = connection.execute(
                    """
                    SELECT r.id, i.sha256, i.size_bytes, i.content IS NOT NULL as has_content
                    FROM session_references r
                    LEFT JOIN reference_images i ON i.sha256 = r.image_sha256
                    WHERE r.id IN ({}) AND r.session_id = ?
                    """.format(",".join("?" * len(reference_ids))),
                    reference_ids + [session_id],
                ).fetchall()
                
                if len(images) != len(reference_ids):
                    raise RefinementReferenceError(422, "invalid_reference_selection", "Some references are not available in this session.")
                
                for img in images:
                    if not img["has_content"]:
                        raise RefinementReferenceError(410, "reference_image_corrupt", f"Reference '{img['id']}' is missing.")
            
            active_operation = connection.execute(
                """
                SELECT 1 FROM operations
                WHERE kind = 'refinement' AND target_path = ?
                  AND state IN ('queued', 'running')
                LIMIT 1
                """,
                (target_path,),
            ).fetchone()
            if active_operation is not None:
                raise RefinementStateConflict

            now = _timestamp(_utc_now())
            connection.execute(
                """
                INSERT INTO operations (
                    id, kind, method, target_path, request_fingerprint, idempotency_key,
                    session_id, state, stage, operation_version, created_at, updated_at
                ) VALUES (?, 'refinement', 'POST', ?, ?, ?, ?, 'queued', 'queued', 1, ?, ?)
                """,
                (operation_id, target_path, fingerprint, key, session_id, now, now),
            )
            
            # Store reference IDs for this operation
            if reference_ids is not None and len(reference_ids) > 0:
                for idx, ref_id in enumerate(reference_ids):
                    connection.execute(
                        """
                        INSERT INTO operation_references (operation_id, reference_id, reference_index)
                        VALUES (?, ?, ?)
                        """,
                        (operation_id, ref_id, idx),
                    )
            
            return StoredResponse(202, {
                "operation_id": operation_id,
                "session_id": session_id,
                "base_brief_revision": session["current_revision"],
                "base_session_version": expected_session_version,
                "state": "queued",
                "operation_version": 1,
            }, operation_id)

        return self.execute_idempotently(
            key,
            "POST",
            target_path,
            fingerprint,
            mutation,
        )

    def begin_provider_handoff(self, operation_id: str) -> bool:
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """
                    SELECT o.state, o.cancellation_requested, o.session_id,
                           s.deletion_state
                    FROM operations o
                    LEFT JOIN sessions s ON s.id = o.session_id
                    WHERE o.id = ?
                    """,
                    (operation_id,),
                ).fetchone()
                if row is None:
                    raise OperationNotFound
                if row["state"] != "queued":
                    connection.commit()
                    return False
                session_deleting = (
                    row["session_id"] is not None
                    and row["deletion_state"] != "active"
                )
                if row["cancellation_requested"] or session_deleting:
                    error_code = "session_deleting" if session_deleting else "operation_cancelled"
                    error_message = (
                        "The session was marked for deletion before provider handoff."
                        if session_deleting
                        else "The operation was cancelled before provider handoff."
                    )
                    connection.execute(
                        """
                        UPDATE operations
                        SET state = 'cancelled', stage = 'cancelled_before_handoff',
                            provider_handoff_started = 0, operation_version = operation_version + 1,
                            cancellation_requested = 1, error_code = ?, error_message = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (error_code, error_message, now, operation_id),
                    )
                    connection.commit()
                    return False
                connection.execute(
                    """
                    UPDATE operations
                    SET state = 'running', stage = 'provider_handoff',
                        provider_handoff_started = 1, operation_version = operation_version + 1,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, operation_id),
                )
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def complete_operation(
        self,
        operation_id: str,
        state: str,
        *,
        provider_request_id: str | None = None,
        result_resource_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, object]:
        if state not in {"succeeded", "failed", "outcome_unknown"}:
            raise ValueError("Operation completion state must be terminal.")
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT state FROM operations WHERE id = ?", (operation_id,),
                ).fetchone()
                if row is None:
                    raise OperationNotFound
                if row["state"] != "running":
                    raise OperationStateConflict
                connection.execute(
                    """
                    UPDATE operations
                    SET state = ?, stage = ?, provider_request_id = ?,
                        result_resource_id = ?, error_code = ?, error_message = ?,
                        operation_version = operation_version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        state,
                        state,
                        provider_request_id,
                        result_resource_id,
                        error_code,
                        error_message,
                        now,
                        operation_id,
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        result = self.get_operation(operation_id)
        if result is None:
            raise OperationNotFound
        return result

    @staticmethod
    def request_operation_cancellation(
        connection: sqlite3.Connection,
        operation_id: str,
        expected_version: int,
    ) -> dict[str, object]:
        row = connection.execute(
            "SELECT * FROM operations WHERE id = ?", (operation_id,),
        ).fetchone()
        if row is None:
            raise OperationNotFound
        if row["operation_version"] != expected_version:
            raise StaleOperation
        if row["state"] in {"succeeded", "failed", "cancelled"}:
            raise OperationStateConflict

        now = _timestamp(_utc_now())
        state = row["state"]
        stage = row["stage"]
        if state == "queued":
            state = "cancelled"
            stage = "cancelled_before_handoff"
        connection.execute(
            """
            UPDATE operations
            SET state = ?, stage = ?, cancellation_requested = 1,
                operation_version = operation_version + 1, updated_at = ?
            WHERE id = ?
            """,
            (state, stage, now, operation_id),
        )
        return SQLiteStore._operation_snapshot(
            connection.execute("SELECT * FROM operations WHERE id = ?", (operation_id,)).fetchone(),
        )

    def get_operation(self, operation_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM operations WHERE id = ?", (operation_id,),
            ).fetchone()
        return None if row is None else self._operation_snapshot(row)

    def get_operation_references(self, operation_id: str) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT r.id, i.sha256, i.content, i.width, i.height, i.size_bytes
                FROM operation_references o
                JOIN session_references r ON r.id = o.reference_id
                LEFT JOIN reference_images i ON i.sha256 = r.image_sha256
                WHERE o.operation_id = ?
                ORDER BY o.reference_index
                """,
                (operation_id,),
            ).fetchall()
            return [
                {
                    "reference_id": row["id"],
                    "image_sha256": row["sha256"],
                    "content": row["content"],
                    "width": row["width"],
                    "height": row["height"],
                    "size_bytes": row["size_bytes"],
                }
                for row in rows
            ]

    @staticmethod
    def _operation_snapshot(row: sqlite3.Row) -> dict[str, object]:
        result: dict[str, object] = {
            "id": row["id"],
            "kind": row["kind"],
            "state": row["state"],
            "stage": row["stage"],
            "cancellation_requested": bool(row["cancellation_requested"]),
            "provider_handoff_started": bool(row["provider_handoff_started"]),
            "operation_version": row["operation_version"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if "session_id" in row.keys() and row["session_id"] is not None:
            result["session_id"] = row["session_id"]
        for name in ("provider_request_id", "result_resource_id", "error_code", "error_message"):
            if row[name] is not None:
                result[name] = row[name]
        return result

    @staticmethod
    def insert_generation_reference(
        connection: sqlite3.Connection,
        generation_id: str,
        session_id: str,
        brief_revision: int,
    ) -> dict[str, object]:
        session = connection.execute(
            "SELECT current_revision, session_version FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        revision = connection.execute(
            """
            SELECT approval_state FROM brief_revisions
            WHERE session_id = ? AND revision = ?
            """,
            (session_id, brief_revision),
        ).fetchone()
        if session is None or revision is None:
            raise GenerationStateConflict("Session or brief revision does not exist.")
        if session["current_revision"] != brief_revision or revision["approval_state"] != "approved":
            raise GenerationStateConflict("Only the current approved brief revision can be generated.")

        created_at = _timestamp(_utc_now())
        connection.execute(
            """
            INSERT INTO generations (id, session_id, brief_revision, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (generation_id, session_id, brief_revision, created_at),
        )
        session_version = session["session_version"] + 1
        connection.execute(
            "UPDATE sessions SET session_version = ?, updated_at = ? WHERE id = ?",
            (session_version, created_at, session_id),
        )
        return {
            "id": generation_id,
            "session_id": session_id,
            "brief_revision": brief_revision,
            "created_at": created_at,
            "session_version": session_version,
        }

    def get_generation_reference(self, generation_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM generations WHERE id = ?", (generation_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "brief_revision": row["brief_revision"],
            "created_at": row["created_at"],
            "state": row["state"],
            "candidate_count": row["candidate_count"],
            "operation_id": row["operation_id"],
            "settings": json.loads(row["settings_json"]),
        }

    def reserve_generation(
        self,
        key: str,
        method: str,
        target_path: str,
        fingerprint: str,
        session_id: str,
        expected_session_version: int,
        candidate_count: int,
        settings: dict[str, object],
        provider_available: bool = True,
        reference_ids: list[str] | None = None,
        reference_instruction: str | None = None,
        reference_preflight: Callable[[sqlite3.Connection, list[sqlite3.Row], str], str] | None = None,
        max_reference_count: int = 0,
    ) -> tuple[StoredResponse, bool]:
        operation_id = f"op_{uuid.uuid4().hex}"
        generation_id = f"gen_{uuid.uuid4().hex}"
        candidate_ids = [f"cand_{uuid.uuid4().hex}" for _ in range(candidate_count)]

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            session = connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,),
            ).fetchone()
            if session is None:
                raise SessionNotFound
            if session["session_version"] != expected_session_version:
                raise StaleSession
            if session["deletion_state"] != "active":
                raise SessionDeleting
            revision = connection.execute(
                """
                SELECT approval_state FROM brief_revisions
                WHERE session_id = ? AND revision = ?
                """,
                (session_id, session["current_revision"]),
            ).fetchone()
            if revision is None or revision["approval_state"] != "approved":
                raise GenerationStateConflict
            if not provider_available:
                raise ImageProviderUnavailable

            images = []
            if reference_ids:
                if len(reference_ids) > max_reference_count:
                    raise ReferenceError(422, "provider_reference_limit_exceeded", "The configured reference count limit was exceeded.")
                for reference_id in reference_ids:
                    image = connection.execute(
                        """
                        SELECT i.* FROM session_references r
                        LEFT JOIN reference_images i ON i.sha256 = r.image_sha256
                        WHERE r.id = ? AND r.session_id = ?
                        """,
                        (reference_id, session_id),
                    ).fetchone()
                    if image is None:
                        raise ReferenceError(422, "invalid_reference_selection", "A reference is not available in this session.")
                    if image["sha256"] is None:
                        raise ReferenceError(410, "reference_image_corrupt", "A selected reference image is missing.")
                    images.append(image)
                brief = connection.execute(
                    "SELECT brief_json FROM brief_revisions WHERE session_id = ? AND revision = ?",
                    (session_id, session["current_revision"]),
                ).fetchone()
                if brief is None or reference_preflight is None:
                    raise RuntimeError("Reference generation preflight is unavailable.")
                route_id = reference_preflight(connection, images, brief["brief_json"])
            else:
                route_id = None

            now = _timestamp(_utc_now())
            connection.execute(
                """
                INSERT INTO operations (
                    id, kind, method, target_path, request_fingerprint, idempotency_key,
                    session_id, state, stage, operation_version, created_at, updated_at
                ) VALUES (?, 'provider_request', ?, ?, ?, ?, ?, 'queued', 'queued', 1, ?, ?)
                """,
                (
                    operation_id,
                    method,
                    target_path,
                    fingerprint,
                    key,
                    session_id,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO generations (
                    id, session_id, brief_revision, created_at, updated_at,
                    operation_id, state, candidate_count, settings_json,
                    reference_instruction, reference_route_id
                ) VALUES (?, ?, ?, ?, ?, ?, 'generating', ?, ?, ?, ?)
                """,
                (
                    generation_id,
                    session_id,
                    session["current_revision"],
                    now,
                    now,
                    operation_id,
                    candidate_count,
                    canonical_json(settings),
                    reference_instruction,
                    route_id,
                ),
            )
            if reference_ids:
                connection.executemany(
                    """
                    INSERT INTO generation_references (generation_id, ordinal, reference_id, image_sha256)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (generation_id, ordinal, reference_id, image["sha256"])
                        for ordinal, (reference_id, image) in enumerate(zip(reference_ids, images, strict=True))
                    ],
                )
            connection.executemany(
                """
                INSERT INTO candidates (
                    id, generation_id, ordinal, state, created_at, updated_at
                ) VALUES (?, ?, ?, 'pending', ?, ?)
                """,
                [
                    (candidate_id, generation_id, ordinal, now, now)
                    for ordinal, candidate_id in enumerate(candidate_ids, 1)
                ],
            )
            self._bump_session_version(connection, session_id, now)
            snapshot = self._generation_snapshot(connection, generation_id)
            assert snapshot is not None
            snapshot["operation_id"] = operation_id
            return StoredResponse(202, snapshot, operation_id)

        return self.execute_idempotently(
            key,
            method,
            target_path,
            fingerprint,
            mutation,
        )

    def reserve_processing_run(
        self,
        key: str,
        target_path: str,
        fingerprint: str,
        candidate_id: str,
        expected_session_version: int,
        settings: dict[str, object],
    ) -> tuple[StoredResponse, bool]:
        run_id = f"run_{uuid.uuid4().hex}"

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            candidate = connection.execute(
                """
                SELECT c.*, g.brief_revision, g.session_id, s.session_version,
                       s.deletion_state
                FROM candidates c
                JOIN generations g ON g.id = c.generation_id
                JOIN sessions s ON s.id = g.session_id
                WHERE c.id = ?
                """,
                (candidate_id,),
            ).fetchone()
            if candidate is None:
                raise CandidateNotReady
            if candidate["session_version"] != expected_session_version:
                raise StaleSession
            if candidate["deletion_state"] != "active":
                raise SessionDeleting
            if candidate["raw_artifact_id"] is None:
                raise CandidateNotReady
            artifact = connection.execute(
                "SELECT availability_state FROM artifacts WHERE id = ?",
                (candidate["raw_artifact_id"],),
            ).fetchone()
            if artifact is None or artifact["availability_state"] != "available":
                raise CandidateNotReady
            active_run = connection.execute(
                """
                SELECT 1 FROM processing_runs
                WHERE candidate_id = ? AND state IN ('queued', 'processing')
                LIMIT 1
                """,
                (candidate_id,),
            ).fetchone()
            if active_run is not None:
                raise ProcessingRunActive

            now = _timestamp(_utc_now())
            connection.execute(
                """
                INSERT INTO processing_runs (
                    id, candidate_id, generation_id, brief_revision, state, stage,
                    settings_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'queued', 'queued', ?, ?, ?)
                """,
                (
                    run_id,
                    candidate_id,
                    candidate["generation_id"],
                    candidate["brief_revision"],
                    canonical_json(settings),
                    now,
                    now,
                ),
            )
            self._bump_session_version(connection, candidate["session_id"], now)
            snapshot = self._processing_run_snapshot(connection, run_id)
            assert snapshot is not None
            return StoredResponse(202, snapshot)

        return self.execute_idempotently(
            key,
            "POST",
            target_path,
            fingerprint,
            mutation,
        )

    @staticmethod
    def _bump_session_version(
        connection: sqlite3.Connection,
        session_id: str,
        updated_at: str,
    ) -> int:
        connection.execute(
            """
            UPDATE sessions
            SET session_version = session_version + 1, updated_at = ?
            WHERE id = ?
            """,
            (updated_at, session_id),
        )
        row = connection.execute(
            "SELECT session_version FROM sessions WHERE id = ?", (session_id,),
        ).fetchone()
        if row is None:
            raise SessionNotFound
        return row["session_version"]

    @staticmethod
    def _artifact_snapshot(row: sqlite3.Row) -> dict[str, object]:
        snapshot: dict[str, object] = {
            "id": row["id"],
            "kind": row["kind"],
            "content_type": row["content_type"],
            "size_bytes": row["size_bytes"],
            "sha256": row["sha256"],
            "download_url": f"/api/v1/artifacts/{row['id']}",
            "session_id": row["session_id"],
            "generation_id": row["generation_id"],
            "candidate_id": row["candidate_id"],
            "run_id": row["run_id"],
            "brief_revision": row["brief_revision"],
            "state": row["availability_state"],
        }
        if row["integrity_json"] is not None:
            snapshot["integrity"] = json.loads(row["integrity_json"])
        return snapshot

    @classmethod
    def _generation_snapshot(
        cls,
        connection: sqlite3.Connection,
        generation_id: str,
    ) -> dict[str, object] | None:
        generation = connection.execute(
            "SELECT * FROM generations WHERE id = ?", (generation_id,),
        ).fetchone()
        if generation is None:
            return None
        session = connection.execute(
            "SELECT session_version FROM sessions WHERE id = ?",
            (generation["session_id"],),
        ).fetchone()
        candidates = connection.execute(
            """
            SELECT * FROM candidates
            WHERE generation_id = ?
            ORDER BY ordinal
            """,
            (generation_id,),
        ).fetchall()
        references = connection.execute(
            """
            SELECT gr.ordinal, gr.reference_id, gr.image_sha256,
                   i.sha256, i.width, i.height, i.size_bytes
            FROM generation_references gr LEFT JOIN reference_images i ON i.sha256 = gr.image_sha256
            WHERE gr.generation_id = ? ORDER BY gr.ordinal
            """,
            (generation_id,),
        ).fetchall()
        if any(item["sha256"] is None for item in references):
            raise ReferenceError(410, "reference_image_corrupt", "A generation reference image is missing.")
        candidate_snapshots = []
        for candidate in candidates:
            raw_image = None
            if candidate["raw_artifact_id"] is not None:
                artifact = connection.execute(
                    "SELECT * FROM artifacts WHERE id = ?",
                    (candidate["raw_artifact_id"],),
                ).fetchone()
                if artifact is not None:
                    raw_image = cls._artifact_snapshot(artifact)
            runs = connection.execute(
                """
                SELECT id FROM processing_runs
                WHERE candidate_id = ?
                ORDER BY created_at, id
                """,
                (candidate["id"],),
            ).fetchall()
            candidate_snapshot: dict[str, object] = {
                "id": candidate["id"],
                "generation_id": generation_id,
                "ordinal": candidate["ordinal"],
                "state": candidate["state"],
                "intermediate": bool(candidate["intermediate"]),
                "raw_image": raw_image,
                "processing_runs": [
                    cls._processing_run_snapshot(connection, run["id"])
                    for run in runs
                ],
                "session_version": session["session_version"],
            }
            for name in ("error_code", "error_message"):
                if candidate[name] is not None:
                    candidate_snapshot[name] = candidate[name]
            candidate_snapshots.append(candidate_snapshot)
        snapshot: dict[str, object] = {
            "id": generation["id"],
            "session_id": generation["session_id"],
            "brief_revision": generation["brief_revision"],
            "state": generation["state"],
            "candidate_count": generation["candidate_count"],
            "settings": json.loads(generation["settings_json"]),
            "candidates": candidate_snapshots,
            "session_version": session["session_version"],
            "created_at": generation["created_at"],
            "updated_at": generation["updated_at"],
            "reference_instruction": generation["reference_instruction"],
            "references": [
                {
                    "reference_id": item["reference_id"],
                    "media_type": "image/png",
                    "width": item["width"],
                    "height": item["height"],
                    "size_bytes": item["size_bytes"],
                    "sha256": f'sha256:{item["sha256"]}',
                    "image_url": f'/api/v1/generations/{generation_id}/references/{item["ordinal"]}/image',
                }
                for item in references
            ],
        }
        if generation["operation_id"] is not None:
            snapshot["operation_id"] = generation["operation_id"]
        for name in ("error_code", "error_message"):
            if generation[name] is not None:
                snapshot[name] = generation[name]
        return snapshot

    @classmethod
    def _processing_run_snapshot(
        cls,
        connection: sqlite3.Connection,
        run_id: str,
    ) -> dict[str, object] | None:
        run = connection.execute(
            """
            SELECT r.*, g.session_id, s.session_version
            FROM processing_runs r
            JOIN generations g ON g.id = r.generation_id
            JOIN sessions s ON s.id = g.session_id
            WHERE r.id = ?
            """,
            (run_id,),
        ).fetchone()
        if run is None:
            return None
        artifacts = connection.execute(
            "SELECT * FROM artifacts WHERE run_id = ? ORDER BY created_at, id",
            (run_id,),
        ).fetchall()
        report = json.loads(run["report_json"]) if run["report_json"] is not None else None
        diagnostic_artifact = next(
            (artifact for artifact in artifacts if artifact["kind"] == "diagnostic"),
            None,
        )
        if diagnostic_artifact is not None:
            diagnostic: dict[str, object] = {
                "state": diagnostic_artifact["availability_state"],
                "artifact": cls._artifact_snapshot(diagnostic_artifact),
            }
            if diagnostic_artifact["availability_state"] == "missing":
                diagnostic["reason"] = "artifact_file_missing"
            elif diagnostic_artifact["availability_state"] == "corrupt":
                diagnostic["reason"] = "artifact_integrity_check_failed"
            if diagnostic_artifact["integrity_json"] is not None:
                diagnostic["integrity"] = json.loads(diagnostic_artifact["integrity_json"])
        elif isinstance(report, dict) and isinstance(report.get("diagnostic"), dict):
            diagnostic = report["diagnostic"]
        elif run["state"] in {"queued", "processing"}:
            diagnostic = {"state": "pending"}
        elif run["state"] == "failed":
            diagnostic = {
                "state": "failed",
                "reason": run["error_code"] or run["stage"],
            }
        else:
            diagnostic = {
                "state": "not_generated",
                "reason": "diagnostic_artifact_missing",
            }

        if isinstance(report, dict):
            check_status = report.get("check_status", report.get("status", "check_error"))
            findings = {
                "issues": report.get("issues", []),
                "warnings": report.get("warnings", []),
            }
        else:
            check_status = "check_error" if run["state"] == "failed" else "pending"
            findings = {
                "issues": [run["error_message"]] if run["error_message"] else [],
                "warnings": [],
            }

        snapshot: dict[str, object] = {
            "id": run["id"],
            "candidate_id": run["candidate_id"],
            "generation_id": run["generation_id"],
            "session_id": run["session_id"],
            "brief_revision": run["brief_revision"],
            "state": run["state"],
            "stage": run["stage"],
            "settings": json.loads(run["settings_json"]),
            "artifacts": [cls._artifact_snapshot(artifact) for artifact in artifacts],
            "diagnostic": diagnostic,
            "check_status": check_status,
            "findings": findings,
            "session_version": run["session_version"],
            "created_at": run["created_at"],
            "updated_at": run["updated_at"],
        }
        if run["cancel_requested"]:
            snapshot["cancellation_requested"] = True
        if report is not None:
            snapshot["report"] = report
        for name in ("error_code", "error_message"):
            if run[name] is not None:
                snapshot[name] = run[name]
        return snapshot

    def get_generation(self, generation_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            connection.execute("BEGIN")
            try:
                snapshot = self._generation_snapshot(connection, generation_id)
                connection.commit()
                return snapshot
            except Exception:
                connection.rollback()
                raise

    def get_processing_run(self, run_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            connection.execute("BEGIN")
            try:
                snapshot = self._processing_run_snapshot(connection, run_id)
                connection.commit()
                return snapshot
            except Exception:
                connection.rollback()
                raise

    def get_candidate_reference(self, candidate_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT c.*, g.session_id, g.brief_revision, s.deletion_state
                FROM candidates c
                JOIN generations g ON g.id = c.generation_id
                JOIN sessions s ON s.id = g.session_id
                WHERE c.id = ?
                """,
                (candidate_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "generation_id": row["generation_id"],
            "session_id": row["session_id"],
            "brief_revision": row["brief_revision"],
            "state": row["state"],
            "raw_artifact_id": row["raw_artifact_id"],
        }

    def get_artifact(self, artifact_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM artifacts WHERE id = ?", (artifact_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            **self._artifact_snapshot(row),
            "relative_path": row["relative_path"],
            "session_id": row["session_id"],
            "generation_id": row["generation_id"],
            "candidate_id": row["candidate_id"],
        }

    def set_artifact_availability(
        self,
        artifact_id: str,
        state: str,
        integrity: dict[str, object] | None = None,
    ) -> None:
        if state not in {"available", "missing", "corrupt"}:
            raise ValueError("Invalid artifact availability state.")
        integrity_json = canonical_json(integrity) if integrity is not None else None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                artifact = connection.execute(
                    "SELECT session_id, availability_state, integrity_json FROM artifacts WHERE id = ?",
                    (artifact_id,),
                ).fetchone()
                if artifact is None:
                    connection.commit()
                    return
                if (
                    artifact["availability_state"] != state
                    or artifact["integrity_json"] != integrity_json
                ):
                    connection.execute(
                        """
                        UPDATE artifacts SET availability_state = ?, integrity_json = ?
                        WHERE id = ?
                        """,
                        (state, integrity_json, artifact_id),
                    )
                    self._bump_session_version(connection, artifact["session_id"], _timestamp(_utc_now()))
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _insert_artifact(connection: sqlite3.Connection, artifact: dict[str, object]) -> None:
        connection.execute(
            """
            INSERT INTO artifacts (
                id, session_id, generation_id, candidate_id, run_id,
                brief_revision, kind, content_type, size_bytes, sha256,
                relative_path, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                artifact["id"],
                artifact["session_id"],
                artifact["generation_id"],
                artifact["candidate_id"],
                artifact.get("run_id"),
                artifact["brief_revision"],
                artifact["kind"],
                artifact["content_type"],
                artifact["size_bytes"],
                artifact["sha256"],
                artifact["relative_path"],
                _timestamp(_utc_now()),
            ),
        )

    def complete_refinement_step(
        self,
        operation_id: str,
        session_id: str,
        expected_revision: int,
        expected_session_version: int,
        brief: dict[str, object],
        work_title: dict[str, object],
    ) -> int:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                session = connection.execute(
                    "SELECT * FROM sessions WHERE id = ?", (session_id,),
                ).fetchone()
                if session is None:
                    raise SessionNotFound
                if session["deletion_state"] != "active":
                    raise SessionDeleting
                if (
                    session["session_version"] != expected_session_version
                    or session["current_revision"] != expected_revision
                ):
                    raise StaleSession
                now = _timestamp(_utc_now())
                revision = expected_revision + 1
                connection.execute(
                    """
                    INSERT INTO brief_revisions (
                        session_id, revision, brief_json, approval_state, approved_at,
                        work_title_json, created_at
                    ) VALUES (?, ?, ?, 'not_approved', NULL, ?, ?)
                    """,
                    (
                        session_id,
                        revision,
                        canonical_json(brief),
                        canonical_json(work_title),
                        now,
                    ),
                )
                session_version = expected_session_version + 1
                connection.execute(
                    """
                    UPDATE sessions
                    SET current_revision = ?, session_version = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (revision, session_version, now, session_id),
                )
                result_resource_id = (
                    f"/api/v1/sessions/{session_id}/brief-revisions/{revision}"
                )
                operation_update = connection.execute(
                    """
                    UPDATE operations
                    SET result_resource_id = ?, operation_version = operation_version + 1,
                        updated_at = ?
                    WHERE id = ? AND state = 'running' AND kind = 'refinement'
                    """,
                    (result_resource_id, now, operation_id),
                )
                if operation_update.rowcount != 1:
                    raise OperationStateConflict
                connection.commit()
                return revision
            except Exception:
                connection.rollback()
                raise

    def record_candidate_arrival(
        self,
        candidate_id: str,
        artifact: dict[str, object],
        run_id: str,
        settings: dict[str, object],
    ) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                candidate = connection.execute(
                    """
                    SELECT c.*, g.session_id, g.brief_revision, s.deletion_state
                    FROM candidates c
                    JOIN generations g ON g.id = c.generation_id
                    JOIN sessions s ON s.id = g.session_id
                    WHERE c.id = ?
                    """,
                    (candidate_id,),
                ).fetchone()
                if candidate is None:
                    raise CandidateNotReady
                if candidate["deletion_state"] != "active":
                    raise SessionDeleting
                if candidate["state"] != "pending":
                    raise GenerationStateConflict
                now = _timestamp(_utc_now())
                artifact = {
                    **artifact,
                    "session_id": candidate["session_id"],
                    "generation_id": candidate["generation_id"],
                    "candidate_id": candidate_id,
                    "run_id": None,
                    "brief_revision": candidate["brief_revision"],
                }
                self._insert_artifact(connection, artifact)
                connection.execute(
                    """
                    INSERT INTO processing_runs (
                        id, candidate_id, generation_id, brief_revision, state, stage,
                        settings_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'queued', 'queued', ?, ?, ?)
                    """,
                    (
                        run_id,
                        candidate_id,
                        candidate["generation_id"],
                        candidate["brief_revision"],
                        canonical_json(settings),
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    UPDATE candidates
                    SET raw_artifact_id = ?, state = 'processing', updated_at = ?
                    WHERE id = ?
                    """,
                    (artifact["id"], now, candidate_id),
                )
                connection.execute(
                    """
                    UPDATE generations SET state = 'processing', updated_at = ?
                    WHERE id = ?
                    """,
                    (now, candidate["generation_id"]),
                )
                self._bump_session_version(connection, candidate["session_id"], now)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def fail_candidate_arrival(
        self,
        candidate_id: str,
        run_id: str,
        settings: dict[str, object],
        error_code: str,
        error_message: str,
    ) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                candidate = connection.execute(
                    """
                    SELECT c.*, g.session_id, g.brief_revision
                    FROM candidates c
                    JOIN generations g ON g.id = c.generation_id
                    WHERE c.id = ?
                    """,
                    (candidate_id,),
                ).fetchone()
                if candidate is None:
                    raise CandidateNotReady
                now = _timestamp(_utc_now())
                connection.execute(
                    """
                    INSERT INTO processing_runs (
                        id, candidate_id, generation_id, brief_revision, state, stage,
                        settings_json, error_code, error_message, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'failed', 'candidate_arrival', ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        candidate_id,
                        candidate["generation_id"],
                        candidate["brief_revision"],
                        canonical_json(settings),
                        error_code,
                        error_message,
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    UPDATE candidates
                    SET state = 'failed', error_code = ?, error_message = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (error_code, error_message, now, candidate_id),
                )
                self._bump_session_version(connection, candidate["session_id"], now)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def begin_processing_run(self, run_id: str) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                run = connection.execute(
                    """
                    SELECT r.state, r.cancel_requested, r.candidate_id, g.session_id,
                           s.deletion_state
                    FROM processing_runs r
                    JOIN generations g ON g.id = r.generation_id
                    JOIN sessions s ON s.id = g.session_id
                    WHERE r.id = ?
                    """,
                    (run_id,),
                ).fetchone()
                if run is None:
                    raise CandidateNotReady
                if run["state"] != "queued":
                    connection.commit()
                    return False
                now = _timestamp(_utc_now())
                if run["cancel_requested"] or run["deletion_state"] != "active":
                    connection.execute(
                        """
                        UPDATE processing_runs
                        SET state = 'cancelled', stage = 'cancelled_for_deletion',
                            error_code = 'session_deleting',
                            error_message = 'The session is being deleted.', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, run_id),
                    )
                    connection.execute(
                        """
                        UPDATE candidates
                        SET state = 'cancelled', error_code = 'session_deleting',
                            error_message = 'The session is being deleted.', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, run["candidate_id"]),
                    )
                    self._bump_session_version(connection, run["session_id"], now)
                    connection.commit()
                    return False
                connection.execute(
                    """
                    UPDATE processing_runs
                    SET state = 'processing', stage = 'local_processing', updated_at = ?
                    WHERE id = ?
                    """,
                    (now, run_id),
                )
                connection.execute(
                    "UPDATE candidates SET state = 'processing', updated_at = ? WHERE id = ?",
                    (now, run["candidate_id"]),
                )
                self._bump_session_version(connection, run["session_id"], now)
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def complete_processing_run(
        self,
        run_id: str,
        artifacts: list[dict[str, object]],
        report: dict[str, object],
    ) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                run = connection.execute(
                    """
                    SELECT r.*, g.session_id, s.deletion_state
                    FROM processing_runs r
                    JOIN generations g ON g.id = r.generation_id
                    JOIN sessions s ON s.id = g.session_id
                    WHERE r.id = ?
                    """,
                    (run_id,),
                ).fetchone()
                if run is None:
                    raise CandidateNotReady
                if run["state"] != "processing":
                    raise GenerationStateConflict
                now = _timestamp(_utc_now())
                if run["cancel_requested"] or run["deletion_state"] != "active":
                    connection.execute(
                        """
                        UPDATE processing_runs
                        SET state = 'cancelled', stage = 'cancelled_for_deletion',
                            error_code = 'session_deleting',
                            error_message = 'The session is being deleted.', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, run_id),
                    )
                    connection.execute(
                        """
                        UPDATE candidates
                        SET state = 'cancelled', error_code = 'session_deleting',
                            error_message = 'The session is being deleted.', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, run["candidate_id"]),
                    )
                    self._bump_session_version(connection, run["session_id"], now)
                    connection.commit()
                    return False
                for artifact in artifacts:
                    self._insert_artifact(connection, {
                        **artifact,
                        "session_id": run["session_id"],
                        "generation_id": run["generation_id"],
                        "candidate_id": run["candidate_id"],
                        "run_id": run_id,
                        "brief_revision": run["brief_revision"],
                    })
                connection.execute(
                    """
                    UPDATE processing_runs
                    SET state = 'completed', stage = 'completed', report_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (canonical_json(report), now, run_id),
                )
                connection.execute(
                    """
                    UPDATE candidates
                    SET state = 'completed', error_code = NULL, error_message = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, run["candidate_id"]),
                )
                self._bump_session_version(connection, run["session_id"], now)
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def fail_processing_run(
        self,
        run_id: str,
        error_code: str,
        error_message: str,
    ) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                run = connection.execute(
                    """
                    SELECT r.state, r.cancel_requested, r.candidate_id, g.session_id,
                           s.deletion_state
                    FROM processing_runs r
                    JOIN generations g ON g.id = r.generation_id
                    JOIN sessions s ON s.id = g.session_id
                    WHERE r.id = ?
                    """,
                    (run_id,),
                ).fetchone()
                if run is None:
                    raise CandidateNotReady
                if run["state"] not in {"queued", "processing"}:
                    raise GenerationStateConflict
                now = _timestamp(_utc_now())
                if run["cancel_requested"] or run["deletion_state"] != "active":
                    connection.execute(
                        """
                        UPDATE processing_runs
                        SET state = 'cancelled', stage = 'cancelled_for_deletion',
                            error_code = 'session_deleting',
                            error_message = 'The session is being deleted.', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, run_id),
                    )
                    connection.execute(
                        """
                        UPDATE candidates
                        SET state = 'cancelled', error_code = 'session_deleting',
                            error_message = 'The session is being deleted.', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, run["candidate_id"]),
                    )
                    self._bump_session_version(connection, run["session_id"], now)
                    connection.commit()
                    return
                connection.execute(
                    """
                    UPDATE processing_runs
                    SET state = 'failed', stage = 'failed', error_code = ?,
                        error_message = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (error_code, error_message, now, run_id),
                )
                connection.execute(
                    """
                    UPDATE candidates
                    SET state = 'failed', error_code = ?, error_message = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (error_code, error_message, now, run["candidate_id"]),
                )
                self._bump_session_version(connection, run["session_id"], now)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def set_generation_state(
        self,
        generation_id: str,
        state: str,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        if state not in {"processing", "completed", "failed", "cancelled", "outcome_unknown"}:
            raise ValueError("Invalid generation state.")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                generation = connection.execute(
                    """
                    SELECT g.session_id, s.deletion_state
                    FROM generations g
                    JOIN sessions s ON s.id = g.session_id
                    WHERE g.id = ?
                    """,
                    (generation_id,),
                ).fetchone()
                if generation is None:
                    raise GenerationStateConflict
                if state == "completed" and generation["deletion_state"] != "active":
                    state = "cancelled"
                    error_code = "session_deleting"
                    error_message = "The session was marked for deletion before processing completed."
                now = _timestamp(_utc_now())
                connection.execute(
                    """
                    UPDATE generations
                    SET state = ?, error_code = ?, error_message = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (state, error_code, error_message, now, generation_id),
                )
                if state == "failed":
                    connection.execute(
                        """
                        UPDATE candidates
                        SET state = 'failed', error_code = ?, error_message = ?, updated_at = ?
                        WHERE generation_id = ? AND state = 'pending'
                        """,
                        (error_code, error_message, now, generation_id),
                    )
                self._bump_session_version(connection, generation["session_id"], now)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def fail_generation_before_handoff(self, generation_id: str, code: str, message: str) -> bool:
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """
                    SELECT g.session_id, g.operation_id, o.state FROM generations g
                    JOIN operations o ON o.id = g.operation_id WHERE g.id = ?
                    """,
                    (generation_id,),
                ).fetchone()
                if row is None:
                    connection.commit()
                    return False
                if row["state"] == "cancelled":
                    connection.execute(
                        """
                        UPDATE generations SET state = 'cancelled', error_code = 'cancelled_before_handoff',
                            error_message = 'The generation was cancelled before provider handoff.', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, generation_id),
                    )
                    connection.execute(
                        """
                        UPDATE candidates SET state = 'cancelled', error_code = 'cancelled_before_handoff',
                            error_message = 'The generation was cancelled before provider handoff.', updated_at = ?
                        WHERE generation_id = ? AND state = 'pending'
                        """,
                        (now, generation_id),
                    )
                    self._bump_session_version(connection, row["session_id"], now)
                    connection.commit()
                    return True
                if row["state"] != "queued":
                    connection.commit()
                    return False
                connection.execute(
                    """
                    UPDATE operations SET state = 'failed', stage = 'failed_before_handoff',
                        error_code = ?, error_message = ?, operation_version = operation_version + 1,
                        updated_at = ? WHERE id = ?
                    """,
                    (code, message, now, row["operation_id"]),
                )
                connection.execute(
                    "UPDATE generations SET state = 'failed', error_code = ?, error_message = ?, updated_at = ? WHERE id = ?",
                    (code, message, now, generation_id),
                )
                connection.execute(
                    """
                    UPDATE candidates SET state = 'failed', error_code = ?, error_message = ?, updated_at = ?
                    WHERE generation_id = ? AND state = 'pending'
                    """,
                    (code, message, now, generation_id),
                )
                self._bump_session_version(connection, row["session_id"], now)
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def execute_idempotently(
        self,
        key: str,
        method: str,
        target_path: str,
        fingerprint: str,
        mutation: Callable[[sqlite3.Connection], StoredResponse],
    ) -> tuple[StoredResponse, bool]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    """
                    SELECT method, target_path, request_fingerprint, operation_id,
                           response_status, response_json, expires_at
                    FROM idempotency_records WHERE key = ?
                    """,
                    (key,),
                ).fetchone()
                if existing is not None:
                    if (
                        existing["method"] != method
                        or existing["target_path"] != target_path
                        or existing["request_fingerprint"] != fingerprint
                    ):
                        raise IdempotencyConflict
                    if existing["expires_at"] <= _timestamp(_utc_now()):
                        raise IdempotencyExpired
                    if existing["response_status"] == 410:
                        raise IdempotencyResourceDeleted
                    response = StoredResponse(
                        existing["response_status"],
                        json.loads(existing["response_json"]),
                    )
                    connection.commit()
                    return response, True

                response = mutation(connection)
                now = _utc_now()
                connection.execute(
                    """
                    INSERT INTO idempotency_records (
                        key, method, target_path, request_fingerprint, operation_id,
                        response_status, response_json, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        method,
                        target_path,
                        fingerprint,
                        response.operation_id
                        or (
                            response.body.get("operation_id")
                            if isinstance(response.body.get("operation_id"), str)
                            else None
                        ),
                        response.status_code,
                        canonical_json(response.body),
                        _timestamp(now),
                        _timestamp(now + self.idempotency_retention),
                    ),
                )
                connection.commit()
                return response, False
            except Exception:
                connection.rollback()
                raise

    def lookup_idempotency(self, key: str) -> dict[str, object]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT method, target_path, request_fingerprint, operation_id,
                       response_status, response_json, expires_at
                FROM idempotency_records WHERE key = ?
                """,
                (key,),
            ).fetchone()
        if row is None:
            return {"status": "not_found", "uncertain": False}
        if row["expires_at"] <= _timestamp(_utc_now()):
            result: dict[str, object] = {"status": "unknown", "uncertain": True}
        else:
            result = {
                "status": "deleted" if row["response_status"] == 410 else "found",
                "method": row["method"],
                "target_path": row["target_path"],
                "request_fingerprint": row["request_fingerprint"],
                "response_status": row["response_status"],
                "response": json.loads(row["response_json"]),
            }
        if row["operation_id"] is not None:
            result["operation_id"] = row["operation_id"]
            operation = self.get_operation(row["operation_id"])
            if operation is None:
                deletion = self.get_deletion_operation(row["operation_id"])
                if deletion is None:
                    result["status"] = "unknown"
                    result["uncertain"] = True
                else:
                    result["deletion_operation"] = deletion
            else:
                result["operation"] = operation
        return result

    def get_session(self, session_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            connection.execute("BEGIN")
            try:
                snapshot = self.session_snapshot(connection, session_id)
                connection.commit()
                return snapshot
            except Exception:
                connection.rollback()
                raise

    @classmethod
    def session_snapshot(
        cls, connection: sqlite3.Connection, session_id: str,
    ) -> dict[str, object] | None:
        session = connection.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,),
        ).fetchone()
        if session is None:
            return None
        revision = connection.execute(
            """
            SELECT * FROM brief_revisions
            WHERE session_id = ? AND revision = ?
            """,
            (session_id, session["current_revision"]),
        ).fetchone()
        return cls._session_snapshot(session, revision)

    def get_brief_revision(self, session_id: str, revision: int) -> dict[str, object] | None:
        with self._connect() as connection:
            connection.execute("BEGIN")
            try:
                snapshot = self.brief_revision_snapshot(connection, session_id, revision)
                connection.commit()
                return snapshot
            except Exception:
                connection.rollback()
                raise

    @classmethod
    def brief_revision_snapshot(
        cls, connection: sqlite3.Connection, session_id: str, revision: int,
    ) -> dict[str, object] | None:
        session = connection.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,),
        ).fetchone()
        row = connection.execute(
            """
            SELECT * FROM brief_revisions
            WHERE session_id = ? AND revision = ?
            """,
            (session_id, revision),
        ).fetchone()
        if session is None or row is None:
            return None
        brief = json.loads(row["brief_json"])
        return {
            "session_id": session_id,
            "brief_revision": revision,
            "approval": cls._approval(row),
            "brief": brief,
            "work_title": json.loads(row["work_title_json"])
            if row["work_title_json"] is not None
            else {"state": "unavailable", "reason": "not_generated"},
            "session_version": session["session_version"],
        }

    @staticmethod
    def _approval(row: sqlite3.Row) -> dict[str, object]:
        approval: dict[str, object] = {"state": row["approval_state"]}
        if row["approved_at"] is not None:
            approval["approved_at"] = row["approved_at"]
        return approval

    @classmethod
    def _session_snapshot(
        cls, session: sqlite3.Row, revision: sqlite3.Row,
    ) -> dict[str, object]:
        brief = json.loads(revision["brief_json"])
        completed = brief.get("refinement", {}).get("completed") is True
        approval_state = revision["approval_state"]
        state = "approved" if approval_state == "approved" else (
            "brief_ready" if completed else "refining"
        )
        if session["deletion_state"] != "active":
            state = "deleting"
        snapshot: dict[str, object] = {
            "id": session["id"],
            "idea": session["idea"],
            "state": state,
            "current_brief_revision": session["current_revision"],
            "session_version": session["session_version"],
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
            "brief_revision": {
                "revision": revision["revision"],
                "approval": cls._approval(revision),
                "brief": brief,
                "work_title": json.loads(revision["work_title_json"])
                if revision["work_title_json"] is not None
                else {"state": "unavailable", "reason": "not_generated"},
            },
        }
        if session["deletion_operation_id"] is not None:
            snapshot["deletion_operation_id"] = session["deletion_operation_id"]
        return snapshot

    def reserve_session_deletion(
        self,
        key: str,
        target_path: str,
        fingerprint: str,
        session_id: str,
        expected_session_version: int,
    ) -> tuple[StoredResponse, bool]:
        deletion_id = f"del_{uuid.uuid4().hex}"

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            session = connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,),
            ).fetchone()
            now = _timestamp(_utc_now())
            if session is None:
                tombstone = connection.execute(
                    "SELECT 1 FROM deleted_resources WHERE kind = 'session' AND resource_id = ?",
                    (session_id,),
                ).fetchone()
                if tombstone is None:
                    raise SessionNotFound
                existing = connection.execute(
                    """
                    SELECT * FROM deletion_operations
                    WHERE kind = 'session' AND session_id = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
                if existing is not None:
                    return StoredResponse(202, self._deletion_snapshot(existing), existing["id"])
                connection.execute(
                    """
                    INSERT INTO deletion_operations (
                        id, kind, session_id, state, stage, created_at, updated_at
                    ) VALUES (?, 'session', ?, 'succeeded', 'already_deleted', ?, ?)
                    """,
                    (deletion_id, session_id, now, now),
                )
                row = connection.execute(
                    "SELECT * FROM deletion_operations WHERE id = ?", (deletion_id,),
                ).fetchone()
                return StoredResponse(202, self._deletion_snapshot(row), deletion_id)

            if session["session_version"] != expected_session_version:
                raise StaleSession
            if session["deletion_state"] == "active":
                connection.execute(
                    """
                    INSERT INTO deletion_operations (
                        id, kind, session_id, state, stage, created_at, updated_at
                    ) VALUES (?, 'session', ?, 'queued', 'queued', ?, ?)
                    """,
                    (deletion_id, session_id, now, now),
                )
                connection.execute(
                    """
                    UPDATE sessions
                    SET deletion_state = 'requested', deletion_operation_id = ?,
                        session_version = session_version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (deletion_id, now, session_id),
                )
                current_id = deletion_id
            else:
                current_id = session["deletion_operation_id"]
                existing = connection.execute(
                    "SELECT * FROM deletion_operations WHERE id = ?",
                    (current_id,),
                ).fetchone() if current_id is not None else None
                if existing is None:
                    raise DeletionConflict
                if existing["state"] == "failed":
                    connection.execute(
                        """
                        UPDATE deletion_operations
                        SET state = 'queued', stage = 'queued', blockers_json = '[]',
                            error_code = NULL, error_message = NULL,
                            operation_version = operation_version + 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (now, current_id),
                    )
            row = connection.execute(
                "SELECT * FROM deletion_operations WHERE id = ?", (current_id,),
            ).fetchone()
            return StoredResponse(202, self._deletion_snapshot(row), current_id)

        return self.execute_idempotently(
            key, "DELETE", target_path, fingerprint, mutation,
        )

    def reserve_artifact_deletion(
        self,
        key: str,
        target_path: str,
        fingerprint: str,
        artifact_id: str,
        expected_session_version: int,
    ) -> tuple[StoredResponse, bool]:
        deletion_id = f"del_{uuid.uuid4().hex}"

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            artifact = connection.execute(
                """
                SELECT a.*, s.session_version, s.deletion_state
                FROM artifacts a
                JOIN sessions s ON s.id = a.session_id
                WHERE a.id = ?
                """,
                (artifact_id,),
            ).fetchone()
            now = _timestamp(_utc_now())
            if artifact is None:
                tombstone = connection.execute(
                    "SELECT 1 FROM deleted_resources WHERE kind = 'artifact' AND resource_id = ?",
                    (artifact_id,),
                ).fetchone()
                if tombstone is None:
                    raise ArtifactNotFound
                existing = connection.execute(
                    """
                    SELECT * FROM deletion_operations
                    WHERE kind = 'artifact' AND artifact_id = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (artifact_id,),
                ).fetchone()
                if existing is not None:
                    return StoredResponse(202, self._deletion_snapshot(existing), existing["id"])
                connection.execute(
                    """
                    INSERT INTO deletion_operations (
                        id, kind, artifact_id, state, stage, created_at, updated_at
                    ) VALUES (?, 'artifact', ?, 'succeeded', 'already_deleted', ?, ?)
                    """,
                    (deletion_id, artifact_id, now, now),
                )
                row = connection.execute(
                    "SELECT * FROM deletion_operations WHERE id = ?", (deletion_id,),
                ).fetchone()
                return StoredResponse(202, self._deletion_snapshot(row), deletion_id)
            if artifact["session_version"] != expected_session_version:
                raise StaleSession
            if artifact["deletion_state"] != "active":
                raise DeletionConflict
            if artifact["availability_state"] == "deleted":
                existing = connection.execute(
                    """
                    SELECT * FROM deletion_operations
                    WHERE kind = 'artifact' AND artifact_id = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (artifact_id,),
                ).fetchone()
                if existing is not None:
                    return StoredResponse(202, self._deletion_snapshot(existing), existing["id"])
                raise DeletionConflict

            existing = connection.execute(
                """
                SELECT * FROM deletion_operations
                WHERE kind = 'artifact' AND artifact_id = ?
                  AND state IN ('queued', 'waiting', 'blocked', 'running')
                ORDER BY created_at DESC LIMIT 1
                """,
                (artifact_id,),
            ).fetchone()
            if existing is not None:
                current_id = existing["id"]
            else:
                connection.execute(
                    """
                    INSERT INTO deletion_operations (
                        id, kind, session_id, artifact_id, state, stage, created_at, updated_at
                    ) VALUES (?, 'artifact', ?, ?, 'queued', 'queued', ?, ?)
                    """,
                    (deletion_id, artifact["session_id"], artifact_id, now, now),
                )
                connection.execute(
                    "UPDATE artifacts SET availability_state = 'deleting' WHERE id = ?",
                    (artifact_id,),
                )
                self._bump_session_version(connection, artifact["session_id"], now)
                current_id = deletion_id
            row = connection.execute(
                "SELECT * FROM deletion_operations WHERE id = ?", (current_id,),
            ).fetchone()
            return StoredResponse(202, self._deletion_snapshot(row), current_id)

        return self.execute_idempotently(
            key, "DELETE", target_path, fingerprint, mutation,
        )

    @staticmethod
    def _deletion_snapshot(row: sqlite3.Row) -> dict[str, object]:
        snapshot: dict[str, object] = {
            "id": row["id"],
            "kind": row["kind"],
            "state": row["state"],
            "stage": row["stage"],
            "blockers": json.loads(row["blockers_json"]),
            "operation_version": row["operation_version"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if row["session_id"] is not None:
            snapshot["session_id"] = row["session_id"]
        if row["artifact_id"] is not None:
            snapshot["artifact_id"] = row["artifact_id"]
        for name in ("error_code", "error_message"):
            if row[name] is not None:
                snapshot[name] = row[name]
        return snapshot

    def get_deletion_operation(self, deletion_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM deletion_operations WHERE id = ?", (deletion_id,),
            ).fetchone()
        return None if row is None else self._deletion_snapshot(row)

    def is_deleted_resource(self, kind: str, resource_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM deleted_resources WHERE kind = ? AND resource_id = ?",
                (kind, resource_id),
            ).fetchone()
        return row is not None

    def list_pending_deletions(
        self,
        session_id: str | None = None,
    ) -> list[str]:
        query = """
            SELECT id FROM deletion_operations
            WHERE state IN ('queued', 'waiting', 'running')
        """
        parameters: tuple[object, ...] = ()
        if session_id is not None:
            query += " AND session_id = ?"
            parameters = (session_id,)
        query += " ORDER BY created_at, id"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [row["id"] for row in rows]

    def prepare_deletion(self, deletion_id: str) -> dict[str, object]:
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                deletion = connection.execute(
                    "SELECT * FROM deletion_operations WHERE id = ?", (deletion_id,),
                ).fetchone()
                if deletion is None:
                    raise OperationNotFound
                if deletion["state"] == "succeeded":
                    connection.commit()
                    return {"ready": False, "state": "succeeded"}
                if deletion["kind"] == "artifact":
                    artifact = connection.execute(
                        "SELECT * FROM artifacts WHERE id = ?", (deletion["artifact_id"],),
                    ).fetchone()
                    if artifact is None or artifact["availability_state"] == "deleted":
                        self._mark_deletion_succeeded(connection, deletion_id, now, "already_deleted")
                        connection.commit()
                        return {"ready": False, "state": "succeeded"}
                    active = connection.execute(
                        """
                        SELECT id FROM processing_runs
                        WHERE candidate_id = ? AND state IN ('queued', 'processing')
                        """,
                        (artifact["candidate_id"],),
                    ).fetchall()
                    if active:
                        blockers = [{"kind": "processing_run", "id": row["id"]} for row in active]
                        self._set_deletion_state(
                            connection, deletion_id, "waiting", "waiting_for_processing",
                            blockers, None, None, now,
                        )
                        connection.commit()
                        return {"ready": False, "state": "waiting"}
                    self._set_deletion_state(
                        connection, deletion_id, "running", "deleting_artifact",
                        [], None, None, now,
                    )
                    connection.commit()
                    return {
                        "ready": True,
                        "kind": "artifact",
                        "artifact_ids": [artifact["id"]],
                        "relative_paths": [artifact["relative_path"]],
                    }

                session_id = deletion["session_id"]
                session = connection.execute(
                    "SELECT * FROM sessions WHERE id = ?", (session_id,),
                ).fetchone()
                if session is None:
                    self._mark_deletion_succeeded(connection, deletion_id, now, "already_deleted")
                    connection.commit()
                    return {"ready": False, "state": "succeeded"}

                operations = connection.execute(
                    """
                    SELECT * FROM operations
                    WHERE (session_id = ? OR target_path IN (?, ?))
                      AND kind IN ('provider_request', 'refinement')
                      AND state IN ('queued', 'running', 'outcome_unknown')
                    """,
                    (
                        session_id,
                        f"/api/v1/sessions/{session_id}/generations",
                        f"/api/v1/sessions/{session_id}/refinement",
                    ),
                ).fetchall()
                provider_blockers: list[dict[str, object]] = []
                waiting_blockers: list[dict[str, object]] = []
                for operation in operations:
                    if operation["state"] == "queued":
                        connection.execute(
                            """
                            UPDATE operations
                            SET state = 'cancelled', stage = 'cancelled_for_deletion',
                                cancellation_requested = 1, operation_version = operation_version + 1,
                                error_code = 'session_deleting',
                                error_message = 'The session was deleted before provider handoff.',
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (now, operation["id"]),
                        )
                        connection.execute(
                            """
                            UPDATE generations
                            SET state = 'cancelled', error_code = 'session_deleting',
                                error_message = 'The session is being deleted.', updated_at = ?
                            WHERE operation_id = ? AND state IN ('generating', 'processing')
                            """,
                            (now, operation["id"]),
                        )
                        connection.execute(
                            """
                            UPDATE candidates
                            SET state = 'cancelled', error_code = 'session_deleting',
                                error_message = 'The session is being deleted.', updated_at = ?
                            WHERE generation_id IN (
                                SELECT id FROM generations WHERE operation_id = ?
                            ) AND state = 'pending'
                            """,
                            (now, operation["id"]),
                        )
                    elif operation["state"] == "outcome_unknown":
                        provider_blockers.append({
                            "kind": "provider_operation",
                            "id": operation["id"],
                            "state": "outcome_unknown",
                        })
                    else:
                        connection.execute(
                            """
                            UPDATE operations
                            SET cancellation_requested = 1,
                                operation_version = operation_version + 1, updated_at = ?
                            WHERE id = ? AND cancellation_requested = 0
                            """,
                            (now, operation["id"]),
                        )
                        waiting_blockers.append({
                            "kind": "provider_operation",
                            "id": operation["id"],
                            "state": "running",
                        })

                active_runs = connection.execute(
                    """
                    SELECT r.id, r.state FROM processing_runs r
                    JOIN generations g ON g.id = r.generation_id
                    WHERE g.session_id = ? AND r.state IN ('queued', 'processing')
                    """,
                    (session_id,),
                ).fetchall()
                for run in active_runs:
                    if run["state"] == "queued":
                        connection.execute(
                            """
                            UPDATE processing_runs
                            SET state = 'cancelled', stage = 'cancelled_for_deletion',
                                error_code = 'session_deleting',
                                error_message = 'The session is being deleted.', updated_at = ?
                            WHERE id = ?
                            """,
                            (now, run["id"]),
                        )
                        connection.execute(
                            """
                            UPDATE candidates SET state = 'cancelled',
                                error_code = 'session_deleting',
                                error_message = 'The session is being deleted.', updated_at = ?
                            WHERE id = (SELECT candidate_id FROM processing_runs WHERE id = ?)
                            """,
                            (now, run["id"]),
                        )
                    else:
                        connection.execute(
                            """
                            UPDATE processing_runs SET cancel_requested = 1, updated_at = ?
                            WHERE id = ? AND cancel_requested = 0
                            """,
                            (now, run["id"]),
                        )
                        waiting_blockers.append({"kind": "processing_run", "id": run["id"], "state": "processing"})

                if provider_blockers:
                    self._set_deletion_state(
                        connection, deletion_id, "blocked", "provider_outcome_unknown",
                        provider_blockers, "provider_outcome_unknown",
                        "Deletion is blocked until every uncertain provider outcome is resolved.",
                        now,
                    )
                    connection.commit()
                    return {"ready": False, "state": "blocked"}
                if waiting_blockers:
                    self._set_deletion_state(
                        connection, deletion_id, "waiting", "waiting_for_active_work",
                        waiting_blockers, None, None, now,
                    )
                    connection.commit()
                    return {"ready": False, "state": "waiting"}

                artifacts = connection.execute(
                    "SELECT id, relative_path FROM artifacts WHERE session_id = ?",
                    (session_id,),
                ).fetchall()
                self._set_deletion_state(
                    connection, deletion_id, "running", "deleting_session_artifacts",
                    [], None, None, now,
                )
                connection.commit()
                return {
                    "ready": True,
                    "kind": "session",
                    "session_id": session_id,
                    "artifact_ids": [row["id"] for row in artifacts],
                    "relative_paths": [row["relative_path"] for row in artifacts],
                }
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _set_deletion_state(
        connection: sqlite3.Connection,
        deletion_id: str,
        state: str,
        stage: str,
        blockers: list[dict[str, object]],
        error_code: str | None,
        error_message: str | None,
        now: str,
    ) -> None:
        connection.execute(
            """
            UPDATE deletion_operations
            SET state = ?, stage = ?, blockers_json = ?, error_code = ?,
                error_message = ?, operation_version = operation_version + 1, updated_at = ?
            WHERE id = ?
            """,
            (state, stage, canonical_json(blockers), error_code, error_message, now, deletion_id),
        )

    @staticmethod
    def _mark_deletion_succeeded(
        connection: sqlite3.Connection,
        deletion_id: str,
        now: str,
        stage: str,
    ) -> None:
        connection.execute(
            """
            UPDATE deletion_operations
            SET state = 'succeeded', stage = ?, blockers_json = '[]',
                error_code = NULL, error_message = NULL,
                operation_version = operation_version + 1, updated_at = ?
            WHERE id = ?
            """,
            (stage, now, deletion_id),
        )

    def artifact_paths_are_referenced(
        self,
        relative_paths: list[str],
        excluded_artifact_ids: list[str],
    ) -> set[str]:
        if not relative_paths:
            return set()
        placeholders = ",".join("?" for _ in excluded_artifact_ids)
        excluded = f" AND id NOT IN ({placeholders})" if excluded_artifact_ids else ""
        query = f"""
            SELECT DISTINCT relative_path FROM artifacts
            WHERE relative_path IN ({",".join("?" for _ in relative_paths)}){excluded}
        """
        parameters: tuple[object, ...] = tuple(relative_paths) + tuple(excluded_artifact_ids)
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return {row["relative_path"] for row in rows}

    def fail_deletion(self, deletion_id: str, error_code: str, error_message: str) -> None:
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                deletion = connection.execute(
                    "SELECT kind, artifact_id FROM deletion_operations WHERE id = ?",
                    (deletion_id,),
                ).fetchone()
                if deletion is None:
                    raise OperationNotFound
                self._set_deletion_state(
                    connection, deletion_id, "failed", "failed", [],
                    error_code, error_message, now,
                )
                if deletion["kind"] == "artifact":
                    connection.execute(
                        """
                        UPDATE artifacts SET availability_state = 'available'
                        WHERE id = ? AND availability_state = 'deleting'
                        """,
                        (deletion["artifact_id"],),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def finalize_deletion(
        self,
        deletion_id: str,
        artifact_ids: list[str],
    ) -> None:
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                deletion = connection.execute(
                    "SELECT * FROM deletion_operations WHERE id = ?", (deletion_id,),
                ).fetchone()
                if deletion is None:
                    raise OperationNotFound
                if deletion["kind"] == "artifact":
                    artifact = connection.execute(
                        "SELECT session_id FROM artifacts WHERE id = ?",
                        (deletion["artifact_id"],),
                    ).fetchone()
                    if artifact is not None:
                        connection.execute(
                            "UPDATE candidates SET raw_artifact_id = NULL WHERE raw_artifact_id = ?",
                            (deletion["artifact_id"],),
                        )
                        connection.execute(
                            "DELETE FROM artifacts WHERE id = ?",
                            (deletion["artifact_id"],),
                        )
                        connection.execute(
                            """
                            INSERT OR REPLACE INTO deleted_resources
                                (kind, resource_id, deletion_operation_id, deleted_at)
                            VALUES ('artifact', ?, ?, ?)
                            """,
                            (deletion["artifact_id"], deletion_id, now),
                        )
                        connection.execute(
                            """
                            UPDATE idempotency_records
                            SET response_status = 410, response_json = '{}'
                            WHERE instr(response_json, ?) > 0
                              AND target_path != ?
                            """,
                            (
                                deletion["artifact_id"],
                                f"/api/v1/artifacts/{deletion['artifact_id']}",
                            ),
                        )
                        self._bump_session_version(connection, artifact["session_id"], now)
                    self._mark_deletion_succeeded(connection, deletion_id, now, "deleted")
                    connection.commit()
                    return

                session_id = deletion["session_id"]
                session = connection.execute(
                    "SELECT deletion_state FROM sessions WHERE id = ?", (session_id,),
                ).fetchone()
                if session is None:
                    self._mark_deletion_succeeded(connection, deletion_id, now, "already_deleted")
                    connection.commit()
                    return
                unresolved = connection.execute(
                    """
                    SELECT id, state FROM operations
                    WHERE (session_id = ? OR target_path IN (?, ?))
                      AND kind IN ('provider_request', 'refinement')
                      AND state IN ('queued', 'running', 'outcome_unknown')
                    """,
                    (
                        session_id,
                        f"/api/v1/sessions/{session_id}/generations",
                        f"/api/v1/sessions/{session_id}/refinement",
                    ),
                ).fetchall()
                active_runs = connection.execute(
                    """
                    SELECT r.id FROM processing_runs r
                    JOIN generations g ON g.id = r.generation_id
                    WHERE g.session_id = ? AND r.state IN ('queued', 'processing')
                    """,
                    (session_id,),
                ).fetchall()
                if unresolved or active_runs or session["deletion_state"] != "requested":
                    connection.rollback()
                    return self.prepare_deletion(deletion_id)
                children = {
                    "session": [session_id],
                    "artifact": artifact_ids,
                    "generation": [],
                    "candidate": [],
                    "processing_run": [],
                    "reference": [],
                }
                children["reference"] = [
                    row["id"] for row in connection.execute(
                        "SELECT id FROM session_references WHERE session_id = ?", (session_id,),
                    )
                ]
                generations = connection.execute(
                    "SELECT id FROM generations WHERE session_id = ?", (session_id,),
                ).fetchall()
                children["generation"] = [row["id"] for row in generations]
                candidates = connection.execute(
                    """
                    SELECT c.id FROM candidates c
                    JOIN generations g ON g.id = c.generation_id
                    WHERE g.session_id = ?
                    """,
                    (session_id,),
                ).fetchall()
                children["candidate"] = [row["id"] for row in candidates]
                runs = connection.execute(
                    """
                    SELECT r.id FROM processing_runs r
                    JOIN generations g ON g.id = r.generation_id
                    WHERE g.session_id = ?
                    """,
                    (session_id,),
                ).fetchall()
                children["processing_run"] = [row["id"] for row in runs]
                connection.execute(
                    """
                    UPDATE idempotency_records
                    SET response_status = 410, response_json = '{}'
                    WHERE (
                        instr(response_json, ?) > 0
                        OR instr(target_path, ?) > 0
                        OR operation_id IN (
                            SELECT id FROM operations WHERE session_id = ?
                        )
                    ) AND target_path != ?
                    """,
                    (
                        session_id,
                        session_id,
                        session_id,
                        f"/api/v1/sessions/{session_id}",
                    ),
                )
                connection.executemany(
                    """
                    INSERT OR REPLACE INTO deleted_resources
                        (kind, resource_id, deletion_operation_id, deleted_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (kind, resource_id, deletion_id, now)
                        for kind, resource_ids in children.items()
                        for resource_id in resource_ids
                    ],
                )
                connection.execute(
                    """
                    DELETE FROM artifacts WHERE session_id = ?
                    """,
                    (session_id,),
                )
                connection.execute(
                    """
                    DELETE FROM processing_runs WHERE generation_id IN (
                        SELECT id FROM generations WHERE session_id = ?
                    )
                    """,
                    (session_id,),
                )
                connection.execute(
                    """
                    DELETE FROM candidates WHERE generation_id IN (
                        SELECT id FROM generations WHERE session_id = ?
                    )
                    """,
                    (session_id,),
                )
                connection.execute(
                    """
                    DELETE FROM generation_references WHERE generation_id IN (
                        SELECT id FROM generations WHERE session_id = ?
                    )
                    """,
                    (session_id,),
                )
                connection.execute("DELETE FROM session_references WHERE session_id = ?", (session_id,))
                connection.execute(
                    """
                    DELETE FROM reference_images
                    WHERE NOT EXISTS (
                        SELECT 1 FROM session_references r
                        WHERE r.image_sha256 = reference_images.sha256
                    ) AND NOT EXISTS (
                        SELECT 1 FROM generation_references g
                        WHERE g.image_sha256 = reference_images.sha256
                    )
                    """
                )
                connection.execute("DELETE FROM generations WHERE session_id = ?", (session_id,))
                connection.execute("DELETE FROM brief_revisions WHERE session_id = ?", (session_id,))
                connection.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
                self._mark_deletion_succeeded(connection, deletion_id, now, "deleted")
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def resolve_unknown_operation(
        self,
        connection: sqlite3.Connection,
        operation_id: str,
        expected_version: int,
        outcome: str,
    ) -> dict[str, object]:
        operation = connection.execute(
            "SELECT * FROM operations WHERE id = ?", (operation_id,),
        ).fetchone()
        if operation is None:
            raise OperationNotFound
        if operation["operation_version"] != expected_version:
            raise StaleOperation
        if operation["state"] != "outcome_unknown":
            raise ProviderOutcomeNotUnknown
        if outcome not in {"completed", "not_executed"}:
            raise ValueError("Invalid provider outcome resolution.")
        now = _timestamp(_utc_now())
        state = "failed" if outcome == "completed" else "cancelled"
        stage = "provider_completed_result_unavailable" if outcome == "completed" else "provider_confirmed_not_executed"
        error_code = "provider_result_unavailable" if outcome == "completed" else "provider_not_executed"
        error_message = (
            "The provider confirmed completion, but the result was not recoverable."
            if outcome == "completed"
            else "The provider confirmed that the request was not executed."
        )
        connection.execute(
            """
            UPDATE operations
            SET state = ?, stage = ?, error_code = ?, error_message = ?,
                operation_version = operation_version + 1, updated_at = ?
            WHERE id = ?
            """,
            (state, stage, error_code, error_message, now, operation_id),
        )
        generation = connection.execute(
            "SELECT id, session_id FROM generations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if generation is not None:
            generation_state = "failed" if outcome == "completed" else "cancelled"
            connection.execute(
                """
                UPDATE generations SET state = ?, error_code = ?, error_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (generation_state, error_code, error_message, now, generation["id"]),
            )
            terminal_candidate_state = "failed" if outcome == "completed" else "cancelled"
            connection.execute(
                """
                UPDATE candidates SET state = ?, error_code = ?, error_message = ?, updated_at = ?
                WHERE generation_id = ? AND state = 'pending'
                """,
                (terminal_candidate_state, error_code, error_message, now, generation["id"]),
            )
            self._bump_session_version(connection, generation["session_id"], now)
        connection.execute(
            """
            UPDATE deletion_operations
            SET state = 'queued', stage = 'provider_outcome_resolved',
                blockers_json = '[]', error_code = NULL, error_message = NULL,
                operation_version = operation_version + 1, updated_at = ?
            WHERE state = 'blocked' AND blockers_json LIKE ?
            """,
            (now, f'%"{operation_id}"%'),
        )
        return self._operation_snapshot(
            connection.execute("SELECT * FROM operations WHERE id = ?", (operation_id,)).fetchone(),
        )

    def schedule_retention_deletions(self, retention: timedelta = timedelta(days=30)) -> list[str]:
        cutoff = _timestamp(_utc_now() - retention)
        now = _timestamp(_utc_now())
        scheduled: list[str] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                expired_sessions = connection.execute(
                    """
                    SELECT s.id FROM sessions s
                    WHERE s.deletion_state = 'active' AND s.updated_at <= ?
                      AND NOT EXISTS (
                        SELECT 1 FROM operations o WHERE
                          (o.session_id = s.id OR o.target_path IN (
                            '/api/v1/sessions/' || s.id || '/generations',
                            '/api/v1/sessions/' || s.id || '/refinement'
                          )) AND o.kind IN ('provider_request', 'refinement')
                          AND o.state IN ('queued', 'running', 'outcome_unknown')
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM processing_runs r
                        JOIN generations g ON g.id = r.generation_id
                        WHERE g.session_id = s.id AND r.state IN ('queued', 'processing')
                      )
                    """,
                    (cutoff,),
                ).fetchall()
                for session in expired_sessions:
                    deletion_id = f"del_{uuid.uuid4().hex}"
                    connection.execute(
                        """
                        INSERT INTO deletion_operations (
                            id, kind, session_id, state, stage, created_at, updated_at
                        ) VALUES (?, 'session', ?, 'queued', 'retention_expired', ?, ?)
                        """,
                        (deletion_id, session["id"], now, now),
                    )
                    connection.execute(
                        """
                        UPDATE sessions SET deletion_state = 'requested',
                            deletion_operation_id = ?, session_version = session_version + 1,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (deletion_id, now, session["id"]),
                    )
                    scheduled.append(deletion_id)

                expired_artifacts = connection.execute(
                    """
                    SELECT a.id, a.session_id FROM artifacts a
                    JOIN sessions s ON s.id = a.session_id
                    WHERE a.created_at <= ? AND a.availability_state NOT IN ('deleted', 'deleting')
                      AND s.deletion_state = 'active'
                      AND NOT EXISTS (
                        SELECT 1 FROM operations o WHERE
                          (o.session_id = s.id OR o.target_path IN (
                            '/api/v1/sessions/' || s.id || '/generations',
                            '/api/v1/sessions/' || s.id || '/refinement'
                          )) AND o.kind IN ('provider_request', 'refinement')
                          AND o.state IN ('queued', 'running', 'outcome_unknown')
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM processing_runs r
                        JOIN generations g ON g.id = r.generation_id
                        WHERE g.session_id = s.id AND r.state IN ('queued', 'processing')
                      )
                    """,
                    (cutoff,),
                ).fetchall()
                for artifact in expired_artifacts:
                    deletion_id = f"del_{uuid.uuid4().hex}"
                    connection.execute(
                        """
                        INSERT INTO deletion_operations (
                            id, kind, session_id, artifact_id, state, stage, created_at, updated_at
                        ) VALUES (?, 'artifact', ?, ?, 'queued', 'retention_expired', ?, ?)
                        """,
                        (deletion_id, artifact["session_id"], artifact["id"], now, now),
                    )
                    connection.execute(
                        "UPDATE artifacts SET availability_state = 'deleting' WHERE id = ?",
                        (artifact["id"],),
                    )
                    scheduled.append(deletion_id)

                connection.execute(
                    """
                    UPDATE idempotency_records
                    SET response_json = '{}', response_status = 410
                    WHERE expires_at <= ? AND response_json != '{}'
                      AND (operation_id IS NULL OR NOT EXISTS (
                        SELECT 1 FROM operations o WHERE o.id = operation_id
                          AND o.state IN ('queued', 'running', 'outcome_unknown')
                      ))
                    """,
                    (now,),
                )
                connection.execute(
                    """
                    DELETE FROM deleted_resources
                    WHERE deleted_at <= ?
                    """,
                    (cutoff,),
                )
                connection.execute(
                    """
                    DELETE FROM operations
                    WHERE state IN ('succeeded', 'failed', 'cancelled')
                      AND updated_at <= ?
                      AND id NOT IN (
                        SELECT operation_id FROM idempotency_records WHERE expires_at > ?
                          AND operation_id IS NOT NULL
                      )
                    """,
                    (cutoff, now),
                )
                connection.execute(
                    """
                    DELETE FROM deletion_operations
                    WHERE state IN ('succeeded', 'failed') AND updated_at <= ?
                    """,
                    (cutoff,),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return scheduled

    def referenced_artifact_paths(self) -> set[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT relative_path FROM artifacts",
            ).fetchall()
        return {row["relative_path"] for row in rows}

    def is_session_deleting(self, session_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT deletion_state FROM sessions WHERE id = ?", (session_id,),
            ).fetchone()
        return row is None or row["deletion_state"] != "active"
