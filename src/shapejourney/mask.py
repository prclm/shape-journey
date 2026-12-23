from __future__ import annotations

import cv2
import numpy as np
from PIL import Image


def extract_mask(image: Image.Image, threshold: int = 128) -> np.ndarray:
    gray = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2GRAY)
    _, mask = cv2.threshold(gray, threshold, 255, cv2.THRESH_BINARY_INV)
    return mask


def close_small_cutouts(
    mask: np.ndarray, width_mm: float, height_mm: float, min_cutout_mm: float,
) -> tuple[np.ndarray, list[float]]:
    height, width = mask.shape
    scale = min(width_mm / width, height_mm / height)
    contours, hierarchy = cv2.findContours(mask.copy(), cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return mask.copy(), []

    corrected = mask.copy()
    closed_sizes = []
    for index, contour in enumerate(contours):
        if hierarchy[0][index][3] == -1:
            continue
        _, _, hole_width, hole_height = cv2.boundingRect(contour)
        size = min(hole_width, hole_height) * scale
        if size < min_cutout_mm:
            cv2.drawContours(corrected, [contour], -1, 255, cv2.FILLED)
            closed_sizes.append(round(size, 3))
    return corrected, closed_sizes
