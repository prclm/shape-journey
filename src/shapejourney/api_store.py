from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Callable, Iterator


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


class GenerationStateConflict(Exception):
    pass


class OperationNotFound(Exception):
    pass


class OperationStateConflict(Exception):
    pass


class StaleOperation(Exception):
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
                """
            )
            idempotency_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(idempotency_records)")
            }
            if "operation_id" not in idempotency_columns:
                connection.execute("ALTER TABLE idempotency_records ADD COLUMN operation_id TEXT")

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

    def begin_provider_handoff(self, operation_id: str) -> bool:
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT state, cancellation_requested FROM operations WHERE id = ?",
                    (operation_id,),
                ).fetchone()
                if row is None:
                    raise OperationNotFound
                if row["state"] != "queued":
                    connection.commit()
                    return False
                if row["cancellation_requested"]:
                    connection.execute(
                        """
                        UPDATE operations
                        SET state = 'cancelled', stage = 'cancelled_before_handoff',
                            provider_handoff_started = 0, operation_version = operation_version + 1,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, operation_id),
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
        }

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
                "status": "found",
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
                result["status"] = "unknown"
                result["uncertain"] = True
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
        return {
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
