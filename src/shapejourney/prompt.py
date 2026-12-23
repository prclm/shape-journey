from __future__ import annotations

from .brief import DesignBrief


V2_RECIPE = """Create visually balanced, distinctive silhouette artwork for precision vinyl cutting.
Preserve recognizable anatomy and characteristic features. Every shape should contribute to subject identity, pose, or structure.

SUBJECT:
{subject}

DISTINCTIVE FEATURES:
{features}

POSE DESCRIPTION:
{pose}

The subject must be identifiable from its outer contour without internal lines, color, texture, or facial details.
Create a continuous, physically cuttable silhouette with a sturdy connection between all major parts.
{cutouts}
Use clean, confident, intentional shapes and harmonious proportions. Requested style: {style}
Output a solid pure black subject on a pure white background, flat and uniform, fully framed, with no gradients, shadows, textures, outlines, transparency, 3D effects, scenery, or text.
Apply design priorities in this order: immediate visual recognition, clear anatomy, pleasing proportions, distinctive features, one connected cuttable silhouette, clean contours, removal of unnecessary details."""

NEGATIVE_PROMPT = "photorealism, 3D rendering, gradients, shadows, textures, shading, sketch, line art, internal drawing lines, multiple colors, gray tones, background scenery, text, watermark, disconnected elements, floating objects, tiny isolated details, fragile connections, distorted anatomy, unrecognizable silhouette, generic rounded blobs, balloon-like shapes, excessive simplification"


def build_prompt(brief: DesignBrief) -> str:
    features = ", ".join(brief.characteristic_features) or "clear characteristic proportions"
    return V2_RECIPE.format(
        subject=brief.subject,
        features=features,
        pose=brief.pose_description,
        style=brief.style,
        cutouts=("Internal cutouts are permitted if they are large enough to cut."
                 if brief.constraints.internal_cutouts else "Do not include any internal cutouts."),
    )
