from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import uuid

from fastapi import FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .api_store import (
    IdempotencyConflict,
    IdempotencyExpired,
    OperationNotFound,
    OperationStateConflict,
    SQLiteStore,
    StaleOperation,
    StoredResponse,
    canonical_json,
)
from .brief import Constraints, DesignBrief, validate_brief


class APIError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message


class RequestBodyLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return

        content_length = next(
            (value for name, value in scope.get("headers", []) if name.lower() == b"content-length"),
            None,
        )
        if content_length is not None:
            try:
                if int(content_length) > self.max_bytes:
                    await self._reject(send)
                    return
            except ValueError:
                await self._reject(send)
                return

        chunks = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(chunks) + len(chunk) > self.max_bytes:
                await self._reject(send)
                return
            chunks.extend(chunk)
            if not message.get("more_body", False):
                break

        body = bytes(chunks)
        replayed = False

        async def replay_body() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_body, send)

    async def _reject(self, send: Send) -> None:
        body = b'{"error":{"code":"request_too_large","message":"Request body exceeds 1048576 bytes."}}'
        await send({
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _fingerprint(method: str, target: str, body: object, if_match: str | None = None) -> str:
    value = {"method": method, "target": target, "body": body, "if_match": if_match}
    try:
        serialized = canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise APIError(422, "invalid_request", "The request contains values that cannot be stored.") from exc
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _required_idempotency_key(value: str | None) -> str:
    if value is None or not value.strip():
        raise APIError(400, "idempotency_key_required", "Provide an Idempotency-Key header.")
    key = value.strip()
    if len(key) > 200:
        raise APIError(400, "invalid_idempotency_key", "Idempotency-Key must be at most 200 characters.")
    return key


def _required_match(value: str | None, prefix: str) -> int:
    if value is None:
        raise APIError(428, "precondition_required", "Provide an If-Match header.")
    match = re.fullmatch(rf'"{re.escape(prefix)}-(\d+)"', value.strip())
    if match is None:
        raise APIError(400, "invalid_precondition", f'If-Match must be formatted as "{prefix}-N".')
    return int(match.group(1))


def _json_object(value: object, name: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise APIError(422, "invalid_request", f"{name} must be an object.")
    return value


def _validate_idea(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise APIError(422, "invalid_idea", "idea must be a non-empty string.")
    idea = value.strip()
    if len(idea) > 4000:
        raise APIError(422, "idea_too_long", "idea must be at most 4000 characters.")
    return idea


def _validate_dimensions(width: object, height: object) -> tuple[float, float]:
    dimensions: list[float] = []
    for name, value in (("width_mm", width), ("height_mm", height)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise APIError(422, "invalid_dimensions", f"{name} must be a finite positive number.")
        try:
            number = float(value)
        except (OverflowError, ValueError) as exc:
            raise APIError(422, "invalid_dimensions", f"{name} must be a finite positive number.") from exc
        if not math.isfinite(number) or number <= 0 or number > 1000:
            raise APIError(422, "invalid_dimensions", f"{name} must be greater than 0 and at most 1000.")
        dimensions.append(number)
    return dimensions[0], dimensions[1]


def _new_brief(idea: str, width: float, height: float) -> DesignBrief:
    return DesignBrief(
        subject=idea,
        characteristic_features=[],
        pose_description="",
        style="",
        constraints=Constraints(width_mm=width, height_mm=height),
        refinement={
            "completed": False,
            "user_approved": False,
            "original_idea": idea,
            "history": [],
        },
    )


def _brief_from_dict(value: object) -> DesignBrief:
    data = _json_object(value, "brief")
    allowed = {
        "subject",
        "characteristic_features",
        "pose_description",
        "style",
        "constraints",
        "refinement",
    }
    unexpected = set(data) - allowed
    if unexpected:
        raise APIError(422, "invalid_brief", f"Unexpected brief field: {sorted(unexpected)[0]}.")
    try:
        constraints = Constraints(**_json_object(data.get("constraints"), "brief.constraints"))
        _validate_dimensions(constraints.width_mm, constraints.height_mm)
        refinement = _json_object(data.get("refinement", {}), "brief.refinement")
        brief = DesignBrief(
            subject=data.get("subject"),
            characteristic_features=data.get("characteristic_features"),
            pose_description=data.get("pose_description"),
            style=data.get("style"),
            constraints=constraints,
            refinement=refinement,
        )
        validate_brief(brief, require_approval=False)
        return brief
    except (TypeError, ValueError) as exc:
        raise APIError(422, "invalid_brief", str(exc)) from exc


def _apply_changes(current: dict[str, object], value: object) -> DesignBrief:
    changes = _json_object(value, "changes")
    if not changes:
        raise APIError(422, "empty_brief_change", "At least one brief field must change.")
    allowed = {"subject", "characteristic_features", "pose_description", "style", "constraints"}
    unexpected = set(changes) - allowed
    if unexpected:
        raise APIError(422, "invalid_brief_change", f"Brief field cannot be changed: {sorted(unexpected)[0]}.")

    merged = dict(current)
    for key in ("subject", "characteristic_features", "pose_description", "style"):
        if key in changes:
            merged[key] = changes[key]
    if "constraints" in changes:
        constraint_changes = _json_object(changes["constraints"], "changes.constraints")
        allowed_constraints = {
            "width_mm",
            "height_mm",
            "single_color",
            "connected_silhouette",
            "internal_cutouts",
        }
        unexpected_constraints = set(constraint_changes) - allowed_constraints
        if unexpected_constraints:
            raise APIError(
                422,
                "invalid_brief_change",
                f"Constraint cannot be changed: {sorted(unexpected_constraints)[0]}.",
            )
        constraints = dict(merged["constraints"])
        constraints.update(constraint_changes)
        merged["constraints"] = constraints
    refinement = dict(merged.get("refinement", {}))
    refinement["user_approved"] = False
    merged["refinement"] = refinement
    return _brief_from_dict(merged)


def _set_etag(response: Response, prefix: str, version: int) -> None:
    response.headers["ETag"] = f'"{prefix}-{version}"'
    response.headers["Cache-Control"] = "no-store"


def create_app(store: SQLiteStore | None = None) -> FastAPI:
    if store is None:
        data_dir = Path(os.environ.get(
            "SHAPEJOURNEY_DATA_DIR",
            str(Path.home() / ".local" / "share" / "shapejourney"),
        ))
        store = SQLiteStore(data_dir / "api.sqlite3")

    app = FastAPI(
        title="Shape Journey API",
        version="1.0.0",
        description="Private API for Shape Journey sessions and immutable brief revisions.",
    )
    app.add_middleware(RequestBodyLimitMiddleware, max_bytes=1_048_576)
    app.state.store = store

    @app.exception_handler(APIError)
    async def handle_api_error(_: Request, exc: APIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(IdempotencyConflict)
    async def handle_idempotency_conflict(_: Request, __: IdempotencyConflict) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "idempotency_conflict",
                    "message": "This Idempotency-Key was already used for a different request.",
                }
            },
        )

    @app.exception_handler(IdempotencyExpired)
    async def handle_idempotency_expired(_: Request, __: IdempotencyExpired) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "idempotency_expired",
                    "message": "The request record expired; do not retry it automatically.",
                }
            },
        )

    @app.exception_handler(OperationNotFound)
    async def handle_operation_not_found(_: Request, __: OperationNotFound) -> JSONResponse:
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "operation_not_found", "message": "The operation does not exist."}},
        )

    @app.exception_handler(OperationStateConflict)
    async def handle_operation_state_conflict(_: Request, __: OperationStateConflict) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "operation_not_cancellable",
                    "message": "The operation is terminal and cannot be cancelled.",
                }
            },
        )

    @app.exception_handler(StaleOperation)
    async def handle_stale_operation(_: Request, __: StaleOperation) -> JSONResponse:
        return JSONResponse(
            status_code=412,
            content={"error": {"code": "precondition_failed", "message": "The operation snapshot is stale."}},
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "invalid_request",
                    "message": "The request does not match the API schema.",
                    "details": exc.errors(),
                }
            },
        )

    @app.get("/api/v1/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/v1/sessions")
    def create_session(
        body: dict[str, object],
        response: Response,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        key = _required_idempotency_key(idempotency_key)
        unexpected = set(body) - {"idea", "width_mm", "height_mm"}
        if unexpected:
            raise APIError(422, "invalid_request", f"Unexpected field: {sorted(unexpected)[0]}.")
        idea = _validate_idea(body.get("idea"))
        width, height = _validate_dimensions(body.get("width_mm", 120), body.get("height_mm", 100))
        brief = _new_brief(idea, width, height)
        session_id = f"ses_{uuid.uuid4().hex}"
        target = "/api/v1/sessions"
        fingerprint = _fingerprint("POST", target, body)

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            now = _now()
            connection.execute(
                """
                INSERT INTO sessions (id, idea, current_revision, session_version, created_at, updated_at)
                VALUES (?, ?, 1, 1, ?, ?)
                """,
                (session_id, idea, now, now),
            )
            connection.execute(
                """
                INSERT INTO brief_revisions (
                    session_id, revision, brief_json, approval_state, approved_at,
                    work_title_json, created_at
                ) VALUES (?, 1, ?, 'not_approved', NULL, ?, ?)
                """,
                (
                    session_id,
                    canonical_json(brief.to_dict()),
                    canonical_json({"state": "unavailable", "reason": "not_generated"}),
                    now,
                ),
            )
            snapshot = store.session_snapshot(connection, session_id)
            assert snapshot is not None
            return StoredResponse(201, snapshot)

        result, _ = store.execute_idempotently(key, "POST", target, fingerprint, mutation)
        _set_etag(response, "session", int(result.body["session_version"]))
        return JSONResponse(status_code=result.status_code, content=result.body, headers=response.headers)

    @app.get("/api/v1/sessions/{session_id}")
    def get_session(session_id: str, response: Response) -> dict[str, object]:
        snapshot = store.get_session(session_id)
        if snapshot is None:
            raise APIError(404, "session_not_found", "The session does not exist.")
        _set_etag(response, "session", int(snapshot["session_version"]))
        return snapshot

    @app.get("/api/v1/sessions/{session_id}/brief-revisions/{revision}")
    def get_brief_revision(
        session_id: str, revision: int, response: Response,
    ) -> dict[str, object]:
        result = store.get_brief_revision(session_id, revision)
        if result is None:
            raise APIError(404, "brief_revision_not_found", "The brief revision does not exist.")
        _set_etag(response, "session", int(result["session_version"]))
        response.headers["Cache-Control"] = "no-store"
        return result

    @app.patch("/api/v1/sessions/{session_id}/brief")
    def patch_brief(
        session_id: str,
        body: dict[str, object],
        response: Response,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        key = _required_idempotency_key(idempotency_key)
        expected_version = _required_match(if_match, "session")
        if set(body) != {"changes"}:
            raise APIError(422, "invalid_request", "The request must contain only a changes object.")
        target = f"/api/v1/sessions/{session_id}/brief"
        fingerprint = _fingerprint("PATCH", target, body, if_match)

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            session = connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,),
            ).fetchone()
            if session is None:
                raise APIError(404, "session_not_found", "The session does not exist.")
            if session["session_version"] != expected_version:
                raise APIError(412, "precondition_failed", "The session snapshot is stale.")
            current = connection.execute(
                """
                SELECT * FROM brief_revisions
                WHERE session_id = ? AND revision = ?
                """,
                (session_id, session["current_revision"]),
            ).fetchone()
            current_brief = json.loads(current["brief_json"])
            brief = _apply_changes(current_brief, body["changes"])
            revision = session["current_revision"] + 1
            session_version = session["session_version"] + 1
            now = _now()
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
                    canonical_json(brief.to_dict()),
                    canonical_json({"state": "unavailable", "reason": "not_generated"}),
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE sessions SET current_revision = ?, session_version = ?, updated_at = ?
                WHERE id = ?
                """,
                (revision, session_version, now, session_id),
            )
            snapshot = store.session_snapshot(connection, session_id)
            assert snapshot is not None
            return StoredResponse(200, snapshot)

        result, _ = store.execute_idempotently(key, "PATCH", target, fingerprint, mutation)
        _set_etag(response, "session", int(result.body["session_version"]))
        return JSONResponse(status_code=result.status_code, content=result.body, headers=response.headers)

    @app.post("/api/v1/sessions/{session_id}/brief-revisions/{revision}/approval")
    def approve_brief_revision(
        session_id: str,
        revision: int,
        body: dict[str, object],
        response: Response,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        key = _required_idempotency_key(idempotency_key)
        expected_version = _required_match(if_match, "session")
        if set(body) != {"decision"} or body.get("decision") not in {"approve", "reject"}:
            raise APIError(422, "invalid_decision", "decision must be either 'approve' or 'reject'.")
        target = f"/api/v1/sessions/{session_id}/brief-revisions/{revision}/approval"
        fingerprint = _fingerprint("POST", target, body, if_match)

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            session = connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,),
            ).fetchone()
            if session is None:
                raise APIError(404, "session_not_found", "The session does not exist.")
            if session["session_version"] != expected_version:
                raise APIError(412, "precondition_failed", "The session snapshot is stale.")
            if session["current_revision"] != revision:
                raise APIError(409, "stale_brief_revision", "Only the current brief revision can be approved.")
            brief_row = connection.execute(
                """
                SELECT * FROM brief_revisions
                WHERE session_id = ? AND revision = ?
                """,
                (session_id, revision),
            ).fetchone()
            if brief_row["approval_state"] != "not_approved":
                raise APIError(
                    409,
                    "approval_already_decided",
                    "This revision already has a final approval decision; create a new revision to change the brief.",
                )
            brief = _brief_from_dict(json.loads(brief_row["brief_json"]))
            decision = body["decision"]
            approved_at = _now() if decision == "approve" else None
            approval_state = "approved" if decision == "approve" else "rejected"
            connection.execute(
                """
                UPDATE brief_revisions
                SET approval_state = ?, approved_at = ?
                WHERE session_id = ? AND revision = ?
                """,
                (approval_state, approved_at, session_id, revision),
            )
            session_version = session["session_version"] + 1
            now = _now()
            connection.execute(
                "UPDATE sessions SET session_version = ?, updated_at = ? WHERE id = ?",
                (session_version, now, session_id),
            )
            result = store.brief_revision_snapshot(connection, session_id, revision)
            assert result is not None
            return StoredResponse(200, result)

        result, _ = store.execute_idempotently(key, "POST", target, fingerprint, mutation)
        _set_etag(response, "session", int(result.body["session_version"]))
        return JSONResponse(status_code=result.status_code, content=result.body, headers=response.headers)

    @app.post("/api/v1/requests/lookup")
    def lookup_request(body: dict[str, object]) -> dict[str, object]:
        if set(body) != {"idempotency_key"} or not isinstance(body.get("idempotency_key"), str):
            raise APIError(422, "invalid_request", "Provide an idempotency_key string.")
        key = _required_idempotency_key(body["idempotency_key"])
        return store.lookup_idempotency(key)

    @app.get("/api/v1/operations/{operation_id}")
    def get_operation(operation_id: str, response: Response) -> dict[str, object]:
        operation = store.get_operation(operation_id)
        if operation is None:
            raise APIError(404, "operation_not_found", "The operation does not exist.")
        _set_etag(response, "operation", int(operation["operation_version"]))
        return operation

    @app.post("/api/v1/operations/{operation_id}/cancellation")
    def cancel_operation(
        operation_id: str,
        body: dict[str, object],
        response: Response,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        key = _required_idempotency_key(idempotency_key)
        expected_version = _required_match(if_match, "operation")
        if body:
            raise APIError(422, "invalid_request", "Cancellation requests do not accept a request body.")
        target = f"/api/v1/operations/{operation_id}/cancellation"
        fingerprint = _fingerprint("POST", target, body, if_match)

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            return StoredResponse(
                202,
                store.request_operation_cancellation(connection, operation_id, expected_version),
                operation_id,
            )

        result, _ = store.execute_idempotently(key, "POST", target, fingerprint, mutation)
        _set_etag(response, "operation", int(result.body["operation_version"]))
        return JSONResponse(status_code=result.status_code, content=result.body, headers=response.headers)

    return app
