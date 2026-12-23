from __future__ import annotations

from datetime import timedelta
import time

from .api_store import SQLiteStore
from .artifact_storage import ArtifactStorage


class DeletionService:
    def __init__(self, store: SQLiteStore, artifacts: ArtifactStorage) -> None:
        self.store = store
        self.artifacts = artifacts

    def run_deletion(self, deletion_id: str) -> None:
        plan = self.store.prepare_deletion(deletion_id)
        if plan.get("ready") is not True:
            return
        artifact_ids = plan["artifact_ids"]
        relative_paths = plan["relative_paths"]
        if not isinstance(artifact_ids, list) or not isinstance(relative_paths, list):
            raise RuntimeError("The deletion plan omitted artifact references.")
        retained_paths = self.store.artifact_paths_are_referenced(
            [str(path) for path in relative_paths],
            [str(artifact_id) for artifact_id in artifact_ids],
        )
        try:
            for artifact_id, relative_path in zip(artifact_ids, relative_paths, strict=True):
                artifact_id = str(artifact_id)
                relative_path = str(relative_path)
                if relative_path in retained_paths:
                    continue
                if relative_path != f"{artifact_id}.bin":
                    raise ValueError("The artifact path does not match its stored identifier.")
                self.artifacts.path(artifact_id).unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            self.store.fail_deletion(
                deletion_id,
                "artifact_delete_failed",
                f"{type(exc).__name__}: {exc}",
            )
            return
        self.store.finalize_deletion(deletion_id, [str(item) for item in artifact_ids])

    def process_pending_deletions(self, session_id: str | None = None) -> None:
        for deletion_id in self.store.list_pending_deletions(session_id):
            self.run_deletion(deletion_id)

    def run_maintenance(self) -> None:
        self.store.schedule_retention_deletions(timedelta(days=30))
        self.process_pending_deletions()
        self._remove_old_orphan_files()

    def _remove_old_orphan_files(self) -> None:
        referenced = self.store.referenced_artifact_paths()
        cutoff = time.time() - timedelta(days=30).total_seconds()
        for path in self.artifacts.root.glob("*.bin"):
            if path.name in referenced or path.stat().st_mtime > cutoff:
                continue
            path.unlink(missing_ok=True)
