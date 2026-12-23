import json
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image, ImageDraw

from shapejourney.brief import build_brief
from shapejourney.cli import main
from shapejourney.mask import extract_mask
from shapejourney.report import validate_svg
from shapejourney.vectorize import vectorize


def raster(path, disconnected=False, hole=False):
    image = Image.new("RGB", (200, 200), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 30, 150, 150), fill="black")
    if disconnected:
        draw.rectangle((170, 170, 180, 180), fill="black")
    if hole:
        draw.ellipse((70, 70, 110, 110), fill="white")
    image.save(path)


def test_check_status_separates_pass_from_review_and_failure():
    mask = np.zeros((200, 200), dtype=np.uint8)
    mask[30:170, 30:170] = 255
    svg = vectorize(mask, 120, 100)

    passed = validate_svg(svg, mask, 120, 100, 0.1, 0.1)
    needs_review = validate_svg(svg, mask, 120, 100, 1.0, 1.0)
    failed = validate_svg(svg, np.zeros_like(mask), 120, 100, 0.1, 0.1)

    assert passed["check_status"] == "passed"
    assert passed["warnings"]
    assert passed["measurements_are_approximate"] is True
    assert needs_review["check_status"] == "review_required"
    assert failed["check_status"] == "failed"


def test_file_pipeline_preserves_shape_and_hole(tmp_path):
    source = tmp_path / "source.png"
    output = tmp_path / "design.svg"
    raster(source, hole=True)

    assert main(["generate", "--prompt", "a square", "--input", str(source),
                 "--width", "120", "--height", "100", "--output", str(output)]) == 0

    report = json.loads((tmp_path / "design.report.json").read_text())
    assert report["status"] == "review_required"
    assert report["connected_components"] == 1
    assert report["hole_count"] == 1
    root = ET.parse(output).getroot()
    assert root.get("width") == "120mm"
    assert root.get("height") == "100mm"
    preview = np.asarray(Image.open(tmp_path / "design.preview.png").convert("RGB"))
    assert preview[200, 200].mean() < 10
    assert preview[300, 360].mean() > 245
    diagnostic = Image.open(tmp_path / "design.diagnostic.png").convert("RGB")
    assert diagnostic.width == preview.shape[1]
    assert diagnostic.height > preview.shape[0]
    mask = np.asarray(Image.open(tmp_path / "design.mask.png"))
    assert mask[40, 40] == 0 and mask[90, 90] == 255
    assert (tmp_path / "design.candidate-1.png").exists()
    assert (tmp_path / "design.brief.json").exists()
    assert (tmp_path / "design.settings.json").exists()
    assert (tmp_path / "design.prompt.txt").exists()


def test_diagnostic_preview_highlights_components_and_small_cutouts(tmp_path):
    source = tmp_path / "source.png"
    output = tmp_path / "design.svg"
    image = Image.new("RGB", (200, 200), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 20, 100, 100), fill="black")
    draw.rectangle((140, 140, 170, 170), fill="black")
    draw.rectangle((50, 50, 53, 53), fill="white")
    image.save(source)

    assert main(["generate", "--prompt", "two shapes", "--input", str(source),
                 "--min-cutout-mm", "5", "--output", str(output)]) == 1

    report = json.loads((tmp_path / "design.report.json").read_text())
    assert report["connected_components"] == 2
    assert any("Cutout bounding box" in warning for warning in report["warnings"])
    regular = np.asarray(Image.open(tmp_path / "design.preview.png").convert("RGB"))
    diagnostic = np.asarray(Image.open(tmp_path / "design.diagnostic.png").convert("RGB"))
    assert diagnostic.shape[0] > regular.shape[0]
    content = diagnostic[56:]
    assert np.any((content[:, :, 0] > 200) & (content[:, :, 1] < 150) & (content[:, :, 2] < 100))
    assert np.any((content[:, :, 0] > 200) & (content[:, :, 1] < 100) & (content[:, :, 2] > 120))


def test_disconnected_components_are_not_discarded(tmp_path):
    source = tmp_path / "source.png"
    raster(source, disconnected=True)
    assert main(["generate", "--prompt", "two shapes", "--input", str(source),
                 "--output", str(tmp_path / "design.svg")]) == 1
    report = json.loads((tmp_path / "design.report.json").read_text())
    assert report["connected_components"] == 2
    assert report["status"] == "failed"
    assert np.asarray(Image.open(tmp_path / "design.mask.png"))[175, 175] == 0


def test_review_can_accept_disconnected_components_without_marking_them_passed(
    tmp_path, monkeypatch,
):
    source = tmp_path / "source.png"
    output = tmp_path / "design.svg"
    raster(source, disconnected=True)

    class InteractiveInput:
        @staticmethod
        def isatty():
            return True

    monkeypatch.setattr("shapejourney.cli.sys.stdin", InteractiveInput())
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    assert main(["generate", "--prompt", "two shapes", "--input", str(source),
                 "--output", str(output), "--review-findings"]) == 0

    report = json.loads((tmp_path / "design.report.json").read_text())
    assert report["status"] == "failed"
    assert report["passed"] is False
    assert report["user_decision"]["decision"] == "accepted_with_findings"
    assert report["user_decision"]["accepted_issues"] == report["issues"]
    assert report["user_decision"]["accepted_warnings"] == report["warnings"]


def test_review_cannot_accept_artifact_integrity_failures(tmp_path, monkeypatch):
    source = tmp_path / "blank.png"
    Image.new("RGB", (100, 100), "white").save(source)

    class InteractiveInput:
        @staticmethod
        def isatty():
            return True

    monkeypatch.setattr("shapejourney.cli.sys.stdin", InteractiveInput())
    assert main(["generate", "--prompt", "blank", "--input", str(source),
                 "--output", str(tmp_path / "design.svg"), "--review-findings"]) == 1

    report = json.loads((tmp_path / "design.report.json").read_text())
    assert report["user_decision"]["decision"] == "blocked"
    assert report["user_decision"]["accepted_issues"] == []


