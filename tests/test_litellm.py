import base64
import io
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image, ImageDraw

from shapejourney.cli import main
from shapejourney.providers import LiteLLMProvider


@pytest.fixture
def litellm():
    image = Image.new("RGB", (64, 64), "white")
    ImageDraw.Draw(image).rectangle((10, 10, 50, 50), fill="black")
    raw = io.BytesIO()
    image.save(raw, format="PNG")
    encoded = base64.b64encode(raw.getvalue()).decode()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers["Authorization"], payload))
            if self.path == "/v1/chat/completions":
                context = json.loads(payload["messages"][1]["content"])
                ready = bool(context["history"]) or context["force_final"]
                content = {
                    "ready": ready,
                    "brief": {
                        "subject": "baby stegosaurus",
                        "characteristic_features": ["dorsal plates", "sturdy legs"],
                        "pose_description": "sitting, facing left",
                        "style": "playful",
                        "internal_cutouts": True,
                    },
                    "question": "" if ready else "Which pose?",
                    "choices": [] if ready else ["Sitting", "Standing", "Walking"],
                    "validation_issues": [],
                }
                result = json.dumps({"choices": [{"message": {"content": json.dumps(content)}}]}).encode()
            else:
                result = json.dumps({"data": [{"b64_json": encoded} for _ in range(payload["n"])]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1", requests
    server.shutdown()
    thread.join()
    server.server_close()


def test_litellm_request_and_candidate_selection(tmp_path, monkeypatch, litellm):
    url, requests = litellm
    monkeypatch.setenv("LITELLM_BASE_URL", url)
    monkeypatch.setenv("LITELLM_API_KEY", "test-token")
    monkeypatch.setenv("LITELLM_IMAGE_MODEL", "configured-model")
    output = tmp_path / "design.svg"

    assert main(["generate", "--prompt", "a fox", "--candidates", "2", "--output", str(output)]) == 0
    path, authorization, payload = requests[0]
    assert path == "/v1/images/generations"
    assert authorization == "Bearer test-token"
    assert payload["model"] == "configured-model"
    assert payload["n"] == 2
    assert "a fox" in payload["prompt"]
    report = json.loads((tmp_path / "design.report.json").read_text())
    assert len(report["candidates"]) == 2
    assert (tmp_path / "design.candidate-2.png").exists()
    assert "test-token" not in (tmp_path / "design.settings.json").read_text()


def test_refine_then_generate_with_separate_models(tmp_path, monkeypatch, litellm):
    url, requests = litellm
    monkeypatch.setenv("LITELLM_BASE_URL", url)
    monkeypatch.setenv("LITELLM_API_KEY", "test-token")
    monkeypatch.setenv("LITELLM_REFINEMENT_MODEL", "chat-model")
    monkeypatch.setenv("LITELLM_IMAGE_MODEL", "image-model")
    answers = iter(["A", "yes"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    brief = tmp_path / "approved.json"

    assert main(["refine", "--prompt", "cute dinosaur", "--width", "85", "--height", "70",
                 "--output", str(brief)]) == 0
    assert [request[0] for request in requests] == ["/v1/chat/completions"] * 2
    saved = json.loads(brief.read_text())
    assert saved["refinement"]["user_approved"] is True
    assert saved["refinement"]["history"][0]["answer"] == "A. Sitting"
    assert saved["constraints"]["width_mm"] == 85
    assert main(["generate", "--brief", str(brief), "--candidates", "1",
                 "--output", str(tmp_path / "design.svg")]) == 0
    assert requests[0][2]["model"] == "chat-model"
    assert requests[-1][0] == "/v1/images/generations"
    assert requests[-1][2]["model"] == "image-model"
    assert "dorsal plates" in requests[-1][2]["prompt"]
    assert "sitting, facing left" in requests[-1][2]["prompt"]
    assert "playful" in requests[-1][2]["prompt"]
    assert json.loads((tmp_path / "design.brief.json").read_text()) == saved
    assert "test-token" not in brief.read_text()


def test_litellm_rejects_oversized_base64_candidate_before_decoding(monkeypatch):
    monkeypatch.setattr("shapejourney.providers._MAX_IMAGE_BYTES", 128)
    monkeypatch.setattr(
        "shapejourney.providers._post_json",
        lambda *args, **kwargs: {"data": [{"b64_json": "A" * 200}]},
    )
    provider = LiteLLMProvider("http://provider.test/v1", "test-key", "image-model")

    with pytest.raises(ValueError, match="20 MiB"):
        provider.generate("a silhouette", 1)


@pytest.mark.skipif(not os.getenv("SHAPEJOURNEY_TEST_DOCKER"), reason="Docker integration is opt-in")
def test_docker_litellm_end_to_end(tmp_path, litellm):
    url, requests = litellm
    result = subprocess.run(
        ["docker", "run", "--rm", "--network", "host", "-v", f"{tmp_path}:/output",
         "-e", f"LITELLM_BASE_URL={url}", "-e", "LITELLM_API_KEY=docker-token",
         "-e", "LITELLM_IMAGE_MODEL=docker-model", "shapejourney-mvp-test",
         "generate", "--prompt", "a fox", "--candidates", "2", "--output", "/output/design.svg"],
        text=True, capture_output=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert requests[0][1] == "Bearer docker-token"
    assert requests[0][2]["model"] == "docker-model"
    assert (tmp_path / "design.svg").exists()
    assert json.loads((tmp_path / "design.report.json").read_text())["status"] == "review_required"


@pytest.mark.skipif(not os.getenv("SHAPEJOURNEY_TEST_DOCKER"), reason="Docker integration is opt-in")
def test_docker_refine_then_generate(tmp_path, litellm):
    url, requests = litellm
    docker = [
        "docker", "run", "--rm", "-i", "--network", "host", "-v", f"{tmp_path}:/output",
        "-e", f"LITELLM_BASE_URL={url}", "-e", "LITELLM_API_KEY=docker-token",
        "-e", "LITELLM_REFINEMENT_MODEL=chat-model",
        "-e", "LITELLM_IMAGE_MODEL=image-model", "shapejourney-mvp-test",
    ]
    refined = subprocess.run(
        docker + ["refine", "--prompt", "cute dinosaur", "--output", "/output/approved.json"],
        input="A\ny\n", text=True, capture_output=True, timeout=120,
    )
    assert refined.returncode == 0, refined.stderr + refined.stdout
    generated = subprocess.run(
        docker + ["generate", "--brief", "/output/approved.json", "--candidates", "1",
                  "--output", "/output/design.svg"],
        text=True, capture_output=True, timeout=120,
    )
    assert generated.returncode == 0, generated.stderr + generated.stdout
    assert [request[0] for request in requests] == [
        "/v1/chat/completions", "/v1/chat/completions", "/v1/images/generations",
    ]
    assert [request[2]["model"] for request in requests] == ["chat-model", "chat-model", "image-model"]
    assert json.loads((tmp_path / "design.brief.json").read_text())["refinement"]["user_approved"] is True
