from __future__ import annotations

import json
from pathlib import Path

import cairosvg
from PIL import Image

from .brief import DesignBrief, validate_brief
from .diagnostics import create_diagnostic_preview
from .mask import close_small_cutouts, extract_mask
from .prompt import NEGATIVE_PROMPT, build_prompt
from .providers import ImageProvider
from .report import validate_svg
from .vectorize import vectorize


def generate(
    brief: DesignBrief, provider: ImageProvider, output: Path, candidate_count: int,
    threshold: int = 128, min_detail_mm: float = 1.0, min_cutout_mm: float = 1.0,
    provider_name: str = "litellm", model: str | None = None,
    close_undersized_cutouts: bool = False,
) -> dict:
    validate_brief(brief)
    prompt = build_prompt(brief) + "\n\nAvoid: " + NEGATIVE_PROMPT
    candidates = provider.generate(prompt, candidate_count)
    if len(candidates) != candidate_count:
        raise ValueError("Image provider returned an unexpected number of candidates")
    output.parent.mkdir(parents=True, exist_ok=True)
    prefix = output.with_suffix("")
    evaluated = []
    for index, image in enumerate(candidates, 1):
        image.save(f"{prefix}.candidate-{index}.png")
        mask = extract_mask(image, threshold)
        svg = vectorize(mask, brief.constraints.width_mm, brief.constraints.height_mm)
        report = validate_svg(svg, mask, brief.constraints.width_mm, brief.constraints.height_mm,
                              min_detail_mm, min_cutout_mm, brief.constraints.internal_cutouts)
        evaluated.append((index, mask, svg, report))

    index, mask, svg, report = min(
        evaluated, key=lambda item: (len(item[3]["issues"]), len(item[3]["warnings"]), item[0])
    )
    if close_undersized_cutouts:
        original_path = Path(f"{prefix}.orig.svg")
        original_path.write_text(svg, encoding="utf-8")
        mask, closed_cutouts = close_small_cutouts(
            mask, brief.constraints.width_mm, brief.constraints.height_mm, min_cutout_mm,
        )
        if closed_cutouts:
            svg = vectorize(mask, brief.constraints.width_mm, brief.constraints.height_mm)
        report = validate_svg(svg, mask, brief.constraints.width_mm, brief.constraints.height_mm,
                              min_detail_mm, min_cutout_mm, brief.constraints.internal_cutouts)
        report["original_svg"] = original_path.name
        report["post_generation_repairs"] = [{
            "action": "close_undersized_cutouts",
            "count": len(closed_cutouts),
            "closed_sizes_mm": closed_cutouts,
        }] if closed_cutouts else []
    Image.fromarray(255 - mask).save(f"{prefix}.mask.png")
    output.write_text(svg, encoding="utf-8")
    preview_path = Path(f"{prefix}.preview.png")
    diagnostic_path = Path(f"{prefix}.diagnostic.png")
    cairosvg.svg2png(bytestring=svg.encode("utf-8"), write_to=str(preview_path),
                     output_width=800, background_color="white")
    create_diagnostic_preview(preview_path, diagnostic_path, mask, report)
    settings = {
        "provider": provider_name,
        "model": model,
        "candidate_count": candidate_count,
        "threshold": threshold,
        "potrace": {"turdsize": 0, "alphamax": 1, "opttolerance": 0.2},
        "min_detail_mm": min_detail_mm,
        "min_cutout_mm": min_cutout_mm,
        "close_undersized_cutouts": close_undersized_cutouts,
    }
    Path(f"{prefix}.brief.json").write_text(json.dumps(brief.to_dict(), indent=2) + "\n", encoding="utf-8")
    Path(f"{prefix}.settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    Path(f"{prefix}.prompt.txt").write_text(prompt + "\n", encoding="utf-8")
    report["selected_candidate"] = index
    report["candidates"] = [
        {
            "index": number,
            "status": report["status"] if number == index else result["status"],
            "issues": report["issues"] if number == index else result["issues"],
            "warnings": report["warnings"] if number == index else result["warnings"],
        }
        for number, _, _, result in evaluated
    ]
    Path(f"{prefix}.report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report
