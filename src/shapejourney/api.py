from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import NoReturn
import uuid

from fastapi import BackgroundTasks, Body, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .api_store import (
    ArtifactNotFound,
    CandidateNotReady,
    DeletionConflict,
    GenerationStateConflict,
    ImageProviderUnavailable,
    IdempotencyConflict,
    IdempotencyExpired,
    IdempotencyResourceDeleted,
    OperationNotFound,
    OperationStateConflict,
    ProcessingRunActive,
    ProviderOutcomeNotUnknown,
    RefinementProviderUnavailable,
    RefinementReferenceError,
    RefinementStateConflict,
    SQLiteStore,
    SessionNotFound,
    SessionDeleting,
    StaleOperation,
    StaleSession,
    StoredResponse,
    canonical_json,
)
from .artifact_storage import ArtifactStorage
from .brief import Constraints, DesignBrief, validate_brief
from .generation_service import GenerationService
from .deletion_service import DeletionService
from .providers import ImageProvider, LiteLLMChatProvider, LiteLLMProvider
from .prompt import NEGATIVE_PROMPT, build_prompt
from .reference_images import (
    ReferenceError,
    ReferenceLimits,
    check_reference_quota,
    normalize_image,
    prepare_reference_request,
    reference_capability,
    reference_snapshot,
    remove_unreferenced_images,
    refinement_vision_capability,
)
from .refinement import ChatProvider
from .refinement_service import RefinementService


class APIError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, object] | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


class RequestBodyLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int, upload_max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.upload_max_bytes = upload_max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return

        limit = self.max_bytes
        if scope["method"] == "POST" and re.fullmatch(r"/api/v1/sessions/[^/]+/references", scope["path"]):
            limit = self.upload_max_bytes
        content_length = next(
            (value for name, value in scope.get("headers", []) if name.lower() == b"content-length"),
            None,
        )
        if content_length is not None:
            try:
                if int(content_length) > limit:
                    await self._reject(send, limit)
                    return
            except ValueError:
                await self._reject(send, limit)
                return

        chunks = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(chunks) + len(chunk) > limit:
                await self._reject(send, limit)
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

    async def _reject(self, send: Send, limit: int) -> None:
        body = json.dumps({
            "error": {"code": "request_too_large", "message": f"Request body exceeds {limit} bytes."},
        }).encode("utf-8")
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
    refinement["completed"] = False
    refinement["user_approved"] = False
    refinement.pop("pending_question", None)
    refinement.pop("pending_choices", None)
    merged["refinement"] = refinement
    return _brief_from_dict(merged)


def _set_etag(response: Response, prefix: str, version: int) -> None:
    response.headers["ETag"] = f'"{prefix}-{version}"'
    response.headers["Cache-Control"] = "no-store"


def _litellm_reference_settings() -> tuple[bool, int, int]:
    enabled = os.environ.get("SHAPEJOURNEY_LITELLM_REFERENCE_EDITS", "false").strip().lower()
    if enabled not in {"true", "false"}:
        raise ValueError("SHAPEJOURNEY_LITELLM_REFERENCE_EDITS must be true or false.")
    counts = []
    for name, maximum in (
        ("SHAPEJOURNEY_LITELLM_REFERENCE_MAX_COUNT", 256),
        ("SHAPEJOURNEY_LITELLM_REFERENCE_MAX_CANDIDATES", 3),
    ):
        value = os.environ.get(name, "1")
        if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= maximum:
            raise ValueError(f"{name} must be an integer from 1 to {maximum}.")
        counts.append(int(value))
    return enabled == "true", counts[0], counts[1]


def _configured_image_provider() -> ImageProvider:
    base_url = os.environ.get("LITELLM_BASE_URL", "").strip()
    api_key = os.environ.get("LITELLM_API_KEY", "").strip()
    model = os.environ.get("LITELLM_IMAGE_MODEL", "").strip()
    if not base_url or not api_key or not model:
        raise APIError(
            503,
            "image_provider_unavailable",
            "Image generation is not configured for this service.",
        )
    if (
        api_key == "replace-me"
        or model == "your-image-model"
        or any("${" in value for value in (base_url, api_key, model))
    ):
        raise APIError(
            503,
            "image_provider_unavailable",
            "The image provider configuration contains unresolved placeholders.",
        )
    try:
        enabled, max_count, max_candidates = _litellm_reference_settings()
        return LiteLLMProvider(
            base_url, api_key, model,
            reference_edits_enabled=enabled,
            reference_max_count=max_count,
            reference_max_candidates=max_candidates,
        )
    except ValueError as exc:
        raise APIError(
            503,
            "image_provider_unavailable",
            "The configured image provider is invalid.",
        ) from exc


def _configured_refinement_provider() -> tuple[ChatProvider, str]:
    base_url = os.environ.get("LITELLM_BASE_URL", "").strip()
    api_key = os.environ.get("LITELLM_API_KEY", "").strip()
    model = os.environ.get("LITELLM_REFINEMENT_MODEL", "").strip()
    if not base_url or not api_key or not model:
        raise APIError(
            503,
            "refinement_provider_unavailable",
            "Refinement is not configured for this service.",
        )
    try:
        return LiteLLMChatProvider(base_url, api_key, model), model
    except ValueError as exc:
        raise APIError(
            503,
            "refinement_provider_unavailable",
            "The configured refinement provider is invalid.",
        ) from exc


