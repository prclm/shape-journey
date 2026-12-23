from __future__ import annotations

import os
from pathlib import Path
import tempfile


class ArtifactStorage:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def write(self, artifact_id: str, content: bytes) -> Path:
        destination = self.path(artifact_id)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(content)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, destination)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        return destination

    def path(self, artifact_id: str) -> Path:
        if len(artifact_id) != 32 or any(char not in "0123456789abcdef" for char in artifact_id):
            raise ValueError("Invalid artifact identifier.")
        return self.root / f"{artifact_id}.bin"

    def path_for_relative(self, relative_path: str) -> Path:
        if (
            len(relative_path) != 36
            or not relative_path.endswith(".bin")
            or any(char not in "0123456789abcdef" for char in relative_path[:-4])
        ):
            raise ValueError("Invalid artifact path.")
        return self.root / relative_path
