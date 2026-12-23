from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import re
from pathlib import Path


@dataclass
class Constraints:
    width_mm: float
    height_mm: float
    single_color: bool = True
    connected_silhouette: bool = True
    internal_cutouts: bool = True


@dataclass
class DesignBrief:
    subject: str
    characteristic_features: list[str]
    pose_description: str
    style: str
    constraints: Constraints
    refinement: dict[str, object]

    def to_dict(self) -> dict:
        return asdict(self)


def build_brief(prompt: str, width_mm: float, height_mm: float) -> DesignBrief:
    return DesignBrief(
        subject=prompt.strip(),
        characteristic_features=[],
        pose_description="As specified by the user.",
        style="As specified by the user.",
        constraints=Constraints(width_mm=width_mm, height_mm=height_mm),
        refinement={"completed": False, "user_approved": True},
    )


def validate_brief(brief: DesignBrief, *, require_approval: bool = True) -> None:
    if not isinstance(brief.subject, str) or not brief.subject.strip():
        raise ValueError("Design brief must contain a subject")
    if not isinstance(brief.characteristic_features, list) or not all(
        isinstance(feature, str) and feature.strip() for feature in brief.characteristic_features
    ):
        raise ValueError("Design brief features must be a list of non-empty strings")
    if not isinstance(brief.pose_description, str) or not isinstance(brief.style, str):
        raise ValueError("Design brief pose and style must be strings")
    for name in ("width_mm", "height_mm"):
        value = getattr(brief.constraints, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"Design brief {name} must be a finite positive number")
    for name in ("single_color", "connected_silhouette", "internal_cutouts"):
        if not isinstance(getattr(brief.constraints, name), bool):
            raise ValueError(f"Design brief {name} must be a boolean")
    if not brief.constraints.single_color or not brief.constraints.connected_silhouette:
        raise ValueError("The MVP requires a single-color, connected silhouette")
    if not isinstance(brief.refinement, dict):
        raise ValueError("Design brief refinement must be an object")
    if require_approval and brief.refinement.get("user_approved") is not True:
        raise ValueError("Design brief must be approved before generation")
    pose = brief.pose_description.lower()
    if re.search(r"\bfacing\s+left\b", pose) and re.search(r"\bfacing\s+right\b", pose):
        raise ValueError("Design brief has conflicting facing directions")


def load_brief(path: Path) -> DesignBrief:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Design brief must be a JSON object")
    try:
        constraints = Constraints(**data["constraints"])
        brief = DesignBrief(
            subject=data["subject"],
            characteristic_features=data["characteristic_features"],
            pose_description=data["pose_description"],
            style=data["style"],
            constraints=constraints,
            refinement=data["refinement"],
        )
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Invalid design brief structure: {exc}") from exc
    validate_brief(brief)
    return brief
