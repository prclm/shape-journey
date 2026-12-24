from __future__ import annotations

import json
from typing import Any

from .api_store import SQLiteStore, SessionDeleting, StaleSession
from .deletion_service import DeletionService
from .operations import (
    OperationService,
    ProviderOutcomeUnknown,
    ProviderRejected,
    ProviderResult,
)
from .refinement import SYSTEM_PROMPT, ChatProvider, parse_refinement_response


class RefinementService:
    def __init__(
        self,
        store: SQLiteStore,
        provider: ChatProvider,
        model: str | None = None,
        deletion_service: DeletionService | None = None,
    ) -> None:
        self.store = store
        self.provider = provider
        self.model = model
        self.deletion_service = deletion_service
        self.operations = OperationService(store)

    def run_step(
        self,
        operation_id: str,
        session_id: str,
        base_revision: int,
        base_session_version: int,
        brief_snapshot: dict[str, Any],
        answer: str | None,
        finish_early: bool,
        reference_ids: list[str] | None = None,
    ) -> None:
        brief = brief_snapshot["brief"]
        refinement = brief.get("refinement", {})
        history = list(refinement.get("history", []))
        if answer is not None:
            history.append({
                "question": refinement["pending_question"],
                "choices": refinement["pending_choices"],
                "answer": answer,
            })
        force_final = finish_early or len(history) >= 3
        dimensions = brief["constraints"]
        idea = refinement.get("original_idea") or brief["subject"]

        # Get reference images for this operation if any were selected
        reference_images: list[dict[str, Any]] = []
        if reference_ids is not None and len(reference_ids) > 0:
            reference_images = self.store.get_operation_references(operation_id)

        def provider_call() -> ProviderResult:
            # Build context with text and reference images
            context: dict[str, Any] = {
                "idea": idea,
                "width_mm": dimensions["width_mm"],
                "height_mm": dimensions["height_mm"],
                "current_brief": {
                    key: value
                    for key, value in brief.items()
                    if key != "refinement"
                },
                "history": history,
                "force_final": force_final,
            }
            
            # Include reference images in context if available
            if reference_images:
                context["reference_images"] = [
                    {
                        "id": img["reference_id"],
                        "sha256": img["image_sha256"],
                        "width": img["width"],
                        "height": img["height"],
                        "size_bytes": img["size_bytes"],
                        "content": img["content"],  # This will be base64 encoded by the provider
                    }
                    for img in reference_images
                ]

            try:
                content = self.provider.complete(
                    SYSTEM_PROMPT,
                    context,
                )
            except Exception as exc:
                raise ProviderOutcomeUnknown(
                    "The refinement provider result could not be confirmed.",
                ) from exc
            try:
                step = parse_refinement_response(
                    content,
                    idea,
                    float(dimensions["width_mm"]),
                    float(dimensions["height_mm"]),
                    history,
                    force_final,
                )
            except ValueError as exc:
                raise ProviderRejected(
                    "invalid_refinement_response",
                    "The refinement provider returned an invalid response.",
                ) from exc

            refined_brief = step.brief.to_dict()
            refined_refinement: dict[str, object] = {
                "completed": step.ready,
                "user_approved": False,
                "original_idea": idea,
                "history": history,
            }
            if self.model:
                refined_refinement["model"] = self.model
            if not step.ready:
                refined_refinement["pending_question"] = step.question
                refined_refinement["pending_choices"] = step.choices
            refined_brief["refinement"] = refined_refinement
            work_title = {
                "state": "available" if step.work_title is not None else "unavailable",
            }
            if step.work_title is not None:
                work_title["value"] = step.work_title
            if step.work_title_reason is not None:
                work_title["reason"] = step.work_title_reason

            try:
                revision = self.store.complete_refinement_step(
                    operation_id,
                    session_id,
                    base_revision,
                    base_session_version,
                    refined_brief,
                    work_title,
                )
            except StaleSession as exc:
                raise ProviderRejected(
                    "stale_refinement_result",
                    "The session changed while refinement was running; its result was not applied.",
                ) from exc
            except SessionDeleting as exc:
                raise ProviderRejected(
                    "session_deleting",
                    "The refinement result was not applied because the session is being deleted.",
                ) from exc
            return ProviderResult(
                result_resource_id=(
                    f"/api/v1/sessions/{session_id}/brief-revisions/{revision}"
                ),
            )

        try:
            self.operations.execute_reserved(operation_id, provider_call)
        finally:
            if self.deletion_service is not None:
                self.deletion_service.process_pending_deletions(session_id)
