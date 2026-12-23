from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import cv2
import numpy as np


def validate_svg(
    svg: str, mask: np.ndarray, width_mm: float, height_mm: float,
    min_detail_mm: float, min_cutout_mm: float, allow_cutouts: bool = True,
) -> dict:
    issues: list[str] = []
    warnings: list[str] = []
    try:
        root = ET.fromstring(svg)
    except ET.ParseError:
        root = None
        issues.append("SVG is not well-formed XML")
    paths = [] if root is None else root.findall(".//{http://www.w3.org/2000/svg}path")
    if root is None or root.tag != "{http://www.w3.org/2000/svg}svg" or not paths:
        issues.append("SVG has no SVG root or cut paths")
    closed = bool(paths) and all(
        all(part.rstrip().endswith(("z", "Z")) for part in re.split(r"(?=[Mm])", path.get("d", "")) if part.strip())
        and bool(path.get("d", "").strip())
        for path in paths
    )
    if not closed:
        issues.append("SVG contains an empty or open path")
    if root is not None and (not root.get("viewBox") or root.get("width") != f"{width_mm:g}mm"
                             or root.get("height") != f"{height_mm:g}mm"):
        issues.append("SVG dimensions or viewBox are invalid")

    component_count = cv2.connectedComponents(mask, connectivity=8)[0] - 1
    if component_count != 1:
        issues.append(f"Expected one connected component; found {component_count}")
    if np.any(mask[0, :]) or np.any(mask[-1, :]) or np.any(mask[:, 0]) or np.any(mask[:, -1]):
        warnings.append("Foreground touches the image border and may be clipped")
    contours, hierarchy = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    h, w = mask.shape
    scale = min(width_mm / w, height_mm / h)
    holes = []
    if hierarchy is not None:
        for i, contour in enumerate(contours):
            if hierarchy[0][i][3] != -1:
                _, _, hole_width, hole_height = cv2.boundingRect(contour)
                size = min(hole_width, hole_height) * scale
                holes.append(round(size, 3))
                if size < min_cutout_mm:
                    warnings.append(f"Cutout bounding box is approximately {size:.2f} mm, below {min_cutout_mm:g} mm")
    if holes and not allow_cutouts:
        issues.append(f"Internal cutouts are not allowed by the brief; found {len(holes)}")

    kernel_size = max(1, int(np.ceil(min_detail_mm / scale)))
    if kernel_size > 1 and np.any(mask):
        if kernel_size > max(h, w):
            warnings.append(f"Possible thin feature or connection below {min_detail_mm:g} mm; inspect manually")
        else:
            kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kernel_size, kernel_size))
            opened = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
            remaining_components = cv2.connectedComponents(opened, connectivity=8)[0] - 1
            if remaining_components != component_count or np.any((mask > 0) & (opened == 0)):
                warnings.append(f"Possible small detail or thin connection below {min_detail_mm:g} mm; inspect manually")
    node_count = sum(len(re.findall(r"[MmLlHhVvCcSsQqTtAa]", path.get("d", ""))) for path in paths)
    has_review_finding = bool(warnings)
    warnings.append("Visual recognition, SVG self-intersections and overlapping cut lines require manual review")
    check_status = "failed" if issues else "review_required" if has_review_finding else "passed"
    return {
        "status": "failed" if issues else "review_required",
        "check_status": check_status,
        "passed": not issues,
        "measurements_are_approximate": True,
        "limitations": (
            "Measurements and diagnostic markings are approximate; this report is not "
            "a guarantee of visual quality, cuttability, or physical execution."
        ),
        "connected_components": component_count,
        "closed_contours": closed,
        "hole_count": len(holes),
        "hole_min_bounding_sizes_mm": holes,
        "node_count": node_count,
        "target_width_mm": width_mm,
        "target_height_mm": height_mm,
        "minimum_detail_mm": min_detail_mm,
        "minimum_cutout_mm": min_cutout_mm,
        "issues": issues,
        "warnings": warnings,
    }