def test_review_decline_does_not_accept_findings(tmp_path, monkeypatch):
    source = tmp_path / "source.png"
    output = tmp_path / "design.svg"
    raster(source, disconnected=True)

    class InteractiveInput:
        @staticmethod
        def isatty():
            return True

    monkeypatch.setattr("shapejourney.cli.sys.stdin", InteractiveInput())
    monkeypatch.setattr("builtins.input", lambda _: "no")
    assert main(["generate", "--prompt", "two shapes", "--input", str(source),
                 "--output", str(output), "--review-findings"]) == 1

    report = json.loads((tmp_path / "design.report.json").read_text())
    assert report["user_decision"]["decision"] == "declined"
    assert report["user_decision"]["accepted_issues"] == []
    assert report["user_decision"]["accepted_warnings"] == []


def test_small_hole_and_attached_detail_warn_without_removal(tmp_path):
    source = tmp_path / "source.png"
    image = Image.new("RGB", (200, 200), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 30, 150, 150), fill="black")
    draw.rectangle((150, 80, 175, 81), fill="black")
    draw.rectangle((80, 80, 83, 83), fill="white")
    image.save(source)
    assert main(["generate", "--prompt", "test", "--input", str(source),
                 "--min-detail-mm", "3", "--min-cutout-mm", "5",
                 "--output", str(tmp_path / "design.svg")]) == 0
    report = json.loads((tmp_path / "design.report.json").read_text())
    assert report["hole_count"] == 1
    assert any("Cutout" in warning for warning in report["warnings"])
    assert any("small detail or thin connection" in warning for warning in report["warnings"])
    assert np.asarray(Image.open(tmp_path / "design.mask.png"))[80, 170] == 0


def test_close_small_cutouts_repairs_only_undersized_holes(tmp_path):
    source = tmp_path / "source.png"
    output = tmp_path / "design.svg"
    image = Image.new("RGB", (200, 200), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 20, 180, 180), fill="black")
    draw.rectangle((50, 50, 53, 53), fill="white")
    draw.rectangle((100, 100, 130, 130), fill="white")
    image.save(source)

    assert main(["generate", "--prompt", "square with holes", "--input", str(source),
                 "--min-cutout-mm", "5", "--close-small-cutouts",
                 "--output", str(output)]) == 0

    report = json.loads((tmp_path / "design.report.json").read_text())
    assert report["hole_count"] == 1
    assert not any("Cutout bounding box" in warning for warning in report["warnings"])
    assert any("small detail or thin connection" in warning for warning in report["warnings"])
    assert report["post_generation_repairs"] == [{
        "action": "close_undersized_cutouts",
        "count": 1,
        "closed_sizes_mm": [3.0],
    }]
    assert report["original_svg"] == "design.orig.svg"
    assert ET.parse(tmp_path / "design.orig.svg").getroot().tag.endswith("svg")
    assert (tmp_path / "design.orig.svg").read_text() != output.read_text()
    mask = np.asarray(Image.open(tmp_path / "design.mask.png"))
    assert mask[51, 51] == 0
    assert mask[115, 115] == 255


def test_disallowed_cutout_fails_without_removing_it(tmp_path):
    source = tmp_path / "source.png"
    raster(source, hole=True)
    assert main(["generate", "--prompt", "square without holes", "--input", str(source),
                 "--no-cutouts", "--output", str(tmp_path / "design.svg")]) == 1
    report = json.loads((tmp_path / "design.report.json").read_text())
    assert any("not allowed" in issue for issue in report["issues"])
    assert report["hole_count"] == 1
    assert "Do not include any internal cutouts" in (tmp_path / "design.prompt.txt").read_text()


def test_approved_brief_cutout_constraint_is_enforced(tmp_path):
    source = tmp_path / "source.png"
    raster(source, hole=True)
    brief = build_brief("square without holes", 120, 100)
    brief.constraints.internal_cutouts = False
    brief_path = tmp_path / "brief.json"
    brief_path.write_text(json.dumps(brief.to_dict()))
    assert main(["generate", "--brief", str(brief_path), "--input", str(source),
                 "--output", str(tmp_path / "design.svg")]) == 1
    report = json.loads((tmp_path / "design.report.json").read_text())
    assert any("not allowed" in issue for issue in report["issues"])


def test_blank_image_fails_validation(tmp_path):
    source = tmp_path / "blank.png"
    Image.new("RGB", (100, 100), "white").save(source)
    assert main(["generate", "--prompt", "test", "--input", str(source),
                 "--output", str(tmp_path / "design.svg")]) == 1
    report = json.loads((tmp_path / "design.report.json").read_text())
    assert report["connected_components"] == 0
    assert report["status"] == "failed"


def test_threshold_and_transparency():
    image = Image.new("RGB", (2, 1))
    image.putdata([(0, 0, 0), (255, 255, 255)])
    assert extract_mask(image).tolist() == [[255, 0]]


def test_input_validation(tmp_path, monkeypatch, capsys):
    for key in ("LITELLM_BASE_URL", "LITELLM_API_KEY", "LITELLM_IMAGE_MODEL"):
        monkeypatch.delenv(key, raising=False)
    import pytest
    with pytest.raises(SystemExit) as exc:
        main(["generate", "--prompt", "fox", "--output", str(tmp_path / "design.svg")])
    assert exc.value.code == 2
    assert "LITELLM_BASE_URL" in capsys.readouterr().err
