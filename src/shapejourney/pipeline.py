from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cairosvg
import numpy as np
from PIL import Image

from .brief import DesignBrief, validate_brief
from .diagnostics import create_diagnostic_preview
from .mask import close_small_cutouts, extract_mask
from .prompt import NEGATIVE_PROMPT, build_prompt
from .providers import ImageProvider
from .report import validate_svg
from .vectorize import vectorize


@dataclass
class ProcessedCandidate:
    mask: np.ndarray
    svg: str
    report: dict[str, Any]
    original_svg: str | None = None


def process_candidate(
    brief: DesignBrief,
    image: Image.Image,
    threshold: int = 128,
    min_detail_mm: float = 1.0,
    min_cutout_mm: float = 1.0,
    close_undersized_cutouts: bool = False,
) -> ProcessedCandidate:
    validate_brief(brief, require_approval=False)
    mask = extract_mask(image, threshold)
    svg = vectorize(mask, brief.constraints.width_mm, brief.constraints.height_mm)
    report = validate_svg(
        svg,
        mask,
        brief.constraints.width_mm,
        brief.constraints.height_mm,
        min_detail_mm,
        min_cutout_mm,
        brief.constraints.internal_cutouts,
    )
    original_svg = None
    if close_undersized_cutouts:
        original_svg = svg
        mask, closed_cutouts = close_small_cutouts(
            mask, brief.constraints.width_mm, brief.constraints.height_mm, min_cutout_mm,
        )
        if closed_cutouts:
            svg = vectorize(mask, brief.constraints.width_mm, brief.constraints.height_mm)
        report = validate_svg(
            svg,
            mask,
            brief.constraints.width_mm,
            brief.constraints.height_mm,
            min_detail_mm,
            min_cutout_mm,
            brief.constraints.internal_cutouts,
        )
        report["post_generation_repairs"] = [{
            "action": "close_undersized_cutouts",
            "count": len(closed_cutouts),
            "closed_sizes_mm": closed_cutouts,
        }] if closed_cutouts else []
    return ProcessedCandidate(mask, svg, report, original_svg)


def write_processing_artifacts(
    processed: ProcessedCandidate,
    output: Path,
    settings: dict[str, Any],
) -> dict[str, Path]:
    output.parent.mkdir(parents=True, exist_ok=True)
    mask_path = output.with_suffix(".mask.png")
    output.write_text(processed.svg, encoding="utf-8")
    Image.fromarray(255 - processed.mask).save(mask_path)

    preview_path = output.with_suffix(".preview.png")
    paths = {
        "mask": mask_path,
        "svg": output,
    }
    try:
        cairosvg.svg2png(
            bytestring=processed.svg.encode("utf-8"),
            write_to=str(preview_path),
            output_width=800,
            background_color="white",
        )
    except Exception as exc:
        preview_path.unlink(missing_ok=True)
        processed.report["preview"] = {
            "state": "failed",
            "reason": "preview_render_failed",
            "message": f"{type(exc).__name__}: {exc}"[:500],
        }
        processed.report["diagnostic"] = {
            "state": "not_generated",
            "reason": "preview_unavailable",
        }
    else:
        paths["preview"] = preview_path
        diagnostic_path = output.with_suffix(".diagnostic.png")
        try:
            create_diagnostic_preview(
                preview_path,
                diagnostic_path,
                processed.mask,
                processed.report,
            )
        except Exception as exc:
            diagnostic_path.unlink(missing_ok=True)
            processed.report["diagnostic"] = {
                "state": "failed",
                "reason": "diagnostic_generation_failed",
                "message": f"{type(exc).__name__}: {exc}"[:500],
            }
        else:
            paths["diagnostic"] = diagnostic_path
            processed.report["diagnostic"] = {"state": "available"}

    if processed.original_svg is not None:
        original_path = output.with_suffix(".orig.svg")
        original_path.write_text(processed.original_svg, encoding="utf-8")
        processed.report["original_svg"] = original_path.name
        paths["original_svg"] = original_path
    report_path = output.with_suffix(".report.json")
    report_path.write_text(json.dumps(processed.report, indent=2) + "\n", encoding="utf-8")
    paths["report"] = report_path
    settings_path = output.with_suffix(".settings.json")
    settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    paths["settings"] = settings_path
    return paths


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
    evaluated: list[tuple[int, ProcessedCandidate]] = []
    for index, image in enumerate(candidates, 1):
        image.save(f"{prefix}.candidate-{index}.png")
        evaluated.append((
            index,
            process_candidate(
                brief,
                image,
                threshold,
                min_detail_mm,
                min_cutout_mm,
            ),
        ))

    index, selected = min(
        evaluated,
        key=lambda item: (
            len(item[1].report["issues"]),
            len(item[1].report["warnings"]),
            item[0],
        ),
    )
    if close_undersized_cutouts:
        selected = process_candidate(
            brief,
            candidates[index - 1],
            threshold,
            min_detail_mm,
            min_cutout_mm,
            close_undersized_cutouts=True,
        )
        original_path = Path(f"{prefix}.orig.svg")
        original_path.write_text(selected.original_svg or "", encoding="utf-8")
        selected.report["original_svg"] = original_path.name
    mask, svg, report = selected.mask, selected.svg, selected.report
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
            "status": report["status"] if number == index else result.report["status"],
            "issues": report["issues"] if number == index else result.report["issues"],
            "warnings": report["warnings"] if number == index else result.report["warnings"],
        }
        for number, result in evaluated
    ]
    Path(f"{prefix}.report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report
