from __future__ import annotations

import cv2
import numpy as np
from PIL import Image


def extract_mask(image: Image.Image, threshold: int = 128) -> np.ndarray:
    gray = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2GRAY)
    _, mask = cv2.threshold(gray, threshold, 255, cv2.THRESH_BINARY_INV)
    return mask
