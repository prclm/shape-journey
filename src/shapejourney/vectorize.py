from __future__ import annotations

import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
from PIL import Image


def vectorize(mask: np.ndarray, width_mm: float, height_mm: float) -> str:
    potrace = shutil.which("potrace")
    if not potrace:
        raise RuntimeError("Potrace is required; run inside the Docker image or install potrace")
    with tempfile.TemporaryDirectory() as temp_dir:
        pbm_path = Path(temp_dir) / "mask.pbm"
        svg_path = Path(temp_dir) / "mask.svg"
        Image.fromarray(255 - mask).convert("1").save(pbm_path)
        try:
            subprocess.run(
                [potrace, str(pbm_path), "--svg", "--output", str(svg_path),
                 "--turdsize", "0", "--alphamax", "1", "--opttolerance", "0.2"],
                check=True, capture_output=True, text=True, timeout=60,
            )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"Potrace failed: {exc.stderr.strip()}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Potrace exceeded the 60-second timeout") from exc
        tree = ET.parse(svg_path)

    root = tree.getroot()
    root.set("width", f"{width_mm:g}mm")
    root.set("height", f"{height_mm:g}mm")
    root.set("preserveAspectRatio", "xMidYMid meet")
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    return ET.tostring(root, encoding="unicode", xml_declaration=True)
