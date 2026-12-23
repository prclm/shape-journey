from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import tempfile
import uuid

from PIL import Image

from .api_store import CandidateNotReady, SQLiteStore, SessionDeleting
from .artifact_storage import ArtifactStorage
from .brief import Constraints, DesignBrief, validate_brief
from .deletion_service import DeletionService
from .operations import OperationService, ProviderOutcomeUnknown, ProviderRejected, ProviderResult
from .pipeline import process_candidate, write_processing_artifacts
from .prompt import NEGATIVE_PROMPT, build_prompt
from .providers import ImageProvider, ProviderRequestRejected, ReferenceImageProvider
from .reference_images import ReferenceError, ReferenceLimits, prepare_reference_request


_ARTIFACT_FORMATS = {
    "raw_image": "image/png",
    "mask": "image/png",
    "svg": "image/svg+xml",
    "preview": "image/png",
    "diagnostic": "image/png",
    "report": "application/json",
    "original_svg": "image/svg+xml",
}
_MAX_ARTIFACT_BYTES = 20 * 1024 * 1024


class GenerationService:
    def __init__(
        self,
        store: SQLiteStore,
        artifacts: ArtifactStorage,
        provider: ImageProvider | None,
        deletion_service: DeletionService | None = None,
        reference_limits: ReferenceLimits | None = None,
    ) -> None:
        self.store = store
        self.artifacts = artifacts
        self.provider = provider
        self.deletion_service = deletion_service
        self.reference_limits = reference_limits or ReferenceLimits.from_environment()
        self.operations = OperationService(store)

    def run_generation(self, generation_id: str) -> None:
        try:
            generation = self.store.get_generation(generation_id)
        except ReferenceError as exc:
            self.store.fail_generation_before_handoff(generation_id, exc.code, exc.message)
            reference = self.store.get_generation_reference(generation_id)
            if reference is not None:
                self._process_deletions(reference["session_id"])
            return
        if generation is None:
            raise CandidateNotReady
        operation_id = generation.get("operation_id")
        if not isinstance(operation_id, str):
            raise CandidateNotReady

        prepared_reference_request = None
        if generation["references"]:
            revision = self.store.get_brief_revision(generation["session_id"], generation["brief_revision"])
            if revision is None:
                raise CandidateNotReady
            brief = self._brief(revision["brief"])
            prompt = build_prompt(brief) + "\n\nAvoid: " + NEGATIVE_PROMPT
            with self.store._connect() as connection:
                row = connection.execute(
                    "SELECT reference_route_id FROM generations WHERE id = ?", (generation_id,),
                ).fetchone()
                images = connection.execute(
                    """
                    SELECT i.* FROM generation_references gr
                    JOIN reference_images i ON i.sha256 = gr.image_sha256
                    WHERE gr.generation_id = ? ORDER BY gr.ordinal
                    """,
                    (generation_id,),
                ).fetchall()
            try:
                if row is None or not row["reference_route_id"]:
                    raise ReferenceError(409, "reference_route_changed", "The pinned provider route is unavailable.")
                if len(images) != len(generation["references"]):
                    raise ReferenceError(410, "reference_image_corrupt", "A generation reference image is missing.")
                prepared_reference_request, _ = prepare_reference_request(
                    self.provider, self.reference_limits, prompt, generation["candidate_count"], images,
                    generation["reference_instruction"], row["reference_route_id"],
                )
            except ReferenceError as exc:
                self.store.fail_generation_before_handoff(generation_id, exc.code, exc.message)
                self._process_deletions(generation["session_id"])
                return
            except (TypeError, ValueError):
                self.store.fail_generation_before_handoff(
                    generation_id, "reference_preflight_failed",
                    "The provider request could not be prepared safely.",
                )
                self._process_deletions(generation["session_id"])
                return

        def provider_call() -> ProviderResult:
            if self.provider is None:
                raise ProviderOutcomeUnknown("The image provider is unavailable.")
            revision = self.store.get_brief_revision(
                generation["session_id"],
                generation["brief_revision"],
            )
            if revision is None:
                raise CandidateNotReady
            brief = self._brief(revision["brief"])
            settings = generation["settings"]
            prompt = build_prompt(brief) + "\n\nAvoid: " + NEGATIVE_PROMPT
            try:
                if prepared_reference_request is not None:
                    if not isinstance(self.provider, ReferenceImageProvider):
                        raise RuntimeError("The reference provider is unavailable.")
                    images = self.provider.generate_prepared_reference_request(prepared_reference_request)
                else:
                    images = self.provider.generate(prompt, generation["candidate_count"])
            except ProviderRequestRejected as exc:
                self.store.set_generation_state(
                    generation_id, "failed", "provider_rejected", str(exc),
                )
                raise ProviderRejected("provider_rejected", str(exc)) from exc
            except Exception as exc:
                self.store.set_generation_state(
                    generation_id,
                    "outcome_unknown",
                    "provider_outcome_unknown",
                    "The image provider result could not be confirmed.",
                )
                raise ProviderOutcomeUnknown from exc
            if not isinstance(images, list) or len(images) != generation["candidate_count"]:
                self.store.set_generation_state(
                    generation_id,
                    "failed",
                    "invalid_provider_response",
                    "The image provider returned an unexpected number of candidates.",
                )
                raise ProviderRejected(
                    "invalid_provider_response",
                    "The image provider returned an unexpected number of candidates.",
                )

            if self.store.is_session_deleting(generation["session_id"]):
                self.store.set_generation_state(
                    generation_id,
                    "cancelled",
                    "session_deleting",
                    "The session was marked for deletion while the provider request was running.",
                )
                return ProviderResult(result_resource_id=generation_id)

            try:
                candidate_rows = generation["candidates"]
                run_ids = []
                for candidate, image in zip(candidate_rows, images):
                    run_id = self._receive_candidate(candidate["id"], image, settings)
                    if run_id is not None:
                        run_ids.append(run_id)
                for run_id in run_ids:
                    self.run_processing(run_id)
            except SessionDeleting:
                self.store.set_generation_state(
                    generation_id,
                    "cancelled",
                    "session_deleting",
                    "The session was marked for deletion while candidates were being recorded.",
                )
                return ProviderResult(result_resource_id=generation_id)
            except Exception as exc:
                self.store.set_generation_state(
                    generation_id,
                    "outcome_unknown",
                    "batch_processing_interrupted",
                    "The accepted image batch could not be fully recorded.",
                )
                raise ProviderOutcomeUnknown from exc
            self.store.set_generation_state(generation_id, "completed")
            return ProviderResult(result_resource_id=generation_id)

        try:
            started = self.operations.execute_reserved(operation_id, provider_call)
            if not started:
                self.store.set_generation_state(
                    generation_id,
                    "cancelled",
                    "cancelled_before_handoff",
                    "The generation was cancelled before provider handoff.",
                )
        finally:
            self._process_deletions(generation["session_id"])

    def run_processing(self, run_id: str) -> None:
        if not self.store.begin_processing_run(run_id):
            run = self.store.get_processing_run(run_id)
            if run is not None:
                self._process_deletions(str(run["session_id"]))
            return
        run = self.store.get_processing_run(run_id)
        if run is None:
            raise CandidateNotReady
        candidate = self.store.get_candidate_reference(run["candidate_id"])
        if candidate is None or candidate["raw_artifact_id"] is None:
            self.store.fail_processing_run(
                run_id,
                "candidate_image_unavailable",
                "The saved candidate image is unavailable.",
            )
            self._process_deletions(str(run["session_id"]))
            return
        artifact = self.store.get_artifact(candidate["raw_artifact_id"])
        if artifact is None or artifact["state"] != "available":
            self.store.fail_processing_run(
                run_id,
                "candidate_image_unavailable",
                "The saved candidate image is unavailable.",
            )
            self._process_deletions(str(run["session_id"]))
            return

        try:
            revision = self.store.get_brief_revision(
                run["session_id"],
                run["brief_revision"],
            )
            if revision is None:
                raise CandidateNotReady
            brief = self._brief(revision["brief"])
            with Image.open(self.artifacts.path_for_relative(artifact["relative_path"])) as source:
                image = source.copy()
            settings = run["settings"]
            processed = process_candidate(
                brief,
                image,
                int(settings["threshold"]),
                float(settings["min_detail_mm"]),
                float(settings["min_cutout_mm"]),
                bool(settings["close_small_cutouts"]),
            )
            with tempfile.TemporaryDirectory(dir=self.artifacts.root) as directory:
                paths = write_processing_artifacts(
                    processed,
                    Path(directory) / "candidate.svg",
                    settings,
                )
                artifact_records = [
                    self._save_artifact(
                        path.read_bytes(),
                        kind,
                        run["session_id"],
                        run["generation_id"],
                        run["candidate_id"],
                        run["brief_revision"],
                        run_id,
                    )
                    for kind, path in paths.items()
                    if kind in _ARTIFACT_FORMATS
                ]
            completed = self.store.complete_processing_run(
                run_id,
                artifact_records,
                processed.report,
            )
            if not completed:
                for artifact_record in artifact_records:
                    self.artifacts.path(str(artifact_record["id"])).unlink(missing_ok=True)
        except Exception as exc:
            self.store.fail_processing_run(
                run_id,
                "candidate_processing_failed",
                f"{type(exc).__name__}: {exc}",
            )
        finally:
            self._process_deletions(str(run["session_id"]))

    def _receive_candidate(
        self,
        candidate_id: str,
        image: object,
        settings: dict[str, object],
    ) -> str | None:
        run_id = f"run_{uuid.uuid4().hex}"
        try:
            if not isinstance(image, Image.Image):
                raise ValueError("The provider returned an invalid image candidate.")
            raw_image = BytesIO()
            image.save(raw_image, format="PNG")
            raw_bytes = raw_image.getvalue()
            if len(raw_bytes) > _MAX_ARTIFACT_BYTES:
                raise ValueError("The provider image exceeds the artifact size limit.")
            candidate = self.store.get_candidate_reference(candidate_id)
            if candidate is None:
                raise CandidateNotReady
            artifact = self._save_artifact(
                raw_bytes,
                "raw_image",
                candidate["session_id"],
                candidate["generation_id"],
                candidate_id,
                candidate["brief_revision"],
                None,
            )
        except Exception as exc:
            self.store.fail_candidate_arrival(
                candidate_id,
                run_id,
                settings,
                "candidate_arrival_failed",
                f"{type(exc).__name__}: {exc}",
            )
            return None
        try:
            self.store.record_candidate_arrival(
                candidate_id,
                artifact,
                run_id,
                settings,
            )
        except SessionDeleting:
            self.artifacts.path(str(artifact["id"])).unlink(missing_ok=True)
            raise
        return run_id

    def _process_deletions(self, session_id: str) -> None:
        if self.deletion_service is not None:
            self.deletion_service.process_pending_deletions(session_id)

    def _save_artifact(
        self,
        content: bytes,
        kind: str,
        session_id: str,
        generation_id: str,
        candidate_id: str,
        brief_revision: int,
        run_id: str | None,
    ) -> dict[str, object]:
        if len(content) > _MAX_ARTIFACT_BYTES:
            raise ValueError("The processing artifact exceeds the size limit.")
        artifact_id = uuid.uuid4().hex
        digest = sha256(content).hexdigest()
        path = self.artifacts.write(artifact_id, content)
        stored_content = path.read_bytes()
        if (
            len(stored_content) != len(content)
            or sha256(stored_content).hexdigest() != digest
        ):
            path.unlink(missing_ok=True)
            raise OSError("The stored artifact failed its size or SHA-256 verification.")
        content_type = _ARTIFACT_FORMATS[kind]
        return {
            "id": artifact_id,
            "kind": kind,
            "content_type": content_type,
            "size_bytes": len(content),
            "sha256": digest,
            "relative_path": f"{artifact_id}.bin",
            "session_id": session_id,
            "generation_id": generation_id,
            "candidate_id": candidate_id,
            "run_id": run_id,
            "brief_revision": brief_revision,
        }

    @staticmethod
    def _brief(value: object) -> DesignBrief:
        if not isinstance(value, dict):
            raise ValueError("Stored brief must be an object.")
        constraints = value.get("constraints")
        if not isinstance(constraints, dict):
            raise ValueError("Stored brief constraints must be an object.")
        brief = DesignBrief(
            subject=value.get("subject"),
            characteristic_features=value.get("characteristic_features"),
            pose_description=value.get("pose_description"),
            style=value.get("style"),
            constraints=Constraints(**constraints),
            refinement=value.get("refinement"),
        )
        validate_brief(brief, require_approval=False)
        return brief
