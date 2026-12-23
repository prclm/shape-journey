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


class IdempotencyConflict(Exception):
    pass


class IdempotencyExpired(Exception):
    pass


class GenerationStateConflict(Exception):
    pass


class SQLiteStore:
    def __init__(self, database_path: Path, idempotency_retention: timedelta = timedelta(days=30)) -> None:
        self.database_path = database_path
        self.idempotency_retention = idempotency_retention
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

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
                    response_status INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idempotency_expiry_idx
                    ON idempotency_records(expires_at);
                """
            )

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
                    SELECT method, target_path, request_fingerprint, response_status,
                           response_json, expires_at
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
                        key, method, target_path, request_fingerprint,
                        response_status, response_json, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        method,
                        target_path,
                        fingerprint,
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
                SELECT method, target_path, request_fingerprint, response_status,
                       response_json, expires_at
                FROM idempotency_records WHERE key = ?
                """,
                (key,),
            ).fetchone()
        if row is None:
            return {"status": "not_found", "uncertain": False}
        if row["expires_at"] <= _timestamp(_utc_now()):
            return {"status": "unknown", "uncertain": True}
        return {
            "status": "found",
            "method": row["method"],
            "target_path": row["target_path"],
            "request_fingerprint": row["request_fingerprint"],
            "response_status": row["response_status"],
            "response": json.loads(row["response_json"]),
        }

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
