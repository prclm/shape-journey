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