def _positive_processing_setting(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise APIError(422, "invalid_processing_settings", f"{name} must be a finite positive number.")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise APIError(
            422,
            "invalid_processing_settings",
            f"{name} must be a finite positive number.",
        ) from exc
    if not math.isfinite(number) or number <= 0 or number > 1000:
        raise APIError(422, "invalid_processing_settings", f"{name} must be greater than 0 and at most 1000.")
    return number


def create_app(
    store: SQLiteStore | None = None,
    image_provider: ImageProvider | None = None,
    artifact_storage: ArtifactStorage | None = None,
    chat_provider: ChatProvider | None = None,
) -> FastAPI:
    reference_limits = ReferenceLimits.from_environment()
    _litellm_reference_settings()
    if store is None:
        data_dir = Path(os.environ.get(
            "SHAPEJOURNEY_DATA_DIR",
            str(Path.home() / ".local" / "share" / "shapejourney"),
        ))
        store = SQLiteStore(data_dir / "api.sqlite3")
    artifact_storage = artifact_storage or ArtifactStorage(store.database_path.parent / "artifacts")
    deletion_service = DeletionService(store, artifact_storage)

    async def maintenance_loop() -> None:
        while True:
            await asyncio.sleep(24 * 60 * 60)
            await asyncio.to_thread(deletion_service.run_maintenance)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await asyncio.to_thread(deletion_service.run_maintenance)
        task = asyncio.create_task(maintenance_loop())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app = FastAPI(
        title="Shape Journey API",
        version="1.0.0",
        description="Private API for Shape Journey sessions and immutable brief revisions.",
        lifespan=lifespan,
    )
    app.add_middleware(
        RequestBodyLimitMiddleware, max_bytes=1_048_576, upload_max_bytes=reference_limits.upload_bytes,
    )
    app.state.store = store
    app.state.artifact_storage = artifact_storage
    app.state.deletion_service = deletion_service
    app.state.image_provider = image_provider
    app.state.chat_provider = chat_provider

    @app.exception_handler(ReferenceError)
    async def handle_reference_error(_: Request, exc: ReferenceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={
            "error": {"code": exc.code, "message": exc.message},
        })

    @app.exception_handler(RefinementReferenceError)
    async def handle_refinement_reference_error(_: Request, exc: RefinementReferenceError) -> JSONResponse:
        return JSONResponse(status_code=exc.args[0], content={
            "error": {"code": exc.args[1], "message": exc.args[2]},
        })

    @app.exception_handler(APIError)
    async def handle_api_error(_: Request, exc: APIError) -> JSONResponse:
        error: dict[str, object] = {"code": exc.code, "message": exc.message}
        if exc.details is not None:
            error["details"] = exc.details
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": error},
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

    @app.exception_handler(IdempotencyResourceDeleted)
    async def handle_idempotency_resource_deleted(
        _: Request,
        __: IdempotencyResourceDeleted,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=410,
            content={
                "error": {
                    "code": "idempotency_resource_deleted",
                    "message": "The resource created or changed by this request was deleted.",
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

    @app.exception_handler(ProviderOutcomeNotUnknown)
    async def handle_provider_outcome_not_unknown(
        _: Request,
        __: ProviderOutcomeNotUnknown,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "operation_outcome_not_unknown",
                    "message": "Only an operation with an uncertain provider outcome can be resolved.",
                }
            },
        )

    @app.exception_handler(SessionNotFound)
    async def handle_session_not_found(_: Request, __: SessionNotFound) -> JSONResponse:
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "session_not_found", "message": "The session does not exist."}},
        )

    @app.exception_handler(ArtifactNotFound)
    async def handle_artifact_not_found(_: Request, __: ArtifactNotFound) -> JSONResponse:
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "artifact_not_found", "message": "The artifact does not exist."}},
        )

    @app.exception_handler(SessionDeleting)
    async def handle_session_deleting(_: Request, __: SessionDeleting) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "session_deleting",
                    "message": "The session no longer accepts new work because deletion was requested.",
                }
            },
        )

    @app.exception_handler(DeletionConflict)
    async def handle_deletion_conflict(_: Request, __: DeletionConflict) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "deletion_conflict",
                    "message": "A deletion operation for this resource is already active or cannot be resumed.",
                }
            },
        )

    @app.exception_handler(StaleSession)
    async def handle_stale_session(_: Request, __: StaleSession) -> JSONResponse:
        return JSONResponse(
            status_code=412,
            content={"error": {"code": "precondition_failed", "message": "The session snapshot is stale."}},
        )

    @app.exception_handler(GenerationStateConflict)
    async def handle_generation_state_conflict(
        _: Request,
        __: GenerationStateConflict,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "generation_state_conflict",
                    "message": "The generation or processing state does not allow this request.",
                }
            },
        )

    @app.exception_handler(CandidateNotReady)
    async def handle_candidate_not_ready(_: Request, __: CandidateNotReady) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "candidate_not_ready",
                    "message": "The candidate has not arrived or has no saved image to process.",
                }
            },
        )

    @app.exception_handler(ProcessingRunActive)
    async def handle_processing_run_active(_: Request, __: ProcessingRunActive) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "processing_run_active",
                    "message": "A processing run for this candidate is already queued or running.",
                }
            },
        )

    @app.exception_handler(ImageProviderUnavailable)
    async def handle_image_provider_unavailable(
        _: Request,
        __: ImageProviderUnavailable,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": "image_provider_unavailable",
                    "message": "Image generation is not configured for this service.",
                }
            },
        )

    @app.exception_handler(RefinementProviderUnavailable)
    async def handle_refinement_provider_unavailable(
        _: Request,
        __: RefinementProviderUnavailable,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": "refinement_provider_unavailable",
                    "message": "Refinement is not configured for this service.",
                }
            },
        )

    @app.exception_handler(RefinementStateConflict)
    async def handle_refinement_state_conflict(
        _: Request,
        __: RefinementStateConflict,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "refinement_state_conflict",
                    "message": "The current brief does not allow another refinement step.",
                }
            },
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

    @app.get("/api/v1/capabilities")
    def capabilities() -> dict[str, object]:
        provider = image_provider
        configuration_error = None
        if provider is None:
            try:
                provider = _configured_image_provider()
            except APIError as exc:
                configuration_error = exc
                provider = None
        generation_capability = reference_capability(provider, reference_limits)
        if configuration_error is not None:
            generation_capability["reason"] = "image_provider_unavailable"
        
        # Include refinement vision capability
        refinement_vision = refinement_vision_capability(reference_limits)
        
        return {"reference_images": {
            "contract": "reference-images-v1",
            "storage": "available",
            "generation": generation_capability,
            "refinement_vision": refinement_vision,
            "limits": reference_limits.snapshot(),
        }}

    def reference_session(
        connection: sqlite3.Connection, session_id: str, expected_version: int,
    ) -> sqlite3.Row:
        session = connection.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if session is None:
            raise SessionNotFound
        if session["session_version"] != expected_version:
            raise StaleSession
        if session["deletion_state"] != "active":
            raise SessionDeleting
        return session

    def missing_reference(reference_id: str) -> NoReturn:
        if store.is_deleted_resource("reference", reference_id):
            raise APIError(410, "reference_deleted", "The reference was deleted.")
        raise APIError(404, "reference_not_found", "The reference does not exist.")

    @app.post("/api/v1/sessions/{session_id}/references")
    async def upload_reference(
        session_id: str,
        request: Request,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        key = _required_idempotency_key(idempotency_key)
        version = _required_match(if_match, "session")
        body = await request.body()
        content_type = request.headers.get("content-type", "")
        target = f"/api/v1/sessions/{session_id}/references"
        fingerprint = _fingerprint("POST", target, {
            "content_type": content_type, "length": len(body), "sha256": hashlib.sha256(body).hexdigest(),
        }, if_match)
        reference_id = f"ref_{uuid.uuid4().hex}"

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            reference_session(connection, session_id, version)
            image = normalize_image(body, content_type, reference_limits)
            check_reference_quota(connection, session_id, image.digest, len(image.content), reference_limits)
            connection.execute(
                """
                INSERT OR IGNORE INTO reference_images (sha256, content, width, height, size_bytes)
                VALUES (?, ?, ?, ?, ?)
                """,
                (image.digest, image.content, image.width, image.height, len(image.content)),
            )
            now = _now()
            connection.execute(
                "INSERT INTO session_references (id, session_id, image_sha256, created_at) VALUES (?, ?, ?, ?)",
                (reference_id, session_id, image.digest, now),
            )
            store._bump_session_version(connection, session_id, now)
            result = reference_snapshot(connection, reference_id)
            assert result is not None
            return StoredResponse(201, result)

        result, _ = await asyncio.to_thread(
            store.execute_idempotently, key, "POST", target, fingerprint, mutation,
        )
        return JSONResponse(status_code=201, content=result.body, headers={
            "ETag": f'"session-{result.body["session_version"]}"',
            "Location": f'/api/v1/references/{result.body["id"]}',
        })

    @app.get("/api/v1/sessions/{session_id}/references")
    def list_references(session_id: str, response: Response) -> dict[str, object]:
        with store._connect() as connection:
            connection.execute("BEGIN")
            session = connection.execute(
                "SELECT session_version FROM sessions WHERE id = ?", (session_id,),
            ).fetchone()
            if session is None:
                raise SessionNotFound
            rows = connection.execute(
                "SELECT id FROM session_references WHERE session_id = ? ORDER BY created_at, rowid",
                (session_id,),
            ).fetchall()
            references = [reference_snapshot(connection, row["id"]) for row in rows]
            _set_etag(response, "session", session["session_version"])
        response.headers["Cache-Control"] = "no-store"
        return {"references": references}

    @app.get("/api/v1/references/{reference_id}")
    def get_reference(reference_id: str, response: Response) -> dict[str, object]:
        with store._connect() as connection:
            result = reference_snapshot(connection, reference_id)
        if result is None:
            missing_reference(reference_id)
        _set_etag(response, "session", int(result["session_version"]))
        response.headers["Cache-Control"] = "no-store"
        return result

    def image_response(row: sqlite3.Row) -> Response:
        content = row["content"]
        if len(content) != row["size_bytes"] or hashlib.sha256(content).hexdigest() != row["sha256"]:
            raise APIError(410, "reference_image_corrupt", "The stored reference image failed its integrity check.")
        return Response(content, media_type="image/png", headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        })

    @app.get("/api/v1/references/{reference_id}/image")
    def get_reference_image(reference_id: str) -> Response:
        with store._connect() as connection:
            row = connection.execute(
                """
                SELECT i.* FROM session_references r
                LEFT JOIN reference_images i ON r.image_sha256 = i.sha256 WHERE r.id = ?
                """,
                (reference_id,),
            ).fetchone()
        if row is None:
            missing_reference(reference_id)
        if row["sha256"] is None:
            raise APIError(410, "reference_image_corrupt", "The reference image is missing.")
        return image_response(row)

    @app.post("/api/v1/sessions/{session_id}/references/copies")
    def copy_reference(
        session_id: str,
        body: dict[str, object],
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        key = _required_idempotency_key(idempotency_key)
        version = _required_match(if_match, "session")
        if set(body) != {"source_reference_id"} or not isinstance(body["source_reference_id"], str):
            raise APIError(422, "invalid_request", "Provide a source_reference_id.")
        source_id = body["source_reference_id"]
        target = f"/api/v1/sessions/{session_id}/references/copies"
        fingerprint = _fingerprint("POST", target, body, if_match)
        reference_id = f"ref_{uuid.uuid4().hex}"

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            reference_session(connection, session_id, version)
            image = connection.execute(
                """
                SELECT i.* FROM session_references r LEFT JOIN reference_images i ON r.image_sha256 = i.sha256
                JOIN sessions s ON s.id = r.session_id WHERE r.id = ? AND s.deletion_state = 'active'
                """,
                (source_id,),
            ).fetchone()
            if image is None:
                deleted = connection.execute(
                    "SELECT 1 FROM deleted_resources WHERE kind = 'reference' AND resource_id = ?",
                    (source_id,),
                ).fetchone()
                if deleted is not None:
                    raise ReferenceError(410, "reference_deleted", "The source reference was deleted.")
                raise ReferenceError(404, "reference_not_found", "The source reference is not available.")
            if image["sha256"] is None:
                raise ReferenceError(410, "reference_image_corrupt", "The source image is missing.")
            if len(image["content"]) != image["size_bytes"] or hashlib.sha256(image["content"]).hexdigest() != image["sha256"]:
                raise ReferenceError(410, "reference_image_corrupt", "The source image failed its integrity check.")
            check_reference_quota(connection, session_id, image["sha256"], image["size_bytes"], reference_limits)
            now = _now()
            connection.execute(
                "INSERT INTO session_references (id, session_id, image_sha256, created_at) VALUES (?, ?, ?, ?)",
                (reference_id, session_id, image["sha256"], now),
            )
            store._bump_session_version(connection, session_id, now)
            result = reference_snapshot(connection, reference_id)
            assert result is not None
            return StoredResponse(201, result)

        result, _ = store.execute_idempotently(key, "POST", target, fingerprint, mutation)
        return JSONResponse(status_code=201, content=result.body, headers={
            "ETag": f'"session-{result.body["session_version"]}"',
            "Location": f'/api/v1/references/{result.body["id"]}',
        })

    @app.delete("/api/v1/references/{reference_id}")
    async def delete_reference(
        reference_id: str,
        request: Request,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> Response:
        if await request.body():
            raise APIError(422, "invalid_request", "Reference deletion does not accept a request body.")
        key = _required_idempotency_key(idempotency_key)
        version = _required_match(if_match, "session")
        target = f"/api/v1/references/{reference_id}"
        fingerprint = _fingerprint("DELETE", target, {}, if_match)

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            ref = connection.execute(
                "SELECT session_id FROM session_references WHERE id = ?", (reference_id,),
            ).fetchone()
            if ref is None:
                deleted = connection.execute(
                    "SELECT 1 FROM deleted_resources WHERE kind = 'reference' AND resource_id = ?",
                    (reference_id,),
                ).fetchone()
                if deleted is not None:
                    raise ReferenceError(410, "reference_deleted", "The reference was deleted.")
                raise ReferenceError(404, "reference_not_found", "The reference does not exist.")
            session_id = ref["session_id"]
            reference_session(connection, session_id, version)
            connection.execute("DELETE FROM session_references WHERE id = ?", (reference_id,))
            connection.execute(
                "UPDATE sessions SET session_version = session_version + 1 WHERE id = ?", (session_id,),
            )
            connection.execute(
                """
                INSERT OR REPLACE INTO deleted_resources (kind, resource_id, deletion_operation_id, deleted_at)
                VALUES ('reference', ?, ?, ?)
                """,
                (reference_id, f"unlink_{uuid.uuid4().hex}", _now()),
            )
            connection.execute(
                """
                UPDATE idempotency_records SET response_status = 410, response_json = '{}'
                WHERE instr(response_json, ?) > 0
                  AND target_path IN (?, ?)
                """,
                (
                    reference_id,
                    f"/api/v1/sessions/{session_id}/references",
                    f"/api/v1/sessions/{session_id}/references/copies",
                ),
            )
            remove_unreferenced_images(connection)
            return StoredResponse(204, {"session_version": version + 1})

        result, _ = await asyncio.to_thread(
            store.execute_idempotently, key, "DELETE", target, fingerprint, mutation,
        )
        return Response(status_code=204, headers={"ETag": f'"session-{result.body["session_version"]}"'})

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
            if store.is_deleted_resource("session", session_id):
                raise APIError(410, "session_deleted", "The session was deleted.")
            raise APIError(404, "session_not_found", "The session does not exist.")
        _set_etag(response, "session", int(snapshot["session_version"]))
        return snapshot

    @app.delete("/api/v1/sessions/{session_id}")
    def delete_session(
        session_id: str,
        background_tasks: BackgroundTasks,
        response: Response,
        body: dict[str, object] = Body(default={}),
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        if body:
            raise APIError(422, "invalid_request", "Session deletion does not accept a request body.")
        key = _required_idempotency_key(idempotency_key)
        expected_version = _required_match(if_match, "session")
        target = f"/api/v1/sessions/{session_id}"
        fingerprint = _fingerprint("DELETE", target, {}, if_match)
        result, replayed = store.reserve_session_deletion(
            key, target, fingerprint, session_id, expected_version,
        )
        deletion_id = result.body.get("id")
        if not isinstance(deletion_id, str):
            raise RuntimeError("The session deletion reservation omitted its ID.")
        if not replayed:
            background_tasks.add_task(deletion_service.run_deletion, deletion_id)
        _set_etag(response, "deletion", int(result.body["operation_version"]))
        response.headers["Location"] = f"/api/v1/deletion-operations/{deletion_id}"
        return JSONResponse(status_code=result.status_code, content=result.body, headers=response.headers)

    @app.get("/api/v1/sessions/{session_id}/brief-revisions/{revision}")
    def get_brief_revision(
        session_id: str, revision: int, response: Response,
    ) -> dict[str, object]:
        result = store.get_brief_revision(session_id, revision)
        if result is None:
            if store.is_deleted_resource("session", session_id):
                raise APIError(410, "session_deleted", "The session was deleted.")
            raise APIError(404, "brief_revision_not_found", "The brief revision does not exist.")
        _set_etag(response, "session", int(result["session_version"]))
        response.headers["Cache-Control"] = "no-store"
        return result


    @app.get("/api/v1/sessions/{session_id}/refinement/capability")
    def get_refinement_capability(session_id: str) -> dict[str, object]:
        """Get the refinement vision capability for this session."""
        # Verify session exists and is active
        if store.is_deleted_resource("session", session_id):
            raise APIError(410, "session_deleted", "The session was deleted.")
        
        # Check if session exists
        try:
            with store._connect() as connection:
                session = connection.execute(
                    "SELECT * FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
                if session is None:
                    raise APIError(404, "session_not_found", "The session does not exist.")
                if session["deletion_state"] != "active":
                    raise APIError(410, "session_deleting", "The session is being deleted.")
        except APIError:
            raise
        except Exception as exc:
            raise APIError(500, "internal_error", f"Failed to verify session: {exc}")
        
        capability = refinement_vision_capability(reference_limits)
        return {"refinement_vision": capability}


    @app.post("/api/v1/sessions/{session_id}/refinement")
    def refine_session(
        session_id: str,
        body: dict[str, object],
        background_tasks: BackgroundTasks,
        response: Response,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        key = _required_idempotency_key(idempotency_key)
        expected_version = _required_match(if_match, "session")
        
        # Extract and validate reference_ids
        reference_ids = body.get("reference_ids")
        if reference_ids is not None:
            if not isinstance(reference_ids, list):
                raise APIError(422, "invalid_request", "reference_ids must be an array.")
            if len(reference_ids) == 0:
                raise APIError(422, "invalid_request", "reference_ids array is empty.")
            if len(reference_ids) != len(set(reference_ids)):
                raise APIError(422, "invalid_request", "reference_ids contains duplicate IDs.")
            for ref_id in reference_ids:
                if not isinstance(ref_id, str) or not ref_id.strip():
                    raise APIError(422, "invalid_request", "Each reference_id must be a non-empty string.")
        
        unexpected = set(body) - {"answer", "finish_early", "reference_ids"}
        if unexpected:
            raise APIError(422, "invalid_request", f"Unexpected field: {sorted(unexpected)[0]}.")
        answer = body.get("answer")
        if answer is not None:
            if not isinstance(answer, str) or not answer.strip() or len(answer) > 2000:
                raise APIError(422, "invalid_refinement_answer", "answer must contain 1 to 2000 characters.")
            answer = answer.strip()
        finish_early = body.get("finish_early", False)
        if not isinstance(finish_early, bool):
            raise APIError(422, "invalid_refinement_request", "finish_early must be a boolean.")
        if answer is not None and finish_early:
            raise APIError(
                422,
                "invalid_refinement_request",
                "Provide either answer or finish_early, not both.",
            )

        provider = chat_provider
        model: str | None = None
        if provider is None:
            try:
                provider, model = _configured_refinement_provider()
            except APIError:
                provider = None
        else:
            provider_model = getattr(provider, "model", None)
            model = provider_model if isinstance(provider_model, str) else None

        target = f"/api/v1/sessions/{session_id}/refinement"
        fingerprint = _fingerprint("POST", target, body, if_match)
        
        # Check refinement vision capability if images are selected
        if reference_ids is not None and len(reference_ids) > 0:
            capability = refinement_vision_capability(reference_limits)
            if capability["state"] != "supported":
                raise APIError(
                    409,
                    "refinement_vision_unavailable",
                    f"Refinement vision is {capability['state']}: {capability['reason']}",
                )
            # Check if too many references selected
            max_refs = capability.get("max_references")
            if isinstance(max_refs, int) and len(reference_ids) > max_refs:
                raise APIError(
                    422,
                    "invalid_request",
                    f"Cannot select more than {max_refs} reference images.",
                )
        
        result, replayed = store.reserve_refinement(
            key,
            target,
            fingerprint,
            session_id,
            expected_version,
            answer,
            finish_early,
            provider_available=provider is not None,
            reference_ids=reference_ids,
        )
        operation_id = result.body.get("operation_id")
        revision = result.body.get("base_brief_revision")
        if not isinstance(operation_id, str) or not isinstance(revision, int):
            raise RuntimeError("The refinement reservation omitted its operation or revision ID.")
        if not replayed:
            if provider is None:
                raise RefinementProviderUnavailable
            brief_snapshot = store.get_brief_revision(session_id, revision)
            if brief_snapshot is None:
                raise RuntimeError("The refinement brief revision disappeared after reservation.")
            background_tasks.add_task(
                RefinementService(store, provider, model, deletion_service).run_step,
                operation_id,
                session_id,
                revision,
                expected_version,
                brief_snapshot,
                answer,
                finish_early,
                reference_ids,
            )
        _set_etag(response, "operation", int(result.body["operation_version"]))
        response.headers["Location"] = f"/api/v1/operations/{operation_id}"
        return JSONResponse(
            status_code=result.status_code,
            content=result.body,
            headers=response.headers,
        )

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
            if session["deletion_state"] != "active":
                raise APIError(409, "session_deleting", "The session is being deleted.")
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
            if session["deletion_state"] != "active":
                raise APIError(409, "session_deleting", "The session is being deleted.")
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

    @app.post("/api/v1/sessions/{session_id}/generations")
    def create_generation(
        session_id: str,
        body: dict[str, object],
        background_tasks: BackgroundTasks,
        response: Response,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        key = _required_idempotency_key(idempotency_key)
        expected_version = _required_match(if_match, "session")
        allowed = {"candidate_count", "close_small_cutouts", "reference_ids", "reference_instruction"}
        unexpected = set(body) - allowed
        if unexpected:
            raise APIError(422, "invalid_request", f"Unexpected field: {sorted(unexpected)[0]}.")
        candidate_count = body.get("candidate_count", 3)
        if (
            isinstance(candidate_count, bool)
            or not isinstance(candidate_count, int)
            or not 1 <= candidate_count <= 3
        ):
            raise APIError(422, "invalid_candidate_count", "candidate_count must be an integer from 1 to 3.")
        close_small_cutouts = body.get("close_small_cutouts", False)
        if not isinstance(close_small_cutouts, bool):
            raise APIError(422, "invalid_processing_settings", "close_small_cutouts must be a boolean.")
        reference_ids = body.get("reference_ids", [])
        if (
            not isinstance(reference_ids, list)
            or any(not isinstance(item, str) or not item for item in reference_ids)
            or len(reference_ids) != len(set(reference_ids))
        ):
            raise APIError(422, "invalid_reference_selection", "Provide distinct reference IDs within the configured limit.")
        reference_instruction = body.get("reference_instruction")
        if reference_instruction is not None and (
            not isinstance(reference_instruction, str) or not reference_instruction.strip()
            or len(reference_instruction) > 2000 or not reference_ids
        ):
            raise APIError(422, "invalid_reference_selection", "A reference instruction requires references and must contain 1–2000 characters.")
        if isinstance(reference_instruction, str):
            try:
                reference_instruction.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise APIError(422, "invalid_reference_selection", "The reference instruction must be valid Unicode.") from exc
        provider = image_provider
        configuration_error = None
        if provider is None:
            try:
                provider = _configured_image_provider()
            except APIError as exc:
                configuration_error = exc
                provider = None
        settings: dict[str, object] = {
            "threshold": 128,
            "min_detail_mm": 1.0,
            "min_cutout_mm": 1.0,
            "close_small_cutouts": close_small_cutouts,
        }
        target = f"/api/v1/sessions/{session_id}/generations"
        fingerprint_body = dict(body)
        if fingerprint_body.get("reference_instruction") is None:
            fingerprint_body.pop("reference_instruction", None)
        fingerprint = _fingerprint("POST", target, fingerprint_body, if_match)

        def preflight(
            connection: sqlite3.Connection, images: list[sqlite3.Row], brief_json: str,
        ) -> str:
            if configuration_error is not None:
                raise configuration_error
            brief = _brief_from_dict(json.loads(brief_json))
            prompt = build_prompt(brief) + "\n\nAvoid: " + NEGATIVE_PROMPT
            _, route_id = prepare_reference_request(
                provider, reference_limits, prompt, candidate_count, images, reference_instruction,
            )
            return route_id

        result, replayed = store.reserve_generation(
            key,
            "POST",
            target,
            fingerprint,
            session_id,
            expected_version,
            candidate_count,
            settings,
            provider_available=provider is not None or bool(reference_ids),
            reference_ids=reference_ids,
            reference_instruction=reference_instruction,
            reference_preflight=preflight,
            max_reference_count=reference_limits.generation_references,
        )
        generation_id = result.body.get("id")
        if not isinstance(generation_id, str):
            raise RuntimeError("The generation reservation omitted its ID.")
        if not replayed:
            if provider is None:
                raise ImageProviderUnavailable
            background_tasks.add_task(
                GenerationService(
                    store, artifact_storage, provider, deletion_service, reference_limits,
                ).run_generation,
                generation_id,
            )
        _set_etag(response, "session", int(result.body["session_version"]))
        response.headers["Location"] = f"/api/v1/generations/{generation_id}"
        response.headers["Cache-Control"] = "no-store"
        return JSONResponse(
            status_code=result.status_code,
            content=result.body,
            headers=response.headers,
        )

    @app.get("/api/v1/generations/{generation_id}")
    def get_generation(generation_id: str, response: Response) -> dict[str, object]:
        generation = store.get_generation(generation_id)
        if generation is None:
            if store.is_deleted_resource("generation", generation_id):
                raise APIError(410, "generation_deleted", "The generation was deleted with its session.")
            raise APIError(404, "generation_not_found", "The generation does not exist.")
        _set_etag(response, "session", int(generation["session_version"]))
        response.headers["Cache-Control"] = "no-store"
        return generation

    @app.get("/api/v1/generations/{generation_id}/references/{index}/image")
    def get_generation_reference_image(generation_id: str, index: int) -> Response:
        with store._connect() as connection:
            row = connection.execute(
                """
                SELECT i.* FROM generation_references gr
                LEFT JOIN reference_images i ON i.sha256 = gr.image_sha256
                WHERE gr.generation_id = ? AND gr.ordinal = ?
                """,
                (generation_id, index),
            ).fetchone()
        if row is None:
            if store.is_deleted_resource("generation", generation_id):
                raise APIError(410, "generation_deleted", "The generation was deleted with its session.")
            raise APIError(404, "reference_not_found", "The generation reference does not exist.")
        if row["sha256"] is None:
            raise APIError(410, "reference_image_corrupt", "The generation reference image is missing.")
        return image_response(row)

    @app.post("/api/v1/candidates/{candidate_id}/processing-runs")
    def create_processing_run(
        candidate_id: str,
        body: dict[str, object],
        background_tasks: BackgroundTasks,
        response: Response,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        key = _required_idempotency_key(idempotency_key)
        expected_version = _required_match(if_match, "session")
        if (
            store.get_candidate_reference(candidate_id) is None
            and store.is_deleted_resource("candidate", candidate_id)
        ):
            raise APIError(410, "candidate_deleted", "The candidate was deleted with its session.")
        allowed = {"close_small_cutouts", "threshold", "min_detail_mm", "min_cutout_mm"}
        unexpected = set(body) - allowed
        if unexpected:
            raise APIError(422, "invalid_request", f"Unexpected field: {sorted(unexpected)[0]}.")
        close_small_cutouts = body.get("close_small_cutouts", False)
        if not isinstance(close_small_cutouts, bool):
            raise APIError(422, "invalid_processing_settings", "close_small_cutouts must be a boolean.")
        threshold = body.get("threshold", 128)
        if isinstance(threshold, bool) or not isinstance(threshold, int) or not 0 <= threshold <= 255:
            raise APIError(422, "invalid_processing_settings", "threshold must be an integer from 0 to 255.")
        settings: dict[str, object] = {
            "threshold": threshold,
            "min_detail_mm": _positive_processing_setting(body.get("min_detail_mm", 1.0), "min_detail_mm"),
            "min_cutout_mm": _positive_processing_setting(body.get("min_cutout_mm", 1.0), "min_cutout_mm"),
            "close_small_cutouts": close_small_cutouts,
        }
        target = f"/api/v1/candidates/{candidate_id}/processing-runs"
        fingerprint = _fingerprint("POST", target, body, if_match)
        result, replayed = store.reserve_processing_run(
            key,
            target,
            fingerprint,
            candidate_id,
            expected_version,
            settings,
        )
        run_id = result.body.get("id")
        if not isinstance(run_id, str):
            raise RuntimeError("The processing-run reservation omitted its ID.")
        if not replayed:
            background_tasks.add_task(
                GenerationService(store, artifact_storage, image_provider, deletion_service).run_processing,
                run_id,
            )
        _set_etag(response, "session", int(result.body["session_version"]))
        response.headers["Location"] = f"/api/v1/processing-runs/{run_id}"
        return JSONResponse(
            status_code=result.status_code,
            content=result.body,
            headers=response.headers,
        )

    @app.get("/api/v1/processing-runs/{run_id}")
    def get_processing_run(run_id: str, response: Response) -> dict[str, object]:
        run = store.get_processing_run(run_id)
        if run is None:
            if store.is_deleted_resource("processing_run", run_id):
                raise APIError(410, "processing_run_deleted", "The processing run was deleted with its session.")
            raise APIError(404, "processing_run_not_found", "The processing run does not exist.")
        _set_etag(response, "session", int(run["session_version"]))
        return run

    @app.get("/api/v1/artifacts/{artifact_id}")
    def get_artifact(artifact_id: str) -> Response:
        artifact = store.get_artifact(artifact_id)
        if artifact is None:
            if store.is_deleted_resource("artifact", artifact_id):
                raise APIError(410, "artifact_deleted", "The artifact was deleted.")
            raise APIError(404, "artifact_not_found", "The artifact does not exist.")
        if artifact["state"] == "deleting":
            raise APIError(409, "artifact_deleting", "The artifact is being deleted.")
        if artifact["state"] == "deleted":
            raise APIError(410, "artifact_deleted", "The artifact was deleted.")
        try:
            path = artifact_storage.path_for_relative(str(artifact["relative_path"]))
        except ValueError as exc:
            integrity = {
                "expected_size_bytes": artifact["size_bytes"],
                "actual_size_bytes": None,
                "expected_sha256": artifact["sha256"],
                "actual_sha256": None,
            }
            store.set_artifact_availability(artifact_id, "corrupt", integrity)
            raise APIError(
                410,
                "artifact_corrupt",
                "The artifact has an invalid stored path.",
                integrity,
            ) from exc
        try:
            actual_size = path.stat().st_size
        except FileNotFoundError:
            actual_size = None
        if actual_size is None:
            integrity = {
                "expected_size_bytes": artifact["size_bytes"],
                "actual_size_bytes": None,
                "expected_sha256": artifact["sha256"],
                "actual_sha256": None,
            }
            store.set_artifact_availability(artifact_id, "missing", integrity)
            raise APIError(410, "artifact_missing", "The artifact file is unavailable.", integrity)
        if actual_size != artifact["size_bytes"]:
            integrity = {
                "expected_size_bytes": artifact["size_bytes"],
                "actual_size_bytes": actual_size,
                "expected_sha256": artifact["sha256"],
                "actual_sha256": None,
            }
            store.set_artifact_availability(artifact_id, "corrupt", integrity)
            raise APIError(
                410,
                "artifact_corrupt",
                "The artifact failed its integrity check.",
                integrity,
            )
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            integrity = {
                "expected_size_bytes": artifact["size_bytes"],
                "actual_size_bytes": None,
                "expected_sha256": artifact["sha256"],
                "actual_sha256": None,
            }
            store.set_artifact_availability(artifact_id, "missing", integrity)
            raise APIError(410, "artifact_missing", "The artifact file is unavailable.", integrity)
        actual_digest = hashlib.sha256(content).hexdigest()
        if actual_digest != artifact["sha256"]:
            integrity = {
                "expected_size_bytes": artifact["size_bytes"],
                "actual_size_bytes": len(content),
                "expected_sha256": artifact["sha256"],
                "actual_sha256": actual_digest,
            }
            store.set_artifact_availability(artifact_id, "corrupt", integrity)
            raise APIError(
                410,
                "artifact_corrupt",
                "The artifact failed its integrity check.",
                integrity,
            )
        store.set_artifact_availability(artifact_id, "available")
        extension = {
            "raw_image": ".png",
            "mask": ".png",
            "svg": ".svg",
            "preview": ".png",
            "diagnostic": ".png",
            "report": ".json",
            "original_svg": ".svg",
        }.get(str(artifact["kind"]), ".bin")
        return Response(
            content=content,
            media_type=str(artifact["content_type"]),
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="{artifact_id}{extension}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.delete("/api/v1/artifacts/{artifact_id}")
    def delete_artifact(
        artifact_id: str,
        background_tasks: BackgroundTasks,
        response: Response,
        body: dict[str, object] = Body(default={}),
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        if body:
            raise APIError(422, "invalid_request", "Artifact deletion does not accept a request body.")
        key = _required_idempotency_key(idempotency_key)
        expected_version = _required_match(if_match, "session")
        target = f"/api/v1/artifacts/{artifact_id}"
        fingerprint = _fingerprint("DELETE", target, {}, if_match)
        result, replayed = store.reserve_artifact_deletion(
            key, target, fingerprint, artifact_id, expected_version,
        )
        deletion_id = result.body.get("id")
        if not isinstance(deletion_id, str):
            raise RuntimeError("The artifact deletion reservation omitted its ID.")
        if not replayed:
            background_tasks.add_task(deletion_service.run_deletion, deletion_id)
        _set_etag(response, "deletion", int(result.body["operation_version"]))
        response.headers["Location"] = f"/api/v1/deletion-operations/{deletion_id}"
        return JSONResponse(status_code=result.status_code, content=result.body, headers=response.headers)

    @app.get("/api/v1/deletion-operations/{deletion_id}")
    def get_deletion_operation(deletion_id: str, response: Response) -> dict[str, object]:
        deletion = store.get_deletion_operation(deletion_id)
        if deletion is None:
            raise APIError(404, "deletion_operation_not_found", "The deletion operation does not exist.")
        _set_etag(response, "deletion", int(deletion["operation_version"]))
        return deletion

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

    @app.post("/api/v1/operations/{operation_id}/resolution")
    def resolve_operation(
        operation_id: str,
        body: dict[str, object],
        background_tasks: BackgroundTasks,
        response: Response,
        if_match: str | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        key = _required_idempotency_key(idempotency_key)
        expected_version = _required_match(if_match, "operation")
        if set(body) != {"outcome"} or body.get("outcome") not in {"completed", "not_executed"}:
            raise APIError(
                422,
                "invalid_outcome_resolution",
                "outcome must be either 'completed' or 'not_executed'.",
            )
        target = f"/api/v1/operations/{operation_id}/resolution"
        fingerprint = _fingerprint("POST", target, body, if_match)

        def mutation(connection: sqlite3.Connection) -> StoredResponse:
            operation = store.resolve_unknown_operation(
                connection,
                operation_id,
                expected_version,
                str(body["outcome"]),
            )
            return StoredResponse(200, operation, operation_id)

        result, _ = store.execute_idempotently(key, "POST", target, fingerprint, mutation)
        for deletion_id in store.list_pending_deletions():
            background_tasks.add_task(deletion_service.run_deletion, deletion_id)
        _set_etag(response, "operation", int(result.body["operation_version"]))
        return JSONResponse(status_code=result.status_code, content=result.body, headers=response.headers)

    return app
