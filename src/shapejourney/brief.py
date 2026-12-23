from __future__ import annotations

from dataclasses import asdict, dataclass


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
    refinement: dict[str, bool]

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
