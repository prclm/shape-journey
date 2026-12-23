from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw


_HEADER_HEIGHT = 56
_COMPONENT_COLORS = (
    (0, 170, 255),
    (40, 210, 90),
    (255, 150, 0),
    (190, 80, 255),
    (0, 210, 210),
)
_CUTOUT_COLOR = (255, 30, 180)
_DETAIL_COLOR = (255, 90, 30)
_BORDER_COLOR = (255, 40, 40)


def create_diagnostic_preview(
    preview_path: Path, output_path: Path, mask: np.ndarray, report: dict,
) -> None:
    preview = Image.open(preview_path).convert("RGB")
    preview_width, preview_height = preview.size
    mask_height, mask_width = mask.shape
    scale = min(preview_width / mask_width, preview_height / mask_height)
    offset_x = (preview_width - mask_width * scale) / 2
    offset_y = (preview_height - mask_height * scale) / 2
    millimeters_per_pixel = min(
        report["target_width_mm"] / mask_width,
        report["target_height_mm"] / mask_height,
    )

    def map_point(x: float, y: float) -> tuple[float, float]:
        return offset_x + x * scale, offset_y + y * scale

    overlay = Image.new("RGBA", preview.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    component_total, labels, _, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    if component_total - 1 > 1:
        for label in range(1, component_total):
            color = _COMPONENT_COLORS[(label - 1) % len(_COMPONENT_COLORS)]
            component = np.uint8(labels == label) * 255
            contours, _ = cv2.findContours(component, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            for contour in contours:
                points = [map_point(int(point[0][0]), int(point[0][1])) for point in contour]
                if len(points) >= 3:
                    draw.polygon(points, fill=(*color, 75))
                    draw.line(points + [points[0]], fill=(*color, 255), width=2)

    contours, hierarchy = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    cutout_warning = any("Cutout bounding box" in warning for warning in report["warnings"])
    disallowed_cutouts = any("Internal cutouts are not allowed" in issue for issue in report["issues"])
    for index, contour in enumerate(contours):
        if hierarchy is None or hierarchy[0][index][3] == -1:
            continue
        x, y, width, height = cv2.boundingRect(contour)
        size_mm = min(width, height) * millimeters_per_pixel
        if not disallowed_cutouts and not (cutout_warning and size_mm < report["minimum_cutout_mm"]):
            continue
        center_x, center_y = map_point(x + width / 2, y + height / 2)
        radius = max(8, max(width, height) * scale / 2 + 5)
        draw.ellipse(
            (center_x - radius, center_y - radius, center_x + radius, center_y + radius),
            outline=(*_CUTOUT_COLOR, 255), width=2,
        )
        draw.text((center_x + radius, center_y - radius), f"{size_mm:.2f} mm",
                  fill=(*_CUTOUT_COLOR, 255), stroke_width=2, stroke_fill=(255, 255, 255, 255))

    if any("Possible small detail or thin connection" in warning for warning in report["warnings"]):
        kernel_size = max(1, int(np.ceil(report["minimum_detail_mm"] / millimeters_per_pixel)))
        if 1 < kernel_size <= max(mask.shape):
            kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kernel_size, kernel_size))
            opened = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
            removed = np.uint8((mask > 0) & (opened == 0)) * 255
            thin_count, thin_labels, thin_stats, _ = cv2.connectedComponentsWithStats(
                removed, connectivity=8,
            )
            min_region_area = max(4, kernel_size * kernel_size)
            for label in range(1, thin_count):
                if thin_stats[label, cv2.CC_STAT_AREA] < min_region_area:
                    continue
                region = np.uint8(thin_labels == label) * 255
                thin_contours, _ = cv2.findContours(
                    region, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE,
                )
                for contour in thin_contours:
                    points = [map_point(int(point[0][0]), int(point[0][1])) for point in contour]
                    if len(points) >= 3:
                        draw.polygon(points, fill=(*_DETAIL_COLOR, 100), outline=(*_DETAIL_COLOR, 255))
                    elif points:
                        x, y = points[0]
                        draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill=(*_DETAIL_COLOR, 255))

    if any("touches the image border" in warning for warning in report["warnings"]):
        draw.rectangle(
            (offset_x, offset_y, offset_x + mask_width * scale, offset_y + mask_height * scale),
            outline=(*_BORDER_COLOR, 255), width=3,
        )

    composed = Image.alpha_composite(preview.convert("RGBA"), overlay).convert("RGB")
    canvas = Image.new("RGB", (preview_width, preview_height + _HEADER_HEIGHT), "white")
    canvas.paste(composed, (0, _HEADER_HEIGHT))
    header = ImageDraw.Draw(canvas)
    header.rectangle((0, 0, preview_width, _HEADER_HEIGHT), fill=(35, 35, 40))
    header.text((10, 7), "Diagnostic preview - highlighted regions are approximate",
                fill=(255, 255, 255))
    legend = [
        (_COMPONENT_COLORS[0], "separate parts"),
        (_CUTOUT_COLOR, "small / disallowed cutouts"),
        (_DETAIL_COLOR, "thin details"),
        (_BORDER_COLOR, "border contact"),
    ]
    x = 10
    for color, text in legend:
        header.rectangle((x, 34, x + 10, 44), fill=color)
        header.text((x + 14, 32), text, fill=(245, 245, 245))
        x += 14 + len(text) * 6 + 20
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path)
